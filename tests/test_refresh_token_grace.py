"""회전 응답 유실 후 유예 재시도와 재사용 감지 (로컬 Postgres)."""
import hashlib
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone

import pytest

from core.config import parse_reuse_grace_seconds
from core.refresh_tokens import derive_rotated_refresh_token, rotate_refresh_token
from models.refresh_token import RefreshToken
from tests.conftest import TestingSessionLocal
from tests.test_refresh_token import (
    NEW_PASSWORD,
    PASSWORD,
    assert_access_works,
    bearer,
    refresh_with,
    signin,
    signup,
)
from tests.test_refresh_token_concurrency import BLOCK_CHECK_SECONDS


@pytest.fixture(autouse=True)
def _enable_grace(monkeypatch):
    monkeypatch.setattr("core.refresh_tokens.REFRESH_TOKEN_REUSE_GRACE_SECONDS", 60)


def _row(db, raw):
    return db.query(RefreshToken).filter(
        RefreshToken.token_hash == hashlib.sha256(raw.encode("utf-8")).hexdigest()
    ).populate_existing().one()


def _rotate(client, raw):
    response = refresh_with(client, raw)
    assert response.status_code == 200
    return response.json()


def _assert_family_revoked(db, raw):
    row = _row(db, raw)
    assert db.query(RefreshToken).filter(
        RefreshToken.user_id == row.user_id,
        RefreshToken.family_id == row.family_id,
        RefreshToken.revoked_at.is_(None),
    ).count() == 0


def test_grace_retry_returns_same_token_without_creating_rows(client, db_session):
    """23e: 유예 재시도는 응답 유실 때도 같은 R2를 반환하므로 폐기·추가 행이 없어야 한다."""
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    original_revoked_at = _row(db_session, r1).revoked_at
    original_count = db_session.query(RefreshToken).count()

    body = _rotate(client, r1)
    assert body["refresh_token"] == r2
    assert_access_works(client, body["access_token"])
    assert db_session.query(RefreshToken).count() == original_count

    first = _row(db_session, r1)
    current = _row(db_session, r2)
    assert first.family_id == current.family_id
    assert first.replaced_by == current.id
    assert first.revoked_at == original_revoked_at
    assert current.revoked_at is None
    assert current.replaced_by is None
    _rotate(client, r2)


def test_out_of_order_retry_keeps_app_stored_refresh_token_valid(client):
    """B 응답을 저장한 뒤 늦게 도착한 A 요청도 같은 토큰을 받아 로그아웃을 일으키지 않는다."""
    r1 = signup(client)["refresh_token"]
    # B(R1)가 먼저 도착해 회전하고 앱이 그 응답의 R2를 저장한다.
    stored_r2 = _rotate(client, r1)["refresh_token"]
    # 뒤늦게 도착한 A(R1)는 앱이 이미 저장한 토큰을 무효화하면 안 된다.
    assert _rotate(client, r1)["refresh_token"] == stored_r2
    body = _rotate(client, stored_r2)
    assert_access_works(client, body["access_token"])
    latest = _rotate(client, body["refresh_token"])
    assert_access_works(client, latest["access_token"])


def test_grace_retry_replaces_legacy_random_successor(client, db_session):
    """배포 전 무작위 대체 토큰은 23c 방식으로 폐기하고 같은 family에 새로 발급한다."""
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    first = _row(db_session, r1)
    original_revoked_at = first.revoked_at
    successor = _row(db_session, r2)
    legacy_raw = secrets.token_urlsafe(32)
    successor.token_hash = hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest()
    db_session.commit()
    original_count = db_session.query(RefreshToken).count()

    new_raw = _rotate(client, r1)["refresh_token"]
    assert new_raw != derive_rotated_refresh_token(r1)
    assert db_session.query(RefreshToken).count() == original_count + 1
    first = _row(db_session, r1)
    discarded = _row(db_session, legacy_raw)
    current = _row(db_session, new_raw)
    assert discarded.revoked_at is not None
    assert discarded.replaced_by is None
    assert first.replaced_by == current.id
    assert first.revoked_at == original_revoked_at
    assert first.user_id == discarded.user_id == current.user_id
    assert first.family_id == discarded.family_id == current.family_id
    assert current.revoked_at is None
    _rotate(client, new_raw)


def test_rotated_token_is_deterministic_and_initial_tokens_are_random(client):
    r1 = signup(client)["refresh_token"]
    login_raw = signin(client)["refresh_token"]
    expected = derive_rotated_refresh_token(r1)
    assert derive_rotated_refresh_token(r1) == expected
    assert derive_rotated_refresh_token(login_raw) != expected
    assert len(expected) == 43
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", expected) is not None
    assert "=" not in expected
    assert login_raw != expected
    assert r1 != login_raw
    assert _rotate(client, r1)["refresh_token"] == expected


def test_rotation_and_grace_retry_store_only_sha256_hashes(client, db_session):
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    assert _rotate(client, r1)["refresh_token"] == r2

    first = _row(db_session, r1)
    rows = db_session.query(RefreshToken).filter(
        RefreshToken.user_id == first.user_id,
        RefreshToken.family_id == first.family_id,
    ).all()
    assert len(rows) == 2
    hashes = {row.token_hash for row in rows}
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) is not None for value in hashes)
    assert all(raw not in hashes for raw in (r1, r2))
    assert hashes == {hashlib.sha256(raw.encode("utf-8")).hexdigest() for raw in (r1, r2)}


def test_grace_retry_token_can_rotate(client):
    r1 = signup(client)["refresh_token"]
    _rotate(client, r1)
    r3 = _rotate(client, r1)["refresh_token"]
    body = _rotate(client, r3)
    assert_access_works(client, body["access_token"])


def test_retry_after_grace_revokes_family(client, db_session):
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    _row(db_session, r1).revoked_at = datetime.now(timezone.utc) - timedelta(seconds=61)
    db_session.commit()

    assert refresh_with(client, r1).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r2).status_code == 401


def test_retry_with_used_successor_revokes_family(client, db_session):
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    r3 = _rotate(client, r2)["refresh_token"]

    assert refresh_with(client, r1).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r3).status_code == 401


def test_repeated_retry_returns_same_token_without_extending_original_grace(client, db_session):
    """23e: 반복 재시도도 같은 R2를 돌려주며 최초 회전 기준 유예를 연장하지 않는다."""
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    original_revoked_at = _row(db_session, r1).revoked_at
    for _ in range(2):
        assert _rotate(client, r1)["refresh_token"] == r2
        assert _row(db_session, r1).revoked_at == original_revoked_at

    first = _row(db_session, r1)
    current = _row(db_session, r2)
    assert first.replaced_by == current.id
    assert first.family_id == current.family_id
    assert current.revoked_at is None

    first.revoked_at = datetime.now(timezone.utc) - timedelta(seconds=61)
    db_session.commit()
    assert refresh_with(client, r1).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r2).status_code == 401


@pytest.mark.parametrize("logout_original", [False, True], ids=["logout-r2", "logout-r1"])
def test_logout_prevents_grace_retry(client, db_session, logout_original):
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    response = client.post("/auth/logout", json={"refresh_token": r1 if logout_original else r2})
    assert response.status_code == 200

    assert refresh_with(client, r1).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r2).status_code == 401


def test_password_change_prevents_grace_retry(client, db_session):
    body = signup(client)
    r1 = body["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    response = client.post(
        "/users/me/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=bearer(body["access_token"]),
    )
    assert response.status_code == 200

    assert refresh_with(client, r1).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r2).status_code == 401


def test_zero_grace_keeps_immediate_reuse_detection(client, db_session, monkeypatch):
    monkeypatch.setattr("core.refresh_tokens.REFRESH_TOKEN_REUSE_GRACE_SECONDS", 0)
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]

    assert refresh_with(client, r1).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r2).status_code == 401


def test_expiration_precedes_revoked_token_reuse(client, db_session):
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    first = _row(db_session, r1)
    assert first.revoked_at is not None
    assert first.replaced_by is not None
    first.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()

    assert refresh_with(client, r1).status_code == 401
    assert _row(db_session, r2).revoked_at is None
    _rotate(client, r2)


def test_concurrent_same_token_retry_returns_same_single_active_token(client, db_session):
    """23e: 직렬화된 두 트랜잭션도 같은 R2를 반환하므로 첫 응답 토큰이 폐기되지 않는다."""
    r1 = signup(client)["refresh_token"]
    first = _row(db_session, r1)
    user_id, family_id = first.user_id, first.family_id
    db_session.rollback()
    session_a = TestingSessionLocal()
    session_b = TestingSessionLocal()
    started = threading.Event()
    result = {}
    errors = []
    thread = None
    try:
        a_user_id, r2 = rotate_refresh_token(session_a, r1)
        assert a_user_id == user_id

        def run_b():
            try:
                started.set()
                result["rotation"] = rotate_refresh_token(session_b, r1)
                session_b.commit()
            except Exception as exc:  # pragma: no cover - 실패 진단용
                errors.append(type(exc).__name__)
                session_b.rollback()

        thread = threading.Thread(target=run_b)
        thread.start()
        assert started.wait(5), "B 스레드가 시작되지 않았다"
        thread.join(BLOCK_CHECK_SECONDS)
        assert thread.is_alive(), "B가 A의 잠금을 기다리지 않고 끝났다"

        session_a.commit()
        thread.join(10)
        assert not thread.is_alive(), "A 커밋 후에도 B가 끝나지 않았다"
        assert not errors, errors
        b_user_id, r3 = result["rotation"]
        assert b_user_id == user_id
        assert r3 == r2
        active = db_session.query(RefreshToken).filter(
            RefreshToken.user_id == user_id,
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        ).all()
        assert len(active) == 1
        assert active[0].token_hash == hashlib.sha256(r2.encode()).hexdigest()
        assert _row(db_session, r1).replaced_by == active[0].id
        current = _row(db_session, r2)
        assert current.id == active[0].id
        assert current.revoked_at is None
        assert current.replaced_by is None
    finally:
        # 도중 실패해도 A의 잠금을 먼저 풀어 B가 세션을 사용한 채 남지 않게 한다.
        session_a.rollback()
        session_a.close()
        if thread is not None:
            thread.join(10)
        if thread is None or not thread.is_alive():
            session_b.close()


def test_grace_retry_preserves_response_keys(client):
    r1 = signup(client)["refresh_token"]
    _rotate(client, r1)
    body = _rotate(client, r1)
    assert set(body) == {"access_token", "token_type", "refresh_token"}
    assert body["token_type"] == "bearer"


@pytest.mark.parametrize("raw, expected", [
    (None, 60), ("", 60), ("30", 30), ("0", 0),
    ("61", 60), ("3600", 60), ("-5", 0),
])
def test_parse_reuse_grace_seconds(raw, expected):
    assert parse_reuse_grace_seconds(raw) == expected


def test_parse_reuse_grace_seconds_rejects_non_numeric_value():
    with pytest.raises(ValueError):
        parse_reuse_grace_seconds("abc")
