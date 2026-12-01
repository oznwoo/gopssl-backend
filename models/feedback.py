from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.sql import func

from database.session import Base


class Feedback(Base):
  """
  베타 피드백 (이슈 #30).

  - email은 보낸 시점의 가입 이메일이다 (요청 값이 아니라 토큰 사용자 기준). 답장용
  - 회원 탈퇴 시 users 삭제와 함께 지워진다 (ON DELETE CASCADE)
  - 운영·베타 DB 스키마는 docs/migrations/2026-12-feedback-*.sql (운영은 RLS 켜기 포함)
  """
  __tablename__ = "feedback"
  __table_args__ = (
    CheckConstraint("char_length(content) BETWEEN 1 AND 2000", name="ck_feedback_content_length"),
    # 도배 방지(사용자별 최근 1분 건수) 조회용
    Index("ix_feedback_user_id_created_at", "user_id", "created_at"),
  )

  id = Column(Integer, primary_key=True, index=True)
  user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
  email = Column(String(100), nullable=False)
  content = Column(Text, nullable=False)
  app_version = Column(String(50), nullable=True)
  device_model = Column(String(100), nullable=True)
  created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
