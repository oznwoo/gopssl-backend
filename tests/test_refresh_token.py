"""
리프레시 토큰 (노션 23a / 이슈 #23).

- 가입·로그인 → access_token + refresh_token
- /auth/refresh: refresh_token 바디 → 회전 / 바디 없음 + Bearer → 구버전 방식
- 폐기된 리프레시 재사용 → 401 + 그 사용자 리프레시 전부 폐기
- 만료·로그아웃·비밀번호 변경·탈퇴 후 리프레시 401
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


def test_reused_refresh_token_revokes_all_tokens_of_user(client):
    old = signup(client)["refresh_token"]
    other_device = signin(client)["refresh_token"]

    rotated = refresh_with(client, old).json()["refresh_token"]

    # 이미 회전으로 폐기된 토큰을 다시 씀 → 탈취 의심
    r = refresh_with(client, old)
    assert r.status_code == 401

    # 그 사용자의 리프레시 토큰은 전부 폐기됨
    assert refresh_with(client, rotated).status_code == 401
    assert refresh_with(client, other_device).status_code == 401


def test_reuse_does_not_affect_other_users(client):
    old = signup(client)["refresh_token"]
    r = client.post("/auth/signup", json=signup_body("다른원장", "other@example.com", PASSWORD))
    other_user_refresh = r.json()["refresh_token"]

    refresh_with(client, old)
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


# ---------------- 구버전 앱 호환 ----------------

@pytest.mark.parametrize("kwargs", [{}, {"json": {}}, {"json": {"refresh_token": None}}])
def test_legacy_refresh_with_bearer_only(client, kwargs):
    access = signup(client)["access_token"]

    r = client.post("/auth/refresh", headers=bearer(access), **kwargs)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "bearer"
    assert body["refresh_token"] is None
    assert_access_works(client, body["access_token"])
    # 30분 고정이 아니라 로그인과 같은 설정값(기본 24시간)
    assert access_lifetime_minutes(body["access_token"]) > 1430


def test_legacy_refresh_without_any_token_is_401(client):
    signup(client)
    assert client.post("/auth/refresh").status_code == 401


def test_legacy_refresh_with_expired_bearer_is_401(client, db_session):
    signup(client)
    user_id = db_session.execute(text("SELECT id FROM users")).scalar()
    expired = create_access_token({"sub": str(user_id)}, expires_delta=timedelta(seconds=-10))

    assert client.post("/auth/refresh", headers=bearer(expired)).status_code == 401


def test_refresh_token_body_wins_over_expired_bearer(client, db_session):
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
