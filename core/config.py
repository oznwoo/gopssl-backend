import os
from typing import List, Optional
from dotenv import load_dotenv

load_dotenv()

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
ALLOWED_ORIGINS: List[str] = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000").split(",")

_required = {
    "DATABASE_URL": DATABASE_URL,
    "SECRET_KEY": SECRET_KEY,
}
_missing = [k for k, v in _required.items() if not v]
if _missing:
    raise RuntimeError(f"Missing required environment variables: {', '.join(_missing)}")
