import logging
import os
import re
from typing import List, Optional
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

DATABASE_URL: str = os.getenv("DATABASE_URL", "")
SECRET_KEY: str = os.getenv("SECRET_KEY", "")
ALGORITHM: str = os.getenv("ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "1440"))
# 리프레시 토큰 유효기간(일). 갱신할 때마다 이 기간짜리 새 토큰으로 바뀐다(회전).
REFRESH_TOKEN_EXPIRE_DAYS: int = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "30"))

# 갱신 응답이 유실된 뒤 앱이 옛 리프레시 토큰을 다시 보낼 때 재시도로 받아 주는 유예 시간(초). 0이면 끈다.
# 60초를 넘는 값은 60으로 제한한다 (유예가 길수록 탈취한 토큰을 쓸 수 있는 시간도 길어진다). 음수는 0(끔).
REFRESH_TOKEN_REUSE_GRACE_DEFAULT_SECONDS = 60
REFRESH_TOKEN_REUSE_GRACE_MAX_SECONDS = 60


def parse_reuse_grace_seconds(raw: Optional[str]) -> int:
    if raw is None or not raw.strip():
        return REFRESH_TOKEN_REUSE_GRACE_DEFAULT_SECONDS
    return max(0, min(int(raw), REFRESH_TOKEN_REUSE_GRACE_MAX_SECONDS))


REFRESH_TOKEN_REUSE_GRACE_SECONDS: int = parse_reuse_grace_seconds(os.getenv("REFRESH_TOKEN_REUSE_GRACE_SECONDS"))
KAKAO_REST_API_KEY: str = os.getenv("KAKAO_REST_API_KEY", "")


def parse_bool_env(raw: Optional[str]) -> bool:
    """true/1/yes/on(대소문자·앞뒤 공백 무시)만 참. 비었거나 그 밖의 값은 거짓."""
    return (raw or "").strip().lower() in ("true", "1", "yes", "on")


# 베타 피드백 메일 (이슈 #30). Gmail SMTP 기준: smtp.gmail.com, 587, STARTTLS.
# 받는 주소·호스트·계정·비밀번호 중 하나라도 비어 있으면 메일만 건너뛰고 피드백 저장은 정상 동작한다 (로컬·테스트).
FEEDBACK_MAIL_TO: str = os.getenv("FEEDBACK_MAIL_TO", "")
SMTP_HOST: str = os.getenv("SMTP_HOST", "")
SMTP_PORT: int = int(os.getenv("SMTP_PORT") or "587")
SMTP_USER: str = os.getenv("SMTP_USER", "")
SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "")
# 앱의 피드백 배너 표시 여부 (GET /app-config). 기본 false
FEEDBACK_BANNER_ENABLED: bool = parse_bool_env(os.getenv("FEEDBACK_BANNER_ENABLED"))


def parse_version_env(key: str, raw: Optional[str]) -> Optional[str]:
    """X.Y.Z(숫자만, 앞뒤 공백 무시)면 그 값, 비어 있으면 None. 형식이 틀리면 경고만 남기고 None (서버는 계속 뜬다)."""
    value = (raw or "").strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        logger.warning("%s 값이 X.Y.Z 형식이 아니어서 무시합니다 (앱 업데이트 안내에 쓰지 않음)", key)
        return None
    return value


# 앱 업데이트 안내용 버전 (GET /app-config, 이슈 #33). None이면 앱이 안내를 띄우지 않는다
ANDROID_LATEST_VERSION: Optional[str] = parse_version_env(
    "ANDROID_LATEST_VERSION", os.getenv("ANDROID_LATEST_VERSION")
)
ANDROID_MIN_VERSION: Optional[str] = parse_version_env("ANDROID_MIN_VERSION", os.getenv("ANDROID_MIN_VERSION"))
ANDROID_STORE_URL: str = "https://play.google.com/store/apps/details?id=com.oznwoo.gopssl"
ALLOWED_ORIGINS: List[str] = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",")

_required = {
    "DATABASE_URL": DATABASE_URL,
    "SECRET_KEY": SECRET_KEY,
}
_missing = [k for k, v in _required.items() if not v]
if _missing:
    raise RuntimeError(f"Missing required environment variables: {', '.join(_missing)}")
