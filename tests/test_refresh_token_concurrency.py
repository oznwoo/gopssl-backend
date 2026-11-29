"""
리프레시 토큰 회전과 로그아웃·전부 폐기가 겹칠 때 (codex 리뷰 지적 반영).

실제 Postgres 트랜잭션 두 개로 재현한다:
  A: 회전을 시작하고 커밋하지 않은 채 대기 (users 행 잠금 보유)
  B: 다른 스레드에서 로그아웃 / 전부 폐기 → A의 잠금에 막혀 기다려야 한다
  A 커밋 → B 진행·커밋 → 회전으로 새로 만든 토큰도 폐기되어 있어야 한다
"""
import threading

from sqlalchemy import text

from tests.conftest import TestingSessionLocal, signup_body

from core.refresh_tokens import (
  revoke_all_refresh_tokens,
  revoke_refresh_token,
  rotate_refresh_token,
)

BLOCK_CHECK_SECONDS = 0.5


def _signup_refresh(client):
  r = client.post("/auth/signup", json=signup_body("원장", "race@example.com", "goodpass123"))
  assert r.status_code == 200, r.text
  return r.json()["refresh_token"]


def _run_while_rotation_uncommitted(raw, action):
  """A가 회전을 끝내고 커밋하기 전에 B(action)를 시작한다. 회전으로 만든 새 원문을 돌려준다."""
  session_a = TestingSessionLocal()
  session_b = TestingSessionLocal()
  errors = []
  try:
    _, new_raw = rotate_refresh_token(session_a, raw)  # 아직 커밋 안 함

    def run_b():
      try:
        action(session_b)
        session_b.commit()
      except Exception as e:  # pragma: no cover - 실패 시 메시지 확인용
        errors.append(e)
        session_b.rollback()

    t = threading.Thread(target=run_b)
    t.start()
    t.join(BLOCK_CHECK_SECONDS)
    assert t.is_alive(), "B가 A의 잠금을 기다리지 않고 먼저 끝났다 (직렬화 안 됨)"

    session_a.commit()
    t.join(10)
    assert not t.is_alive()
    assert not errors, errors
    return new_raw
  finally:
    session_a.close()
    session_b.close()


def test_logout_during_rotation_revokes_replacement(client):
  raw = _signup_refresh(client)

  new_raw = _run_while_rotation_uncommitted(raw, lambda db: revoke_refresh_token(db, raw))

  # 로그아웃은 이미 회전된 토큰을 받았지만 체인을 따라가 새 토큰까지 폐기해야 한다
  r = client.post("/auth/refresh", json={"refresh_token": new_raw})
  assert r.status_code == 401


def test_revoke_all_during_rotation_revokes_replacement(client, db_session):
  raw = _signup_refresh(client)
  user_id = db_session.execute(text("SELECT id FROM users")).scalar()

  new_raw = _run_while_rotation_uncommitted(raw, lambda db: revoke_all_refresh_tokens(db, user_id))

  r = client.post("/auth/refresh", json={"refresh_token": new_raw})
  assert r.status_code == 401


def test_signin_during_password_change_cannot_escape_revocation(client):
  """비밀번호 변경 트랜잭션이 진행 중일 때 옛 비밀번호로 로그인하면, 변경이 끝난 뒤 판단되어 401이어야 한다."""
  from core.security import hash_password
  from models.user import User

  _signup_refresh(client)
  session_a = TestingSessionLocal()
  result = {}
  try:
    # A: 비밀번호 변경과 같은 순서 (새 해시 설정 → 전부 폐기[users 잠금]) 후 커밋하지 않고 대기
    user = session_a.query(User).filter(User.email == "race@example.com").one()
    user.password = hash_password("newpass4567")
    revoke_all_refresh_tokens(session_a, user.id)

    def run_b():
      result["r"] = client.post("/auth/signin", data={"username": "race@example.com", "password": "goodpass123"})

    t = threading.Thread(target=run_b)
    t.start()
    t.join(BLOCK_CHECK_SECONDS)
    assert t.is_alive(), "로그인이 비밀번호 변경의 잠금을 기다리지 않았다"

    session_a.commit()
    t.join(10)
    assert not t.is_alive()
  finally:
    session_a.close()

  assert result["r"].status_code == 401
