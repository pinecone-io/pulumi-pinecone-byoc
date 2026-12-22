import json
import subprocess
from types import SimpleNamespace

import pytest

from pulumi_pinecone_byoc.common import pinecone_cli
from pulumi_pinecone_byoc.common.pinecone_cli import (
    PineconeLoginRequired,
    access_token,
    signed_in_organization_id,
)

# short and shapeless on purpose: see "Keep fabricated credentials in tests below full length"
TOKEN = "fake-access"
REFRESH = "fake-refresh"


def cli_says(monkeypatch, stdout="", error=None):
    ran = []

    def run(command, **kwargs):
        ran.append((command, kwargs))
        if error is not None:
            raise error
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

    monkeypatch.setattr(pinecone_cli.subprocess, "run", run)
    return ran


def status(**token):
    return json.dumps({"auth_mode": "user_token", "organization_name": "acme", "token": token})


def test_it_returns_only_the_access_token_of_the_clis_login(monkeypatch):
    ran = cli_says(monkeypatch, status(access_token=TOKEN, refresh_token=REFRESH))

    assert access_token() == TOKEN
    ((command, kwargs),) = ran
    assert command == ["pc", "auth", "status", "--json"]
    assert kwargs["capture_output"] is True, "the CLI prints the token: it must not reach a log"


@pytest.mark.parametrize(
    "stdout",
    [status(), json.dumps({"auth_mode": "api_key"}), json.dumps({"token": None}), "", "[]", "no"],
    ids=["empty-token", "no-token", "null-token", "silent", "not-an-object", "not-json"],
)
def test_a_cli_with_no_login_says_to_log_in_again(monkeypatch, stdout):
    cli_says(monkeypatch, stdout)

    with pytest.raises(PineconeLoginRequired, match="Run 'pc login' again"):
        access_token()


def test_a_cli_that_hangs_says_to_log_in_again(monkeypatch):
    cli_says(
        monkeypatch, error=subprocess.TimeoutExpired("pc", 60, output=status(access_token=TOKEN))
    )

    with pytest.raises(PineconeLoginRequired, match="Run 'pc login' again") as raised:
        access_token()

    assert TOKEN not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_a_missing_cli_says_how_to_install_it(monkeypatch):
    cli_says(monkeypatch, error=FileNotFoundError("pc"))

    with pytest.raises(PineconeLoginRequired, match="not installed") as raised:
        access_token()

    assert "https://pinecone.io/install.sh" in str(raised.value)
    assert "pc login" in str(raised.value)


def test_nothing_the_cli_printed_is_logged(monkeypatch, caplog, capsys):
    cli_says(monkeypatch, status(access_token=TOKEN, refresh_token=REFRESH))

    with caplog.at_level("DEBUG"):
        access_token()

    printed = capsys.readouterr()
    for text in (caplog.text, printed.out, printed.err):
        assert TOKEN not in text and REFRESH not in text


def test_the_organization_of_the_login_is_the_one_the_token_acts_for(monkeypatch):
    cli_says(
        monkeypatch,
        json.dumps({"token_organization_id": "org-1", "token": {"access_token": TOKEN}}),
    )

    assert signed_in_organization_id() == "org-1"


@pytest.mark.parametrize(
    "stdout",
    [status(access_token=TOKEN), json.dumps({"token_organization_id": ""}), "", "[]", "no"],
    ids=["not-named", "empty", "silent", "not-an-object", "not-json"],
)
def test_a_cli_that_does_not_name_its_organization_names_none(monkeypatch, stdout):
    cli_says(monkeypatch, stdout)

    assert signed_in_organization_id() is None
