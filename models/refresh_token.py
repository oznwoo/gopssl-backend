from sqlalchemy import Column, Integer, String, DateTime, ForeignKey
from sqlalchemy.sql import func
from database.session import Base


class RefreshToken(Base):
  """
  리프레시 토큰. 원문은 클라이언트만 갖고, DB에는 SHA-256 해시만 저장한다.

  - 갱신할 때마다 새 토큰을 발급하고 이전 토큰은 revoked_at을 기록한다(회전).
  - 로그인 한 번에서 회전으로 이어진 토큰은 같은 family_id를 가진다.
  - 폐기된 토큰이 다시 쓰이면 탈취로 보고 그 묶음을 폐기한다. 로그아웃도 그 묶음을 폐기한다.
    (회전 직후 짧은 유예 시간 안의 재시도는 예외. core/refresh_tokens.py 참고)
  - 비밀번호 변경·탈퇴는 그 사용자의 모든 묶음을 폐기한다.
  - 회원 탈퇴 시 users 삭제와 함께 DB에서 지워진다(ON DELETE CASCADE).
  """
  __tablename__ = "refresh_tokens"

  id = Column(Integer, primary_key=True, index=True)
  user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
  # 같은 로그인에서 회전으로 이어진 토큰 묶음 (uuid4 hex)
  family_id = Column(String(32), nullable=False, index=True)
  token_hash = Column(String(64), unique=True, nullable=False)
  expires_at = Column(DateTime(timezone=True), nullable=False)
  created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
  revoked_at = Column(DateTime(timezone=True), nullable=True)
  # 회전으로 이 토큰을 대체한 새 토큰의 id (추적용)
  replaced_by = Column(Integer, nullable=True)
