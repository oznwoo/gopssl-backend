"""
리프레시 토큰 발급·회전·폐기.

- 토큰은 JWT가 아닌 무작위 문자열(secrets.token_urlsafe(32))이다.
- DB에는 SHA-256 해시만 저장한다. 원문은 발급 응답에서 한 번만 내려간다.
- 함수는 commit하지 않는다. 호출한 쪽에서 commit한다.
  (단, 탈취 의심으로 전부 폐기하는 경우는 401을 던지기 전에 직접 commit한다)
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.config import REFRESH_TOKEN_EXPIRE_DAYS
from models.refresh_token import RefreshToken

INVALID_REFRESH_TOKEN = "리프레시 토큰이 유효하지 않거나 만료되었습니다."


def _now() -> datetime:
  return datetime.now(timezone.utc)


def hash_refresh_token(raw: str) -> str:
  return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _unauthorized() -> HTTPException:
  return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_REFRESH_TOKEN)


def _new_row(db: Session, user_id: int) -> Tuple[str, RefreshToken]:
  raw = secrets.token_urlsafe(32)
  row = RefreshToken(
    user_id=user_id,
    token_hash=hash_refresh_token(raw),
    expires_at=_now() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
  )
  db.add(row)
  return raw, row


def issue_refresh_token(db: Session, user_id: int) -> str:
  """새 리프레시 토큰을 만들고 원문을 돌려준다 (commit은 호출한 쪽)."""
  raw, _ = _new_row(db, user_id)
  return raw


def revoke_all_refresh_tokens(db: Session, user_id: int) -> int:
  """그 사용자의 아직 폐기되지 않은 리프레시 토큰을 전부 폐기한다 (commit은 호출한 쪽)."""
  return (
    db.query(RefreshToken)
    .filter(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
    .update({RefreshToken.revoked_at: _now()}, synchronize_session=False)
  )


def rotate_refresh_token(db: Session, raw: str) -> Tuple[int, str]:
  """
  리프레시 토큰을 검증하고 새 토큰으로 바꾼다. (user_id, 새 원문)을 돌려준다 (commit은 호출한 쪽).

  - 없음·해시 불일치·만료 → 401
  - 이미 폐기된 토큰 → 그 사용자 토큰 전부 폐기(commit) 후 401
  """
  # 같은 토큰으로 동시에 갱신해도 둘 다 성공하지 않도록 행을 잠근다.
  row = (
    db.query(RefreshToken)
    .filter(RefreshToken.token_hash == hash_refresh_token(raw))
    .with_for_update()
    .first()
  )
  if row is None:
    raise _unauthorized()

  if row.revoked_at is not None:
    # 폐기된 토큰의 재사용 = 탈취 의심. 그 사용자의 살아 있는 토큰을 모두 끊는다.
    revoke_all_refresh_tokens(db, row.user_id)
    db.commit()
    raise _unauthorized()

  if row.expires_at <= _now():
    raise _unauthorized()

  new_raw, new_row = _new_row(db, row.user_id)
  db.flush()  # new_row.id 확보
  row.revoked_at = _now()
  row.replaced_by = new_row.id
  return row.user_id, new_raw


def revoke_refresh_token(db: Session, raw: str) -> None:
  """리프레시 토큰 하나를 폐기한다. 없거나 이미 폐기돼도 조용히 넘어간다(멱등, commit은 호출한 쪽)."""
  row = (
    db.query(RefreshToken)
    .filter(RefreshToken.token_hash == hash_refresh_token(raw))
    .first()
  )
  if row is not None and row.revoked_at is None:
    row.revoked_at = _now()
