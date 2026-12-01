"""
피드백 알림 메일 발송 (이슈 #30).

- Gmail SMTP 기준: SMTP_HOST:SMTP_PORT(587)에 smtplib.SMTP로 접속한 뒤 STARTTLS. 465(SMTP_SSL)는 쓰지 않는다
- 표준 라이브러리(smtplib, email.message)만 쓴다
- 라우터가 BackgroundTasks로 호출한다 → 응답을 늦추지 않고, 여기서 난 예외는 밖으로 던지지 않는다
- 설정(받는 주소·호스트·계정·비밀번호) 중 하나라도 비어 있으면 보내지 않는다 (로컬·테스트)
- 로그에는 feedback id와 실패 사유(예외 종류, SMTP 응답 코드)만 남긴다.
  피드백 내용·이메일 주소·SMTP 응답 문구는 남기지 않는다 (손님 정보나 주소가 섞일 수 있다)
"""
import logging
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Optional

from core import config

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9), "KST")
SMTP_TIMEOUT_SECONDS = 10
NO_STORE_NAME = "(가게 이름 없음)"


def _one_line(value: str) -> str:
  """메일 헤더에 넣을 값: 줄바꿈 등 공백을 한 칸으로 (헤더 주입 방지)."""
  return " ".join(value.split())


def _is_configured() -> bool:
  return all((config.FEEDBACK_MAIL_TO, config.SMTP_HOST, config.SMTP_USER, config.SMTP_PASSWORD))


def _failure_reason(exc: Exception) -> str:
  reason = type(exc).__name__
  code = getattr(exc, "smtp_code", None)
  if isinstance(code, int):
    reason += " smtp_code={}".format(code)
  return reason


def build_feedback_message(
  feedback_id: int,
  store_name: Optional[str],
  email: str,
  content: str,
  app_version: Optional[str],
  device_model: Optional[str],
  created_at: datetime,
) -> EmailMessage:
  store = _one_line(store_name or "") or NO_STORE_NAME
  reply_to = _one_line(email)

  msg = EmailMessage()
  msg["Subject"] = "[피드백] {} ({})".format(store, reply_to)
  msg["From"] = _one_line(config.SMTP_USER)
  msg["To"] = _one_line(config.FEEDBACK_MAIL_TO)
  msg["Reply-To"] = reply_to
  msg.set_content(
    "{content}\n\n"
    "---\n"
    "가게: {store}\n"
    "이메일: {email}\n"
    "앱 버전: {app_version}\n"
    "기기: {device_model}\n"
    "시각: {sent_at}\n"
    "피드백 ID: {feedback_id}\n".format(
      content=content,
      store=store,
      email=reply_to,
      app_version=app_version or "-",
      device_model=device_model or "-",
      sent_at=created_at.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
      feedback_id=feedback_id,
    )
  )
  return msg


def send_feedback_mail(
  feedback_id: int,
  store_name: Optional[str],
  email: str,
  content: str,
  app_version: Optional[str],
  device_model: Optional[str],
  created_at: datetime,
) -> None:
  """피드백 알림 메일을 보낸다. 실패해도 예외를 던지지 않고 로그만 남긴다."""
  if not _is_configured():
    logger.info("feedback mail skipped: feedback_id=%s reason=smtp_not_configured", feedback_id)
    return

  try:
    msg = build_feedback_message(
      feedback_id, store_name, email, content, app_version, device_model, created_at
    )
    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
      smtp.ehlo()
      smtp.starttls(context=ssl.create_default_context())
      smtp.ehlo()
      smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
      smtp.send_message(msg)
  except Exception as exc:  # 메일 실패가 요청·서버에 영향을 주지 않게 전부 잡는다
    logger.warning("feedback mail failed: feedback_id=%s reason=%s", feedback_id, _failure_reason(exc))
    return

  logger.info("feedback mail sent: feedback_id=%s", feedback_id)
