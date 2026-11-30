"""
리프레시 토큰 발급·회전·폐기.

- 토큰은 JWT가 아닌 문자열이다. 로그인·가입의 최초 발급은 무작위(secrets.token_urlsafe(32)),
  회전으로 만드는 새 토큰은 옛 토큰에서 계산한 값(derive_rotated_refresh_token, SECRET_KEY에서 파생한 키의 HMAC)이다.
- DB에는 SHA-256 해시만 저장한다. 원문은 보관하지 않는다.
- 로그인(가입) 한 번에서 회전으로 이어진 토큰들은 같은 family_id를 가진다.
  로그아웃과 재사용 감지는 그 묶음만 폐기하고, 비밀번호 변경·탈퇴는 그 사용자의 모든 묶음을 폐기한다.
  (재사용 감지 때 사용자 전체를 폐기하면, 옛 토큰 하나로 비밀번호 변경 뒤의 새 로그인까지 반복해서 끊을 수 있다)
- 예외: 회전 직후 짧은 유예 시간(REFRESH_TOKEN_REUSE_GRACE_SECONDS, 기본 60초·최대 60초, 0이면 끔) 안에
  옛 토큰이 다시 오고, 그 토큰을 대체한 새 토큰이 아직 쓰이지 않았으면 갱신 응답이 유실·지연된 뒤의 재시도로 본다.
  이때는 같은 새 토큰을 다시 계산해 돌려준다(멱등). 요청 도착 순서와 상관없이 모두 같은 새 토큰을 받는다.
  유예 시간은 처음 회전 시각 기준이다.
- 함수는 commit하지 않는다. 호출한 쪽에서 commit한다.
  (단, 탈취 의심으로 묶음을 폐기하는 경우는 401을 던지기 전에 직접 commit한다)
- 회전·전부 폐기·로그아웃(그리고 로그인)은 users 행을 FOR UPDATE로 잠가 사용자 단위로 직렬화한다.
  그렇지 않으면 갱신과 로그아웃(또는 비밀번호 변경)이 겹칠 때 회전으로 새로 만든 토큰이 폐기를 피해 살아남는다.
"""
import base64
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.config import REFRESH_TOKEN_EXPIRE_DAYS, REFRESH_TOKEN_REUSE_GRACE_SECONDS, SECRET_KEY
from models.refresh_token import RefreshToken
from models.user import User

INVALID_REFRESH_TOKEN = "리프레시 토큰이 유효하지 않거나 만료되었습니다."
_ROTATION_KEY_LABEL = b"gopssl-refresh-rotate-v1"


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


def _rotation_key() -> bytes:
  # 회전용 키: 새 env 없이 SECRET_KEY에서 용도 라벨로 파생한다 (JWT 서명 키를 그대로 쓰지 않는다)
  return hmac.new(SECRET_KEY.encode("utf-8"), _ROTATION_KEY_LABEL, hashlib.sha256).digest()


def derive_rotated_refresh_token(raw: str) -> str:
  """
  옛 토큰 원문에서 회전 후 새 토큰 원문을 계산한다: HMAC-SHA256(회전용 키, 옛 원문)을 URL-safe base64(패딩 없음)로.
  secrets.token_urlsafe(32)와 같은 형식(43자)이다. 같은 옛 토큰이면 항상 같은 값, 키 없이는 계산할 수 없다.
  """
  digest = hmac.new(_rotation_key(), raw.encode("utf-8"), hashlib.sha256).digest()
  return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _new_row(
  db: Session, user_id: int, family_id: Optional[str] = None, raw: Optional[str] = None
) -> Tuple[str, RefreshToken]:
  # raw가 없으면(로그인·가입의 최초 발급) 무작위로 만든다
  if raw is None:
    raw = secrets.token_urlsafe(32)
  row = RefreshToken(
    user_id=user_id,
    family_id=family_id or uuid.uuid4().hex,
    token_hash=hash_refresh_token(raw),
    expires_at=_now() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
  )
  db.add(row)
  return raw, row


def _revoke_family(db: Session, user_id: int, family_id: str) -> int:
  """한 로그인 묶음의 살아 있는 토큰을 폐기한다. 호출 전에 _lock_user로 잠가 둘 것 (commit은 호출한 쪽)."""
  return (
    db.query(RefreshToken)
    .filter(
      RefreshToken.user_id == user_id,
      RefreshToken.family_id == family_id,
      RefreshToken.revoked_at.is_(None),
    )
    .update({RefreshToken.revoked_at: _now()}, synchronize_session=False)
  )


def _unused_successor_within_grace(db: Session, row: RefreshToken) -> Optional[RefreshToken]:
  """
  폐기된 토큰(row)이 다시 왔을 때 응답 유실 후 재시도로 볼 수 있으면, row를 대체한 아직 안 쓰인 새 토큰을 돌려준다.
  아래를 모두 만족해야 한다. 아니면 None (호출한 쪽은 재사용으로 처리). 호출 전에 _lock_user로 잠가 둘 것.
    1. 회전으로 폐기됐다 (replaced_by 있음). 로그아웃·비밀번호 변경·묶음 폐기로 폐기된 토큰은 해당하지 않는다
    2. 폐기된 지 유예 시간(REFRESH_TOKEN_REUSE_GRACE_SECONDS) 이하다. 0이면 이 기능은 꺼진다
    3. 대체한 새 토큰이 아직 쓰이지도 폐기되지도 않았다. 이미 쓰였다면 앱이 응답을 받았다는 뜻이다
  """
  grace = REFRESH_TOKEN_REUSE_GRACE_SECONDS
  if grace <= 0 or row.replaced_by is None:
    return None
  if _now() - row.revoked_at > timedelta(seconds=grace):
    return None
  successor = _reload(db, row.replaced_by)
  if successor is None or successor.revoked_at is not None:
    return None
  if successor.user_id != row.user_id or successor.family_id != row.family_id:
    return None
  return successor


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
  - 만료 전인데 이미 폐기된 토큰
    - 회전 직후 유예 시간 안이고 대체한 새 토큰이 아직 안 쓰였으면 → 응답 유실·지연 후 재시도로 보고,
      대체 토큰이 계산 값이면 같은 새 토큰을 다시 돌려준다(DB 변경 없음). 계산 값이 아니면(이전 방식으로 만든 토큰)
      안 쓰인 새 토큰을 폐기한 뒤 같은 묶음의 새 토큰을 발급한다 (조건은 _unused_successor_within_grace)
    - 그 밖에는 → 그 묶음(같은 로그인) 전부 폐기(commit) 후 401. 다른 로그인은 건드리지 않는다
  """
  found = _find_by_raw(db, raw)
  if found is None:
    raise _unauthorized()

  # 같은 토큰으로 동시에 갱신하거나 로그아웃·전부 폐기와 겹쳐도 한 번에 하나만 진행되게 잠근 뒤 다시 읽는다.
  _lock_user(db, found.user_id)
  row = _reload(db, found.id)
  if row is None:  # 그 사이 탈퇴로 삭제됨
    raise _unauthorized()

  # 만료 검사를 재사용 검사보다 먼저 한다. 만료된 옛 토큰은 그냥 401로 끝내고 묶음 폐기를 일으키지 않는다.
  # (순서가 반대면 만료된 옛 토큰 하나로 비밀번호 변경·재로그인 뒤의 새 토큰까지 언제든 끊을 수 있다)
  if row.expires_at <= _now():
    raise _unauthorized()

  if row.revoked_at is not None:
    successor = _unused_successor_within_grace(db, row)
    if successor is not None:
      # 응답 유실·지연 후 재시도로 본다. row.revoked_at은 그대로 둔다 → 유예 시간은 처음 회전 시각 기준이다.
      # 대체 토큰이 row에서 계산한 값이면, 같은 새 토큰을 다시 돌려준다(멱등). 폐기도 새 행도 없다.
      # → 요청이 어떤 순서로 도착하든 같은 옛 토큰으로 온 요청은 모두 같은 새 토큰을 받는다.
      expected = derive_rotated_refresh_token(raw)
      if hmac.compare_digest(hash_refresh_token(expected), successor.token_hash):
        return row.user_id, expected

      # 계산 값이 아닌 대체 토큰(이 방식 이전에 무작위로 만든 것)은 이전 처리 그대로:
      # 받지 못한 새 토큰은 replaced_by 없이 폐기하고 같은 묶음에서 다시 발급한다.
      # → 나중에 버린 토큰이 오면 재시도가 아니라 재사용으로 처리된다.
      successor.revoked_at = _now()
      new_raw, new_row = _new_row(db, row.user_id, family_id=row.family_id)
      db.flush()
      row.replaced_by = new_row.id
      return row.user_id, new_raw

    # 아직 만료 전인 폐기된 토큰의 재사용 = 탈취 의심. 누가 진짜인지 모르므로 그 로그인 묶음을 통째로 끊는다.
    # 이미 폐기된 옛 묶음이면 바뀌는 것이 없다 → 비밀번호 변경 뒤 새 로그인(새 묶음)은 영향받지 않는다.
    _revoke_family(db, row.user_id, row.family_id)
    db.commit()
    raise _unauthorized()

  # 정상 회전: 새 토큰은 무작위가 아니라 옛 토큰에서 계산한 값이다 (유예 재시도 때 같은 값을 다시 줄 수 있게)
  new_raw, new_row = _new_row(db, row.user_id, family_id=row.family_id, raw=derive_rotated_refresh_token(raw))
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
  _revoke_family(db, found.user_id, found.family_id)
