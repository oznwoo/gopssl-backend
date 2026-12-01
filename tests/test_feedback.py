"""
베타 피드백 수집 API + 메일 알림 (이슈 #30, 24a).

- POST /feedback: 로그인 필요, 201. content 앞뒤 공백 제거 후 1~2000자, 아니면 422
- 저장하는 email은 요청 값이 아니라 토큰 사용자의 가입 이메일
- 같은 사용자 1분에 3건 넘으면 429
- 저장 후 BackgroundTasks로 메일 발송 (Gmail SMTP: 587 + STARTTLS). 실패하거나 설정이 비어도 201
- 로그에는 feedback id와 실패 사유만 (내용·이메일 금지)
- 탈퇴하면 feedback도 같이 삭제
- GET /app-config: 로그인 필요, FEEDBACK_BANNER_ENABLED (기본 false)

실제 메일은 보내지 않는다: smtplib.SMTP를 가짜로 바꾼다.
"""
import logging
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Dict, List

import pytest

from models.feedback import Feedback
from models.user import User
from tests.conftest import signup_body

EMAIL = "feedback-owner@example.com"
OTHER_EMAIL = "feedback-other@example.com"
PASSWORD = "goodpass123"
STORE = "곱슬 미용실"
MAIL_TO = "dev-inbox@example.com"
SECRET_CONTENT = "손님 홍길동 010-0000-0000 펌 문의가 많아요"


# ---------------- 가짜 SMTP ----------------

class FakeSMTP:
    """smtplib.SMTP 대신 쓰는 가짜. 호출 순서와 보낸 메시지를 기록한다."""

    instances = []  # type: List["FakeSMTP"]
    fail_on = None  # 이 단계에서 예외를 던진다 ("connect", "starttls", "login", "send")

    def __init__(self, host, port, timeout=None):
        if FakeSMTP.fail_on == "connect":
            raise OSError("connection refused")
        self.host = host
        self.port = port
        self.timeout = timeout
        self.calls = []  # type: List[str]
        self.sent = []  # type: List[EmailMessage]
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")
        return False

    def ehlo(self, *args, **kwargs):
        self.calls.append("ehlo")

    def starttls(self, *args, **kwargs):
        if FakeSMTP.fail_on == "starttls":
            raise smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")
        self.calls.append("starttls")

    def login(self, user, password):
        if FakeSMTP.fail_on == "login":
            # 실제 Gmail 오류처럼 응답 문구에 주소가 섞일 수 있다 → 로그에 그대로 남기면 안 된다
            raise smtplib.SMTPAuthenticationError(535, "bad credentials for {}".format(EMAIL).encode())
        self.calls.append("login")

    def send_message(self, msg):
        if FakeSMTP.fail_on == "send":
            raise smtplib.SMTPRecipientsRefused({MAIL_TO: (550, b"no such user")})
        self.calls.append("send")
        self.sent.append(msg)


class ForbiddenSMTPSSL:
    def __init__(self, *args, **kwargs):
        raise AssertionError("465(SMTP_SSL)이 아니라 587 + STARTTLS(smtplib.SMTP)를 써야 한다")


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.fail_on = None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", ForbiddenSMTPSSL)
    # 기본은 SMTP 미설정 (로컬·테스트 환경). 메일 테스트에서만 smtp_configured로 채운다
    for key in ("FEEDBACK_MAIL_TO", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"):
        monkeypatch.setattr("core.config." + key, "")
    monkeypatch.setattr("core.config.SMTP_PORT", 587)
    return FakeSMTP


@pytest.fixture
def smtp_configured(monkeypatch):
    monkeypatch.setattr("core.config.FEEDBACK_MAIL_TO", MAIL_TO)
    monkeypatch.setattr("core.config.SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setattr("core.config.SMTP_PORT", 587)
    monkeypatch.setattr("core.config.SMTP_USER", "sender@example.com")
    monkeypatch.setattr("core.config.SMTP_PASSWORD", "app-password-for-test")


# ---------------- 헬퍼 ----------------

def signup(client, email: str = EMAIL, store_name: str = STORE) -> Dict[str, str]:
    body = signup_body("원장", email, PASSWORD)
    r = client.post("/auth/signup", json=body)
    assert r.status_code == 200, r.text
    headers = {"Authorization": "Bearer {}".format(r.json()["access_token"])}
    if store_name is not None:
        r = client.put("/users/me", json={"store_name": store_name}, headers=headers)
        assert r.status_code == 200, r.text
    return headers


def send(client, headers, content: str = "예약 화면이 편해요", **extra):
    body = {"content": content, "app_version": "1.1.0", "device_model": "iPhone 15"}
    body.update(extra)
    return client.post("/feedback", json=body, headers=headers)


def stored_feedback(db_session) -> List[Feedback]:
    db_session.expire_all()
    return db_session.query(Feedback).order_by(Feedback.id).all()


def sent_messages() -> List[EmailMessage]:
    return [msg for smtp in FakeSMTP.instances for msg in smtp.sent]


# ---------------- 저장 ----------------

def test_feedback_is_saved_and_returns_201(client, db_session):
    headers = signup(client)

    r = send(client, headers, content="  예약 화면이 편해요  \n")

    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body.keys()) == {"id", "created_at"}
    rows = stored_feedback(db_session)
    assert len(rows) == 1
    row = rows[0]
    assert row.id == body["id"]
    assert row.content == "예약 화면이 편해요"  # 앞뒤 공백 제거
    assert row.email == EMAIL
    assert row.app_version == "1.1.0"
    assert row.device_model == "iPhone 15"
    assert row.user_id == db_session.query(User.id).filter(User.email == EMAIL).scalar()
    assert row.created_at is not None


def test_app_version_and_device_model_are_optional(client, db_session):
    headers = signup(client)

    r = client.post("/feedback", json={"content": "버전 없이 보냄"}, headers=headers)

    assert r.status_code == 201, r.text
    row = stored_feedback(db_session)[0]
    assert row.app_version is None
    assert row.device_model is None


@pytest.mark.parametrize("content", ["", "   ", "\n\t  \n"])
def test_empty_content_is_422(client, db_session, content):
    headers = signup(client)

    r = send(client, headers, content=content)

    assert r.status_code == 422, r.text
    assert stored_feedback(db_session) == []


def test_content_over_2000_chars_is_422(client, db_session):
    headers = signup(client)

    r = send(client, headers, content="가" * 2001)

    assert r.status_code == 422, r.text
    assert stored_feedback(db_session) == []


def test_content_of_exactly_2000_chars_after_trim_is_accepted(client, db_session):
    headers = signup(client)

    r = send(client, headers, content="  " + "가" * 2000 + "  ")

    assert r.status_code == 201, r.text
    assert len(stored_feedback(db_session)[0].content) == 2000


@pytest.mark.parametrize("field, length", [("app_version", 51), ("device_model", 101)])
def test_too_long_meta_fields_are_422(client, db_session, field, length):
    headers = signup(client)

    r = send(client, headers, **{field: "x" * length})

    assert r.status_code == 422, r.text
    assert stored_feedback(db_session) == []


def test_email_in_body_is_ignored_and_token_user_email_is_saved(client, db_session, smtp_configured):
    headers = signup(client)

    r = send(client, headers, email="attacker@example.com", user_id=999)

    assert r.status_code == 201, r.text
    row = stored_feedback(db_session)[0]
    assert row.email == EMAIL
    assert sent_messages()[0]["Reply-To"] == EMAIL


def test_feedback_requires_login(client, db_session):
    r = client.post("/feedback", json={"content": "로그인 없이"})

    assert r.status_code == 401
    assert stored_feedback(db_session) == []


@pytest.mark.parametrize("field", ["content", "app_version", "device_model"])
def test_nul_character_is_422_not_500(client, db_session, field):
    # Postgres는 문자열의 NUL(\x00)을 저장할 수 없다 → 저장 단계 500이 아니라 검증 단계 422
    headers = signup(client)
    body = {"content": "의견", "app_version": "1.1.0", "device_model": "iPhone 15"}
    body[field] = body[field] + "\x00"

    r = client.post("/feedback", json=body, headers=headers)

    assert r.status_code == 422, r.text
    assert stored_feedback(db_session) == []


def test_db_error_on_save_returns_500_without_leaking_content_to_logs(client, db_session, monkeypatch, caplog):
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    headers = signup(client)

    def failing_commit(self):
        # SQLAlchemy DB 오류 문자열에는 SQL 매개변수(이메일·내용)가 그대로 들어간다
        raise OperationalError(
            "INSERT INTO feedback ...", {"email": EMAIL, "content": SECRET_CONTENT}, Exception("server closed")
        )

    monkeypatch.setattr(Session, "commit", failing_commit)
    with caplog.at_level(logging.INFO):
        r = send(client, headers, content=SECRET_CONTENT)
    monkeypatch.undo()

    assert r.status_code == 500
    assert SECRET_CONTENT not in r.text and EMAIL not in r.text
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "feedback save failed" in logged
    assert "OperationalError" in logged
    assert SECRET_CONTENT not in logged
    assert EMAIL not in logged
    assert FakeSMTP.instances == []  # 저장 실패면 메일도 보내지 않는다


def test_db_error_then_failing_requery_still_returns_safe_500(client, db_session, monkeypatch, caplog):
    """
    commit 실패 → rollback(ORM 객체 만료) → 그 뒤 재조회도 실패하는 경우 (DB 장애가 계속될 때).
    오류 처리에서 ORM 속성(current_user.id 등)에 접근하면 재조회 예외가 나고, 원래 INSERT 예외
    (이메일·내용 포함)가 예외 체인에 실려 서버 로그로 나간다 → 오류 처리는 일반 값만 써야 한다.
    """
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    from routers.feedback import SAVE_FAILED

    headers = signup(client)
    real_rollback = Session.rollback
    real_execute = Session.execute
    state = {"db_down": False}

    def failing_commit(self):
        raise OperationalError(
            "INSERT INTO feedback ...", {"email": EMAIL, "content": SECRET_CONTENT}, Exception("server closed")
        )

    def rollback_then_db_down(self):
        real_rollback(self)
        state["db_down"] = True

    def execute_unless_db_down(self, *args, **kwargs):
        if state["db_down"]:
            raise OperationalError("SELECT users ...", {"id": 1}, Exception("server closed"))
        return real_execute(self, *args, **kwargs)

    monkeypatch.setattr(Session, "commit", failing_commit)
    monkeypatch.setattr(Session, "rollback", rollback_then_db_down)
    monkeypatch.setattr(Session, "execute", execute_unless_db_down)
    with caplog.at_level(logging.INFO):
        # 기본 TestClient는 처리되지 않은 서버 예외를 다시 던진다 → 안전한 500 응답까지 가야 통과
        r = send(client, headers, content=SECRET_CONTENT)
    monkeypatch.undo()

    assert r.status_code == 500
    assert r.json() == {"detail": SAVE_FAILED}
    assert SECRET_CONTENT not in r.text and EMAIL not in r.text
    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "feedback save failed" in logged
    assert SECRET_CONTENT not in logged
    assert EMAIL not in logged
    assert FakeSMTP.instances == []


def test_db_connection_is_returned_before_mail_is_sent(client, db_session, smtp_configured):
    """
    메일(BackgroundTask)은 응답 뒤에 돌지만 get_db 세션은 그 뒤에 닫힌다.
    commit 뒤 ORM 접근이 있으면 새 트랜잭션이 열려 SMTP가 끝날 때까지 DB 연결을 잡고 있게 된다.
    → 메일을 보내는 시점에 이 요청이 잡은 연결이 없어야 한다 (풀의 checkedout 수가 요청 전과 같아야 함).
    """
    import time

    from database.session import engine

    headers = signup(client)
    db_session.close()  # 테스트 세션이 잡은 연결도 돌려 놓는다
    seen = {}

    class SlowSMTP(FakeSMTP):
        def send_message(self, msg):
            seen["checked_out"] = engine.pool.checkedout()
            time.sleep(0.2)  # 느린 SMTP 흉내
            super().send_message(msg)

    smtplib.SMTP = SlowSMTP  # autouse fixture의 monkeypatch가 테스트 뒤 원래대로 되돌린다
    baseline = engine.pool.checkedout()

    r = send(client, headers, content="연결 반환 확인")

    assert r.status_code == 201, r.text
    assert "checked_out" in seen, "메일이 보내지지 않았다"
    assert seen["checked_out"] == baseline, "메일을 보내는 동안 이 요청의 DB 연결이 반환되지 않았다"


# ---------------- 도배 방지 ----------------

def test_fourth_feedback_within_a_minute_is_429(client, db_session):
    headers = signup(client)
    for i in range(3):
        assert send(client, headers, content="의견 {}".format(i)).status_code == 201

    r = send(client, headers, content="네 번째")

    assert r.status_code == 429, r.text
    assert len(stored_feedback(db_session)) == 3


def test_rate_limit_is_per_user(client, db_session):
    headers = signup(client)
    other = signup(client, email=OTHER_EMAIL, store_name="다른 가게")
    for i in range(3):
        assert send(client, headers, content="의견 {}".format(i)).status_code == 201

    assert send(client, other, content="다른 가게 의견").status_code == 201


def test_rate_limit_resets_after_a_minute(client, db_session):
    headers = signup(client)
    for i in range(3):
        assert send(client, headers, content="의견 {}".format(i)).status_code == 201

    # 앞선 3건을 1분 넘게 전으로 옮긴다
    for row in stored_feedback(db_session):
        row.created_at = datetime.now(timezone.utc) - timedelta(seconds=61)
    db_session.commit()

    assert send(client, headers, content="1분 뒤").status_code == 201


# ---------------- 메일 ----------------

def test_mail_is_sent_with_starttls_on_587(client, db_session, smtp_configured):
    headers = signup(client)

    r = send(client, headers, content=SECRET_CONTENT)

    assert r.status_code == 201, r.text
    assert len(FakeSMTP.instances) == 1
    smtp = FakeSMTP.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.gmail.com", 587)
    assert smtp.timeout is not None
    assert smtp.calls.index("starttls") < smtp.calls.index("login") < smtp.calls.index("send")


def test_mail_headers_and_body(client, db_session, smtp_configured):
    headers = signup(client)

    r = send(client, headers, content=SECRET_CONTENT)

    assert r.status_code == 201, r.text
    msgs = sent_messages()
    assert len(msgs) == 1
    msg = msgs[0]
    assert msg["Subject"] == "[피드백] {} ({})".format(STORE, EMAIL)
    assert msg["Reply-To"] == EMAIL
    assert msg["To"] == MAIL_TO
    assert msg["From"] == "sender@example.com"

    text = msg.get_content()
    assert SECRET_CONTENT in text
    assert "1.1.0" in text
    assert "iPhone 15" in text
    assert "KST" in text

    # 시각은 KST로 (저장된 created_at을 +9시간으로 바꾼 값)
    created = stored_feedback(db_session)[0].created_at
    kst = created.astimezone(timezone(timedelta(hours=9)))
    assert kst.strftime("%Y-%m-%d %H:%M") in text


def test_subject_without_store_name(client, db_session, smtp_configured):
    headers = signup(client, store_name=None)

    assert send(client, headers).status_code == 201

    assert sent_messages()[0]["Subject"] == "[피드백] (가게 이름 없음) ({})".format(EMAIL)


def test_newline_in_store_name_does_not_break_mail_headers(client, db_session, smtp_configured):
    headers = signup(client, store_name="가게\r\nBcc: someone@example.com")

    assert send(client, headers).status_code == 201

    msg = sent_messages()[0]
    assert "\n" not in msg["Subject"] and "\r" not in msg["Subject"]
    assert msg["Bcc"] is None


def test_mail_skipped_when_smtp_not_configured(client, db_session):
    headers = signup(client)

    r = send(client, headers)

    assert r.status_code == 201, r.text
    assert len(stored_feedback(db_session)) == 1
    assert FakeSMTP.instances == []


@pytest.mark.parametrize("stage", ["connect", "starttls", "login", "send"])
def test_mail_failure_still_returns_201_and_logs_only_id_and_reason(client, db_session, smtp_configured, caplog, stage):
    FakeSMTP.fail_on = stage
    headers = signup(client)

    with caplog.at_level(logging.INFO):
        r = send(client, headers, content=SECRET_CONTENT)

    assert r.status_code == 201, r.text
    rows = stored_feedback(db_session)
    assert len(rows) == 1  # 메일이 실패해도 저장은 유지

    logged = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "feedback_id={}".format(rows[0].id) in logged
    assert SECRET_CONTENT not in logged
    assert EMAIL not in logged
    assert MAIL_TO not in logged
    assert "app-password-for-test" not in logged


# ---------------- 탈퇴 ----------------

def test_account_delete_removes_feedback(client, db_session):
    headers = signup(client)
    other = signup(client, email=OTHER_EMAIL, store_name="다른 가게")
    assert send(client, headers).status_code == 201
    assert send(client, other).status_code == 201

    r = client.delete("/users/me", headers=headers)

    assert r.status_code == 200, r.text
    rows = stored_feedback(db_session)
    assert [row.email for row in rows] == [OTHER_EMAIL]  # 다른 사용자의 피드백은 그대로


# ---------------- /app-config ----------------

def test_app_config_banner_disabled_by_default(client, monkeypatch):
    monkeypatch.setattr("core.config.FEEDBACK_BANNER_ENABLED", False)
    headers = signup(client)

    r = client.get("/app-config", headers=headers)

    assert r.status_code == 200, r.text
    assert r.json() == {"feedback_banner_enabled": False}


def test_app_config_banner_enabled(client, monkeypatch):
    monkeypatch.setattr("core.config.FEEDBACK_BANNER_ENABLED", True)
    headers = signup(client)

    r = client.get("/app-config", headers=headers)

    assert r.status_code == 200, r.text
    assert r.json() == {"feedback_banner_enabled": True}


def test_app_config_requires_login(client):
    assert client.get("/app-config").status_code == 401


@pytest.mark.parametrize(
    "raw, expected",
    [(None, False), ("", False), ("false", False), ("0", False), ("no", False),
     ("true", True), ("TRUE", True), ("1", True), ("yes", True), (" on ", True)],
)
def test_parse_bool_env(raw, expected):
    from core.config import parse_bool_env

    assert parse_bool_env(raw) is expected
