import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from core.feedback_mail import send_feedback_mail
from database.session import get_db
from dependencies import get_current_user
from models.feedback import Feedback
from models.user import User
from schemas.feedback import FeedbackCreate, FeedbackRead

router = APIRouter(tags=["feedback"])

# 도배 방지: 같은 사용자가 최근 RATE_LIMIT_WINDOW 안에 RATE_LIMIT_COUNT건을 보냈으면 429
RATE_LIMIT_COUNT = 3
RATE_LIMIT_WINDOW = timedelta(minutes=1)
RATE_LIMITED = "피드백은 1분에 3건까지 보낼 수 있습니다. 잠시 후 다시 시도해 주세요."
SAVE_FAILED = "피드백을 저장하지 못했습니다. 잠시 후 다시 시도해 주세요."

logger = logging.getLogger(__name__)


@router.post("/feedback", response_model=FeedbackRead, status_code=201)
def create_feedback(
  body: FeedbackCreate,
  background_tasks: BackgroundTasks,
  db: Session = Depends(get_db),
  current_user: User = Depends(get_current_user),
):
  # 필요한 사용자 값은 처음에 일반 값으로 복사해 둔다. 이 아래(특히 오류 처리·commit 이후)에서는 ORM 속성에 접근하지 않는다.
  # - rollback·commit 뒤에는 ORM 객체가 만료되어, 속성에 접근하면 DB를 다시 조회한다.
  #   DB 장애 중이면 그 조회가 실패하고, 원래 INSERT 예외(이메일·내용 포함)가 예외 체인으로 서버 로그에 남는다.
  # - commit 뒤 재조회는 새 트랜잭션을 열어, 메일(BackgroundTask)이 끝날 때까지 DB 연결을 붙잡는다.
  user_id = current_user.id
  user_email = current_user.email  # 요청 값이 아니라 토큰 사용자의 현재 가입 이메일 (답장용)
  store_name = current_user.store_name

  # 같은 사용자의 동시 요청이 건수 확인을 함께 통과하지 않도록 users 행을 잠가 직렬화한다 (commit 때 풀림)
  db.query(User.id).filter(User.id == user_id).with_for_update().first()

  now = datetime.now(timezone.utc)
  recent = (
    db.query(Feedback.id)
    .filter(Feedback.user_id == user_id, Feedback.created_at > now - RATE_LIMIT_WINDOW)
    .count()
  )
  if recent >= RATE_LIMIT_COUNT:
    raise HTTPException(status_code=429, detail=RATE_LIMITED)

  content = body.content
  app_version = body.app_version
  device_model = body.device_model
  try:
    feedback = Feedback(
      user_id=user_id,
      email=user_email,
      content=content,
      app_version=app_version,
      device_model=device_model,
      created_at=now,
    )
    db.add(feedback)
    db.flush()  # id 확보
    feedback_id = feedback.id  # commit 전에 일반 값으로
    db.commit()
  except SQLAlchemyError as exc:
    # DB 오류 문자열에는 SQL 매개변수(이메일·피드백 내용)가 그대로 들어간다.
    # 원래 예외를 밖으로 던지면 서버 예외 로그에 그대로 남으므로, 예외 종류만 로그에 남기고 500으로 바꾼다.
    try:
      db.rollback()
    except SQLAlchemyError:
      pass  # 연결이 끊긴 경우 등. 세션은 get_db가 닫는다
    logger.error("feedback save failed: user_id=%s reason=%s", user_id, type(exc).__name__)
    raise HTTPException(status_code=500, detail=SAVE_FAILED) from None

  # 응답을 늦추지 않게 메일은 응답 뒤에 보낸다. 실패해도 저장은 유지되고 201이다 (로그에만 남김)
  # 일반 값만 넘긴다 → 메일을 보내는 동안 이 요청은 DB 연결을 잡고 있지 않다.
  background_tasks.add_task(
    send_feedback_mail,
    feedback_id,
    store_name,
    user_email,
    content,
    app_version,
    device_model,
    now,
  )
  return FeedbackRead(id=feedback_id, created_at=now)
