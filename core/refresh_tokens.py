"""
리프레시 토큰 발급·회전·폐기.

- 토큰은 JWT가 아닌 무작위 문자열(secrets.token_urlsafe(32))이다.
- DB에는 SHA-256 해시만 저장한다. 원문은 발급 응답에서 한 번만 내려간다.
- 로그인(가입) 한 번에서 회전으로 이어진 토큰들은 같은 family_id를 가진다. 로그아웃은 그 묶음 전체를 폐기한다.
- 함수는 commit하지 않는다. 호출한 쪽에서 commit한다.
  (단, 탈취 의심으로 전부 폐기하는 경우는 401을 던지기 전에 직접 commit한다)
- 회전·전부 폐기·로그아웃(그리고 로그인)은 users 행을 FOR UPDATE로 잠가 사용자 단위로 직렬화한다.
  그렇지 않으면 갱신과 로그아웃(또는 비밀번호 변경)이 겹칠 때 회전으로 새로 만든 토큰이 폐기를 피해 살아남는다.
"""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.config import REFRESH_TOKEN_EXPIRE_DAYS
from models.refresh_token import RefreshToken
from models.user import User

INVALID_REFRESH_TOKEN = "리프레시 토큰이 유효하지 않거나 만료되었습니다."


def _now() -> datetime:
  return datetime.now(timezone.utc)


def hash_refresh_token(raw: str) -> str:
  return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _unauthorized() -> HTTPException:
  return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=INVALID_REFRESH_TOKEN)


def _lock_user(db: Session, user_id: int) -> None:
  """그 사용자의 리프레시 토큰 변경을 직렬화한다. 트랜잭션이 끝날 때(commit/rollback) 풀린다."""
  db.query(User.id).filter(User.id == user_id).with_for_update().first()


def _find_by_raw(db: Session, raw: str):
  return db.query(RefreshToken).filter(RefreshToken.token_hash == hash_refresh_token(raw)).first()


def _reload(db: Session, row_id: int):
  # 잠금을 얻은 뒤 다른 트랜잭션이 커밋한 최신 값을 읽는다
  return db.query(RefreshToken).filter(RefreshToken.id == row_id).populate_existing().first()


def _new_row(db: Session, user_id: int, family_id: Optional[str] = None) -> Tuple[str, RefreshToken]:
  raw = secrets.token_urlsafe(32)
  row = RefreshToken(
    user_id=user_id,
    family_id=family_id or uuid.uuid4().hex,
    token_hash=hash_refresh_token(raw),
    expires_at=_now() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
  )
  db.add(row)
  return raw, row


def issue_refresh_token(db: Session, user_id: int) -> str:
  """새 로그인용 리프레시 토큰(새 묶음)을 만들고 원문을 돌려준다 (commit은 호출한 쪽)."""
  raw, _ = _new_row(db, user_id)
  return raw


def revoke_all_refresh_tokens(db: Session, user_id: int) -> int:
  """그 사용자의 아직 폐기되지 않은 리프레시 토큰을 전부 폐기한다 (commit은 호출한 쪽)."""
  _lock_user(db, user_id)
  return (
    db.query(RefreshToken)
    .filter(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
    .update({RefreshToken.revoked_at: _now()}, synchronize_session=False)
  )


def rotate_refresh_token(db: Session, raw: str) -> Tuple[int, str]:
  """
  리프레시 토큰을 검증하고 같은 묶음의 새 토큰으로 바꾼다. (user_id, 새 원문)을 돌려준다 (commit은 호출한 쪽).

  - 없음·해시 불일치·만료 → 401
  - 만료 전인데 이미 폐기된 토큰 → 그 사용자 토큰 전부 폐기(commit) 후 401
  """
  found = _find_by_raw(db, raw)
  if found is None:
    raise _unauthorized()

  # 같은 토큰으로 동시에 갱신하거나 로그아웃·전부 폐기와 겹쳐도 한 번에 하나만 진행되게 잠근 뒤 다시 읽는다.
  _lock_user(db, found.user_id)
  row = _reload(db, found.id)
  if row is None:  # 그 사이 탈퇴로 삭제됨
    raise _unauthorized()

  # 만료 검사를 재사용 검사보다 먼저 한다. 만료된 옛 토큰은 그냥 401로 끝내고 전부 폐기를 일으키지 않는다.
  # (순서가 반대면 만료된 옛 토큰 하나로 비밀번호 변경·재로그인 뒤의 새 토큰까지 언제든 끊을 수 있다)
  if row.expires_at <= _now():
    raise _unauthorized()

  if row.revoked_at is not None:
    # 아직 만료 전인 폐기된 토큰의 재사용 = 탈취 의심. 그 사용자의 살아 있는 토큰을 모두 끊는다.
    revoke_all_refresh_tokens(db, row.user_id)
    db.commit()
    raise _unauthorized()

  new_raw, new_row = _new_row(db, row.user_id, family_id=row.family_id)
  db.flush()  # new_row.id 확보
  row.revoked_at = _now()
  row.replaced_by = new_row.id
  return row.user_id, new_raw


def revoke_refresh_token(db: Session, raw: str) -> None:
  """
  로그아웃: 보낸 토큰이 속한 묶음(그 로그인에서 회전으로 이어진 토큰 전부)을 폐기한다.
  보낸 토큰이 이미 회전됐더라도(로그아웃과 갱신이 겹침, 탈취 후 여러 번 회전 등) 같은 묶음의 최신 토큰까지 폐기된다.
  다른 기기(다른 로그인)의 토큰은 건드리지 않는다. 없거나 이미 폐기돼도 조용히 넘어간다(멱등, commit은 호출한 쪽).
  """
  found = _find_by_raw(db, raw)
  if found is None:
    return

  _lock_user(db, found.user_id)
  (
    db.query(RefreshToken)
    .filter(
      RefreshToken.user_id == found.user_id,
      RefreshToken.family_id == found.family_id,
      RefreshToken.revoked_at.is_(None),
    )
    .update({RefreshToken.revoked_at: _now()}, synchronize_session=False)
  )
