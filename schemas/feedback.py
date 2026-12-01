from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator

FEEDBACK_CONTENT_MAX_LENGTH = 2000


# POST /feedback 요청. email 등 다른 필드를 보내도 무시된다 (Pydantic 기본 extra="ignore")
class FeedbackCreate(BaseModel):
  content: str
  app_version: Optional[str] = Field(default=None, max_length=50)
  device_model: Optional[str] = Field(default=None, max_length=100)

  @field_validator("content")
  @classmethod
  def _check_content(cls, v: str) -> str:
    v = v.strip()
    if not v:
      raise ValueError("피드백 내용을 입력해 주세요.")
    if len(v) > FEEDBACK_CONTENT_MAX_LENGTH:
      raise ValueError("피드백은 {}자 이하로 입력해 주세요.".format(FEEDBACK_CONTENT_MAX_LENGTH))
    return v


class FeedbackRead(BaseModel):
  id: int
  created_at: datetime


class AppConfig(BaseModel):
  feedback_banner_enabled: bool
