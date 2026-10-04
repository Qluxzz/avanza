"""
Tests for the stored session file: no network, no credentials.

The constructor's login hook is replaced so that it never talks to Avanza.
"""

import pickle
import time
from pathlib import Path

import pytest
import requests

import avanza.avanza as avanza_module
from avanza import Avanza

CREDENTIALS = {"username": "user", "password": "pass", "totpSecret": "JBSWY3DPEHPK3PXP"}
LOGIN_RESPONSE = {
    "authenticationSession": "auth-session",
    "pushSubscriptionId": "push-id",
    "customerId": "customer-id",
}


class LoginAborted(Exception):
    """Raised by a fake login that must not complete, so the session file stays absent."""


@pytest.fixture
def session_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(avanza_module, "gettempdir", lambda: str(tmp_path))
    return tmp_path


@pytest.fixture
def login_calls(monkeypatch) -> list:
    calls = []

    def fake_authenticate(self, credentials):
        calls.append(credentials.username)
        self._security_token = f"token-{len(calls)}"
        return LOGIN_RESPONSE

    monkeypatch.setattr(Avanza, "_Avanza__authenticate", fake_authenticate)
    return calls


def session_file(session_dir: Path) -> Path:
    return session_dir / f"{CREDENTIALS['username']}.session.pkl"


def write_session_file(session_dir: Path, **extra) -> None:
    data = {"session": requests.Session(), "security_token": "stored-token", **extra}
    with open(session_file(session_dir), "wb") as file:
        pickle.dump(data, file)


def test_fresh_session_is_reused_without_login(session_dir, login_calls):
    Avanza(CREDENTIALS)
    assert login_calls == ["user"]
    assert session_file(session_dir).exists()

    second = Avanza(CREDENTIALS)
    assert login_calls == ["user"]
    assert second._security_token == "token-1"
    assert isinstance(second._session, requests.Session)


def test_stored_session_carries_creation_time(session_dir, login_calls):
    before = time.time()
    Avanza(CREDENTIALS)
    with open(session_file(session_dir), "rb") as file:
        data = pickle.load(file)
    assert before <= data["created_at"] <= time.time()


def test_old_session_is_discarded_and_login_performed(session_dir, monkeypatch, capsys):
    calls = []

    def abort_login(self, credentials):
        calls.append(credentials.username)
        raise LoginAborted()

    monkeypatch.setattr(Avanza, "_Avanza__authenticate", abort_login)
    write_session_file(session_dir, created_at=time.time() - 9 * 3600)

    with pytest.raises(LoginAborted):
        Avanza(CREDENTIALS)

    assert calls == ["user"]
    assert not session_file(session_dir).exists()
    assert "9.0 h old" in capsys.readouterr().out


def test_legacy_file_without_creation_time_is_expired(session_dir, login_calls):
    write_session_file(session_dir)

    instance = Avanza(CREDENTIALS)

    assert login_calls == ["user"]
    assert instance._security_token == "token-1"
    with open(session_file(session_dir), "rb") as file:
        assert "created_at" in pickle.load(file)


def test_session_max_age_sec_overrides_default(session_dir, login_calls):
    write_session_file(session_dir, created_at=time.time() - 3600)

    kept = Avanza(CREDENTIALS)
    assert login_calls == []
    assert kept._security_token == "stored-token"

    Avanza(CREDENTIALS, session_max_age_sec=1800)
    assert login_calls == ["user"]
