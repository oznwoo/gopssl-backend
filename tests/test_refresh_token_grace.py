"""회전 응답 유실 후 유예 재시도와 재사용 감지 (로컬 Postgres)."""
import hashlib
import threading
from datetime import datetime, timedelta, timezone

import pytest

from core.config import parse_reuse_grace_seconds
from core.refresh_tokens import rotate_refresh_token
from models.refresh_token import RefreshToken
from tests.conftest import TestingSessionLocal
from tests.test_refresh_token import (
    NEW_PASSWORD,
    PASSWORD,
    assert_access_works,
    bearer,
    refresh_with,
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


def test_grace_retry_replaces_lost_response_and_discarded_token_revokes_family(client, db_session):
    r1 = signup(client)["refresh_token"]
    r2 = _rotate(client, r1)["refresh_token"]
    original_revoked_at = _row(db_session, r1).revoked_at

    body = _rotate(client, r1)
    r3 = body["refresh_token"]
    assert len({hashlib.sha256(raw.encode()).hexdigest() for raw in (r1, r2, r3)}) == 3
    assert_access_works(client, body["access_token"])

    first = _row(db_session, r1)
    discarded = _row(db_session, r2)
    current = _row(db_session, r3)
    assert first.family_id == discarded.family_id == current.family_id
    assert first.replaced_by == current.id
    assert first.revoked_at == original_revoked_at
    assert discarded.revoked_at is not None
    assert discarded.replaced_by is None
    assert current.revoked_at is None

    assert refresh_with(client, r2).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r3).status_code == 401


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


def test_repeated_retry_does_not_extend_original_grace(client, db_session):
    r1 = signup(client)["refresh_token"]
    _rotate(client, r1)
    original_revoked_at = _row(db_session, r1).revoked_at
    r3 = _rotate(client, r1)["refresh_token"]
    r4 = _rotate(client, r1)["refresh_token"]

    first = _row(db_session, r1)
    discarded = _row(db_session, r3)
    current = _row(db_session, r4)
    assert first.revoked_at == original_revoked_at
    assert first.replaced_by == current.id
    assert first.family_id == discarded.family_id == current.family_id
    assert discarded.revoked_at is not None
    assert discarded.replaced_by is None
    assert current.revoked_at is None

    first.revoked_at = datetime.now(timezone.utc) - timedelta(seconds=61)
    db_session.commit()
    assert refresh_with(client, r1).status_code == 401
    _assert_family_revoked(db_session, r1)
    assert refresh_with(client, r4).status_code == 401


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


def test_concurrent_same_token_retry_leaves_only_second_transaction_token(client, db_session):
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
        active = db_session.query(RefreshToken).filter(
            RefreshToken.user_id == user_id,
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        ).all()
        assert len(active) == 1
        assert active[0].token_hash == hashlib.sha256(r3.encode()).hexdigest()
        assert _row(db_session, r1).replaced_by == active[0].id
        discarded = _row(db_session, r2)
        assert discarded.revoked_at is not None
        assert discarded.replaced_by is None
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
