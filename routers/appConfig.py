from fastapi import APIRouter, Depends

from core import config
from dependencies import get_current_user
from models.user import User
from schemas.feedback import AppConfig

router = APIRouter(tags=["app-config"])


@router.get("/app-config", response_model=AppConfig)
def get_app_config(current_user: User = Depends(get_current_user)):
  # 앱 업데이트 없이 서버 설정(FEEDBACK_BANNER_ENABLED, 기본 false)으로 피드백 배너를 켜고 끈다
  # 업데이트 안내용 버전도 서버 설정(ANDROID_LATEST_VERSION, ANDROID_MIN_VERSION)으로 바꾼다. 없으면 null
  return AppConfig(
    feedback_banner_enabled=config.FEEDBACK_BANNER_ENABLED,
    android_latest_version=config.ANDROID_LATEST_VERSION,
    android_min_version=config.ANDROID_MIN_VERSION,
    android_store_url=config.ANDROID_STORE_URL,
  )
