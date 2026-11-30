"""
리프레시 토큰 (노션 23a / 이슈 #23).

- 가입·로그인 → access_token + refresh_token
- /auth/refresh: refresh_token 바디 → 회전. Bearer만으로 갱신하던 옛 방식은 없앰(401)
- 폐기된 리프레시 재사용 → 401 + 그 로그인 묶음(family) 폐기, 다른 로그인은 유지
  (회전 직후 유예 시간 안의 재시도는 예외 → tests/test_refresh_token_grace.py, 노션 23c)
- 만료·로그아웃·비밀번호 변경·탈퇴 후 리프레시 401, 로그아웃은 같은 로그인 묶음(family) 전체 폐기
- 액세스 토큰 유효시간 기본 24시간, DB에는 리프레시 토큰 해시만 저장
"""
import hashlib
import time
from datetime import datetime, timedelta, timezone

import pytest
from jose import jwt
from sqlalchemy import text

from core.config import ALGORITHM, SECRET_KEY
from core.security import create_access_token
from models.refresh_token import RefreshToken
from tests.conftest import signup_body

EMAIL = "refresh@example.com"
PASSWORD = "goodpass123"
NEW_PASSWORD = "newpass4567"


def bearer(token):
    return {"Authorization": "Bearer {}".format(token)}


def signup(client):
    r = client.post("/auth/signup", json=signup_body("원장", EMAIL, PASSWORD))
    assert r.status_code == 200, r.text
    return r.json()


def signin(client, password=PASSWORD):
    r = client.post("/auth/signin", data={"username": EMAIL, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def refresh_with(client, refresh_token):
    return client.post("/auth/refresh", json={"refresh_token": refresh_token})


def assert_access_works(client, access_token):
    r = client.get("/users/me", headers=bearer(access_token))
    assert r.status_code == 200, r.text


def access_lifetime_minutes(access_token):
    payload = jwt.decode(access_token, SECRET_KEY, algorithms=[ALGORITHM])
    return (payload["exp"] - time.time()) / 60


# ---------------- 발급 ----------------

def test_signup_returns_access_and_refresh(client):
    body = signup(client)
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    assert body["refresh_token"]
    assert_access_works(client, body["access_token"])


def test_signin_returns_access_and_refresh(client):
    signup(client)
    body = signin(client)
    assert body["access_token"]
    assert body["refresh_token"]
    assert_access_works(client, body["access_token"])


def test_each_signin_issues_different_refresh_token(client):
    first = signup(client)["refresh_token"]
    second = signin(client)["refresh_token"]
    assert first != second
    # 기기마다 따로 쓸 수 있다: 둘 다 유효
    assert refresh_with(client, first).status_code == 200
    assert refresh_with(client, second).status_code == 200


# ---------------- 회전 ----------------

def test_refresh_rotates_and_returns_new_pair(client):
    old = signup(client)["refresh_token"]

    r = refresh_with(client, old)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["refresh_token"] and body["refresh_token"] != old
    assert_access_works(client, body["access_token"])

    # 새 리프레시 토큰으로 다시 갱신 가능
    assert refresh_with(client, body["refresh_token"]).status_code == 200


def test_reused_refresh_token_revokes_its_login_family_only(client):
    old = signup(client)["refresh_token"]
    other_device = signin(client)["refresh_token"]

    rotated = refresh_with(client, old).json()["refresh_token"]
    # 새 토큰이 이미 쓰였다 → 앱이 응답을 받았다는 뜻 (23c: 안 쓰였으면 유예 시간 안 재시도로 본다)
    latest = refresh_with(client, rotated).json()["refresh_token"]

    # 이미 회전으로 폐기된 토큰을 다시 씀 → 탈취 의심
    r = refresh_with(client, old)
    assert r.status_code == 401

    # 같은 로그인 묶음은 전부 폐기 (탈취한 쪽·원래 쪽 모두)
    assert refresh_with(client, latest).status_code == 401
    # 다른 로그인(기기)은 그대로
    assert refresh_with(client, other_device).status_code == 200


def test_replaying_old_token_cannot_kill_sessions_after_password_change(client):
    """옛 토큰을 가진 사람이 비밀번호 변경·재로그인 뒤의 새 로그인을 반복해서 끊을 수 없다."""
    first = signup(client)
    stolen = first["refresh_token"]
    current = refresh_with(client, stolen).json()["refresh_token"]  # stolen은 회전으로 폐기됨 (만료 전)

    r = client.post(
        "/users/me/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=bearer(first["access_token"]),
    )
    assert r.status_code == 200, r.text
    assert refresh_with(client, current).status_code == 401

    fresh = signin(client, NEW_PASSWORD)["refresh_token"]

    for _ in range(3):
        assert refresh_with(client, stolen).status_code == 401

    r = refresh_with(client, fresh)
    assert r.status_code == 200, r.text
    assert refresh_with(client, r.json()["refresh_token"]).status_code == 200


def test_reuse_does_not_affect_other_users(client):
    old = signup(client)["refresh_token"]
    r = client.post("/auth/signup", json=signup_body("다른원장", "other@example.com", PASSWORD))
    other_user_refresh = r.json()["refresh_token"]

    rotated = refresh_with(client, old).json()["refresh_token"]
    refresh_with(client, rotated)  # 새 토큰이 쓰인 뒤라 유예 재시도가 아님 (23c)
    assert refresh_with(client, old).status_code == 401  # 재사용

    assert refresh_with(client, other_user_refresh).status_code == 200


def test_expired_revoked_token_replay_does_not_revoke_new_sessions(client, db_session):
    """만료된 옛 토큰(회전으로 폐기됨)을 다시 보내도 401만 주고, 그 뒤 새로 받은 토큰은 끊지 않는다."""
    old = signup(client)["refresh_token"]
    rotated = refresh_with(client, old).json()["refresh_token"]  # old는 회전으로 폐기됨

    row = db_session.query(RefreshToken).filter(
        RefreshToken.token_hash == hashlib.sha256(old.encode()).hexdigest()
    ).one()
    assert row.revoked_at is not None
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    fresh = signin(client)["refresh_token"]  # 예: 비밀번호 변경 뒤 다시 로그인

    for _ in range(2):  # 여러 번 보내도 같음
        assert refresh_with(client, old).status_code == 401

    assert refresh_with(client, fresh).status_code == 200
    assert refresh_with(client, rotated).status_code == 200


# ---------------- 실패 ----------------

def test_unknown_refresh_token_is_401(client):
    signup(client)
    assert refresh_with(client, "not-a-real-token").status_code == 401


def test_expired_refresh_token_is_401(client, db_session):
    raw = signup(client)["refresh_token"]
    row = db_session.query(RefreshToken).filter(
        RefreshToken.token_hash == hashlib.sha256(raw.encode()).hexdigest()
    ).one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    assert refresh_with(client, raw).status_code == 401


def test_refresh_token_expires_in_30_days_by_default(client, db_session):
    raw = signup(client)["refresh_token"]
    row = db_session.query(RefreshToken).filter(
        RefreshToken.token_hash == hashlib.sha256(raw.encode()).hexdigest()
    ).one()
    remaining = row.expires_at - datetime.now(timezone.utc)
    assert timedelta(days=29, hours=23) < remaining <= timedelta(days=30)


# ---------------- 로그아웃 ----------------

def test_logout_revokes_refresh_token(client):
    raw = signup(client)["refresh_token"]

    r = client.post("/auth/logout", json={"refresh_token": raw})
    assert r.status_code == 200

    assert refresh_with(client, raw).status_code == 401


def test_logout_is_idempotent_and_needs_no_auth(client):
    raw = signup(client)["refresh_token"]
    assert client.post("/auth/logout", json={"refresh_token": raw}).status_code == 200
    assert client.post("/auth/logout", json={"refresh_token": raw}).status_code == 200
    assert client.post("/auth/logout", json={"refresh_token": "unknown"}).status_code == 200
    assert client.post("/auth/logout").status_code == 200
    assert client.post("/auth/logout", json={}).status_code == 200


def test_logout_does_not_revoke_other_devices(client):
    phone = signup(client)["refresh_token"]
    tablet = signin(client)["refresh_token"]

    client.post("/auth/logout", json={"refresh_token": phone})

    assert refresh_with(client, tablet).status_code == 200


def test_legacy_logout_with_bearer_only_still_200(client):
    access = signup(client)["access_token"]
    assert client.post("/auth/logout", headers=bearer(access)).status_code == 200


def test_logout_with_stale_token_revokes_latest_of_same_login(client):
    """탈취한 쪽이 101번 회전해 둬도, 원래 토큰으로 로그아웃하면 그 로그인의 최신 토큰까지 폐기된다."""
    original = signup(client)["refresh_token"]
    other_device = signin(client)["refresh_token"]

    latest = original
    for _ in range(101):
        r = refresh_with(client, latest)
        assert r.status_code == 200, r.text
        latest = r.json()["refresh_token"]

    assert client.post("/auth/logout", json={"refresh_token": original}).status_code == 200

    # 같은 로그인의 최신 토큰은 폐기됨
    assert refresh_with(client, latest).status_code == 401
    # 다른 로그인(기기)은 그대로
    assert refresh_with(client, other_device).status_code == 200


def test_rotation_keeps_family_and_new_login_gets_new_family(client, db_session):
    first = signup(client)["refresh_token"]
    rotated = refresh_with(client, first).json()["refresh_token"]
    second_login = signin(client)["refresh_token"]

    def family(raw):
        return db_session.query(RefreshToken).filter(
            RefreshToken.token_hash == hashlib.sha256(raw.encode()).hexdigest()
        ).one().family_id

    assert family(first) == family(rotated)
    assert family(second_login) != family(first)


# ---------------- 비밀번호 변경·탈퇴 ----------------

def test_password_change_revokes_all_refresh_tokens(client):
    first = signup(client)
    second = signin(client)["refresh_token"]

    r = client.post(
        "/users/me/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=bearer(first["access_token"]),
    )
    assert r.status_code == 200, r.text

    assert refresh_with(client, first["refresh_token"]).status_code == 401
    assert refresh_with(client, second).status_code == 401

    # 새 비밀번호로 다시 로그인하면 새 리프레시 토큰은 정상
    assert refresh_with(client, signin(client, NEW_PASSWORD)["refresh_token"]).status_code == 200


def test_account_delete_invalidates_refresh_tokens(client, db_session):
    body = signup(client)

    r = client.delete("/users/me", headers=bearer(body["access_token"]))
    assert r.status_code == 200, r.text

    assert refresh_with(client, body["refresh_token"]).status_code == 401
    db_session.expire_all()
    assert db_session.query(RefreshToken).count() == 0


# ---------------- Bearer만으로 갱신하던 옛 방식은 없앰 (11/29 진우 결정) ----------------

@pytest.mark.parametrize("kwargs", [{}, {"json": {}}, {"json": {"refresh_token": None}}, {"json": {"refresh_token": ""}}])
def test_refresh_with_valid_bearer_but_no_refresh_token_is_401(client, kwargs):
    """유효한 액세스 토큰이 있어도 리프레시 토큰 없이는 갱신할 수 없다 (리프레시 토큰 폐기를 우회하지 못하게)."""
    access = signup(client)["access_token"]
    assert client.post("/auth/refresh", headers=bearer(access), **kwargs).status_code == 401


def test_bearer_cannot_renew_after_logout_or_password_change(client):
    body = signup(client)
    client.post("/auth/logout", json={"refresh_token": body["refresh_token"]})
    assert client.post("/auth/refresh", headers=bearer(body["access_token"])).status_code == 401

    r = client.post(
        "/users/me/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=bearer(body["access_token"]),
    )
    assert r.status_code == 200, r.text
    assert client.post("/auth/refresh", headers=bearer(body["access_token"])).status_code == 401


def test_old_app_can_still_sign_in_and_use_api(client):
    """옛 앱은 refresh_token을 무시하고 access_token만 쓴다. 로그인·API 사용은 그대로 된다."""
    signup(client)
    r = client.post("/auth/signin", data={"username": EMAIL, "password": PASSWORD})
    assert r.status_code == 200
    assert_access_works(client, r.json()["access_token"])


def test_refresh_token_body_works_with_expired_bearer(client, db_session):
    """새 앱: 액세스 토큰이 만료된 상태에서 리프레시 토큰으로 갱신"""
    raw = signup(client)["refresh_token"]
    user_id = db_session.execute(text("SELECT id FROM users")).scalar()
    expired = create_access_token({"sub": str(user_id)}, expires_delta=timedelta(seconds=-10))

    r = client.post("/auth/refresh", json={"refresh_token": raw}, headers=bearer(expired))
    assert r.status_code == 200, r.text
    assert r.json()["refresh_token"]


# ---------------- 액세스 토큰 유효시간 ----------------

def test_access_token_lifetime_defaults_to_24h(client):
    signup_access = signup(client)["access_token"]
    signin_body = signin(client)
    rotated_access = refresh_with(client, signin_body["refresh_token"]).json()["access_token"]

    for token in (signup_access, signin_body["access_token"], rotated_access):
        minutes = access_lifetime_minutes(token)
        assert 1430 < minutes <= 1440


# ---------------- 저장 형태 ----------------

def test_only_hash_of_refresh_token_is_stored(client, db_session):
    raws = [signup(client)["refresh_token"], signin(client)["refresh_token"]]

    rows = db_session.execute(text("SELECT * FROM refresh_tokens")).mappings().all()
    assert len(rows) == 2
    stored_values = [str(v) for row in rows for v in row.values()]
    for raw in raws:
        assert all(raw not in v for v in stored_values)
        assert hashlib.sha256(raw.encode()).hexdigest() in [row["token_hash"] for row in rows]
