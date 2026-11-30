"""
가입 동의 문서 버전을 서버가 정해서 저장 (이슈 #21, 21b).

- 저장되는 terms_version·privacy_version은 앱이 보낸 값이 아니라 core/legal.py의 현재 버전이다.
- 요청의 버전 필드는 선택(optional): 배포된 v3 앱이 보내도, 앞으로 앱에서 빼도 가입이 된다.
- 동의 여부(agree_*) 검사는 그대로다.
"""
import pytest

from core.legal import PRIVACY_VERSION, TERMS_VERSION
from models.user import User
from tests.conftest import signup_body

EMAIL = "legal@example.com"
PASSWORD = "goodpass123"


def stored_user(db_session) -> User:
    db_session.expire_all()
    return db_session.query(User).filter(User.email == EMAIL).first()


def test_server_versions_are_current_public_documents():
    # 이슈 #21 기준 공개 문서 버전. 문서를 고치면 이 테스트와 core/legal.py를 같이 바꾼다.
    assert TERMS_VERSION == "2026-11-24"
    assert PRIVACY_VERSION == "2026-11-28"


def test_v3_app_request_stores_server_versions_not_sent_ones(client, db_session):
    # 배포된 v3 앱이 보내는 요청 모양 그대로 (프론트 actions/authActions.js signUp, v3 빌드는 둘 다 11-24)
    body = {
        "name": "원장",
        "email": EMAIL,
        "password": PASSWORD,
        "terms_version": "2026-11-24",
        "privacy_version": "2026-11-24",
        "agree_terms": True,
        "agree_privacy": True,
        "agree_over_14": True,
    }

    r = client.post("/auth/signup", json=body)

    assert r.status_code == 200, r.text
    assert set(r.json().keys()) == {"access_token", "token_type", "refresh_token"}  # 23a 응답 유지
    user = stored_user(db_session)
    assert user.terms_version == "2026-11-24"
    assert user.privacy_version == "2026-11-28"
    assert user.agreed_at is not None


@pytest.mark.parametrize("missing", [("terms_version",), ("privacy_version",), ("terms_version", "privacy_version")])
def test_signup_without_version_fields_succeeds_with_server_versions(client, db_session, missing):
    body = signup_body("원장", EMAIL, PASSWORD)
    for field in missing:
        del body[field]

    r = client.post("/auth/signup", json=body)

    assert r.status_code == 200, r.text
    assert r.json()["refresh_token"]
    user = stored_user(db_session)
    assert user.terms_version == TERMS_VERSION
    assert user.privacy_version == PRIVACY_VERSION


@pytest.mark.parametrize("value", ["", None, "x" * 200, "1999-01-01"])
def test_sent_version_value_is_ignored(client, db_session, value):
    # 받은 값은 저장에 쓰지 않으므로, 비었거나 길거나 엉뚱해도 가입은 되고 서버 값이 저장된다
    r = client.post(
        "/auth/signup",
        json=signup_body("원장", EMAIL, PASSWORD, terms_version=value, privacy_version=value),
    )

    assert r.status_code == 200, r.text
    user = stored_user(db_session)
    assert user.terms_version == TERMS_VERSION
    assert user.privacy_version == PRIVACY_VERSION


@pytest.mark.parametrize("field", ["agree_terms", "agree_privacy", "agree_over_14"])
def test_consent_false_is_still_rejected_even_without_versions(client, db_session, field):
    body = signup_body("원장", EMAIL, PASSWORD, **{field: False})
    del body["terms_version"]
    del body["privacy_version"]

    r = client.post("/auth/signup", json=body)

    assert r.status_code == 422, r.text
    assert stored_user(db_session) is None
