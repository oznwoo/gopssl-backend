"""
앱 업데이트 안내용 버전 정보 (이슈 #33, 25a).

- GET /app-config 에 android_latest_version, android_min_version, android_store_url 추가
- .env 의 ANDROID_LATEST_VERSION, ANDROID_MIN_VERSION 을 서버 시작 시 읽는다
- 값이 없으면 null (경고 없음), X.Y.Z 형식이 아니면 경고 로그 + null (서버는 정상 기동)
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional

import pytest

from tests.conftest import signup_body

REPO_ROOT = Path(__file__).resolve().parent.parent
STORE_URL = "https://play.google.com/store/apps/details?id=com.oznwoo.gopssl"


def signup(client) -> Dict[str, str]:
    r = client.post("/auth/signup", json=signup_body("원장", "app-config@example.com", "goodpass123"))
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer {}".format(r.json()["access_token"])}


def load_config(latest: str, minimum: str) -> "subprocess.CompletedProcess":
    """서버 시작처럼 새 프로세스에서 core.config 를 읽는다. 빈 문자열도 환경변수로 있으므로 로컬 .env 가 끼어들지 않는다."""
    env = dict(os.environ, ANDROID_LATEST_VERSION=latest, ANDROID_MIN_VERSION=minimum, PYTHONIOENCODING="utf-8")
    code = (
        "import json; from core import config; "
        "print(json.dumps([config.ANDROID_LATEST_VERSION, config.ANDROID_MIN_VERSION]))"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=30,
    )


# ---------------- 응답 ----------------

@pytest.mark.parametrize(
    "latest, minimum",
    [("1.3.0", "1.0.0"), (None, None), ("1.3.0", None), (None, "1.0.0")],
)
def test_app_config_returns_versions(client, monkeypatch, latest: Optional[str], minimum: Optional[str]):
    monkeypatch.setattr("core.config.FEEDBACK_BANNER_ENABLED", True)
    monkeypatch.setattr("core.config.ANDROID_LATEST_VERSION", latest)
    monkeypatch.setattr("core.config.ANDROID_MIN_VERSION", minimum)

    r = client.get("/app-config", headers=signup(client))

    assert r.status_code == 200, r.text
    # 값이 없어도 키는 빠지지 않고 null 로 내려간다
    assert r.json() == {
        "feedback_banner_enabled": True,
        "android_latest_version": latest,
        "android_min_version": minimum,
        "android_store_url": STORE_URL,
    }


def test_invalid_env_value_becomes_null_in_response(client, monkeypatch):
    from core import config

    monkeypatch.setattr(
        "core.config.ANDROID_LATEST_VERSION", config.parse_version_env("ANDROID_LATEST_VERSION", "v1.3")
    )
    monkeypatch.setattr("core.config.ANDROID_MIN_VERSION", config.parse_version_env("ANDROID_MIN_VERSION", "1.0.0"))

    r = client.get("/app-config", headers=signup(client))

    assert r.status_code == 200, r.text
    assert r.json()["android_latest_version"] is None
    assert r.json()["android_min_version"] == "1.0.0"


# ---------------- 서버 시작 시 .env 읽기 ----------------

def test_config_reads_versions_from_env():
    p = load_config("1.3.0", "1.0.0")

    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == ["1.3.0", "1.0.0"]
    assert "ANDROID_" not in p.stderr


def test_config_empty_versions_are_none_without_warning():
    p = load_config("", "")

    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == [None, None]
    assert "ANDROID_" not in p.stderr


def test_config_invalid_version_warns_and_does_not_crash():
    p = load_config("1.3", "1.0.0")

    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == [None, "1.0.0"]
    assert "ANDROID_LATEST_VERSION" in p.stderr
    assert "ANDROID_MIN_VERSION" not in p.stderr


# ---------------- 형식 ----------------

@pytest.mark.parametrize(
    "raw, expected, warns",
    [
        (None, None, False),
        ("", None, False),
        ("   ", None, False),
        ("1.3.0", "1.3.0", False),
        (" 10.20.30 ", "10.20.30", False),
        ("1.3", None, True),
        ("1.3.0.1", None, True),
        ("v1.3.0", None, True),
        ("1.3.0-beta", None, True),
        ("1..0", None, True),
        ("latest", None, True),
        ("1.3.0\n1", None, True),
        ("１.３.０", None, True),  # 전각 숫자
    ],
)
def test_parse_version_env(caplog, raw, expected, warns):
    from core.config import parse_version_env

    with caplog.at_level("WARNING"):
        assert parse_version_env("ANDROID_LATEST_VERSION", raw) == expected

    assert ("ANDROID_LATEST_VERSION" in caplog.text) is warns
