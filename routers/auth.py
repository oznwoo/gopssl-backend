from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from models.user import User
from schemas.user import UserCreate
from database.session import get_db
from core.security import verify_and_update_password, create_access_token, hash_password
from core.refresh_tokens import issue_refresh_token, rotate_refresh_token, revoke_refresh_token
from schemas.user import Token, RefreshTokenBody
from dependencies import optional_oauth2_scheme, user_from_access_token
from datetime import datetime, timezone
from typing import Optional

router = APIRouter(prefix="/auth", tags=["auth"])

# Create
@router.post("/signup", response_model=Token)
def create_user(user: UserCreate, db: Session = Depends(get_db)):
  # 이메일 중복 체크
  existing_user = db.query(User).filter(User.email == user.email).first()
  if existing_user:
    raise HTTPException(status_code=400, detail="이미 가입된 이메일입니다.")
  
  # 동의 여부(agree_*)는 스키마에서 모두 true인지 검증됨 → 동의 시각·버전 기록
  new_user = User(
     email=user.email,
     name=user.name,
     password=hash_password(user.password),
     terms_version=user.terms_version,
     privacy_version=user.privacy_version,
     agreed_at=datetime.now(timezone.utc),
  )
  db.add(new_user)
  db.flush()  # new_user.id 확보

  # 회원가입 후 바로 로그인 상태: 액세스 토큰 + 리프레시 토큰 발급
  refresh = issue_refresh_token(db, new_user.id)
  db.commit()

  return _token_response(new_user.id, refresh)

@router.post("/signin", response_model=Token)
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    # users 행을 잠가 비밀번호 확인 → 리프레시 토큰 발급 → commit까지를 비밀번호 변경·전부 폐기와 직렬화한다.
    # (잠그지 않으면 비밀번호 변경과 겹친 로그인이 옛 비밀번호로 토큰을 받아 폐기를 피할 수 있다)
    user = db.query(User).filter(User.email == form_data.username).with_for_update().first()
    if not user:
        raise HTTPException(status_code=401, detail="잘못된 이메일 또는 비밀번호")

    valid, updated_hash = verify_and_update_password(form_data.password, user.password)
    if not valid:
        raise HTTPException(status_code=401, detail="잘못된 이메일 또는 비밀번호")

    # 기존 bcrypt 해시(또는 옛 파라미터의 Argon2 해시)면 로그인 성공 시 Argon2id로 다시 저장
    if updated_hash:
        user.password = updated_hash

    refresh = issue_refresh_token(db, user.id)
    db.commit()
    return _token_response(user.id, refresh)

@router.post("/refresh", response_model=Token)
def refresh_token(
    body: Optional[RefreshTokenBody] = Body(None),
    bearer: Optional[str] = Depends(optional_oauth2_scheme),
    db: Session = Depends(get_db),
):
    """
    토큰 갱신.

    - 새 방식: 바디에 refresh_token → 검증 후 회전, 새 액세스 + 새 리프레시 토큰 반환
    - 구버전 앱 호환: 바디 없이 유효한 Bearer 액세스 토큰 → 새 액세스 토큰만 반환
    """
    if body is not None and body.refresh_token:
        user_id, new_refresh = rotate_refresh_token(db, body.refresh_token)
        db.commit()
        return _token_response(user_id, new_refresh)

    if not bearer:
        raise HTTPException(status_code=401, detail="토큰이 유효하지 않거나 만료되었습니다.")
    current_user = user_from_access_token(bearer, db)
    return _token_response(current_user.id, None)


@router.post("/logout")
def logout(body: Optional[RefreshTokenBody] = Body(None), db: Session = Depends(get_db)):
    """
    로그아웃 - 바디의 리프레시 토큰을 서버에서 폐기한다.
    토큰이 없거나 이미 폐기됐어도 200 (멱등). 액세스 토큰이 만료된 상태에서도 로그아웃할 수 있게 인증을 요구하지 않는다.
    """
    if body is not None and body.refresh_token:
        revoke_refresh_token(db, body.refresh_token)
        db.commit()
    return {"message": "로그아웃되었습니다. 클라이언트에서 토큰을 삭제해주세요."}


def _token_response(user_id: int, refresh: Optional[str]) -> dict:
    # 액세스 토큰 유효시간은 ACCESS_TOKEN_EXPIRE_MINUTES(기본 1440분 = 24시간)를 따른다
    access = create_access_token(data={"sub": str(user_id)})
    return {"access_token": access, "token_type": "bearer", "refresh_token": refresh}
