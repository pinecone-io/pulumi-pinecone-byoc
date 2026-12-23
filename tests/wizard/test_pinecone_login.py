"""The wizard's sign-in: the Pinecone CLI's browser login for a person, nothing
for a headless run, and no credential on a command line or a page."""

import contextlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import wizard
from wizard import AWSSetupWizard, AzureSetupWizard, GCPSetupWizard

from pulumi_pinecone_byoc.common import pinecone_cli

REPO = Path(__file__).resolve().parents[2]
WIZARDS = [AWSSetupWizard, GCPSetupWizard, AzureSetupWizard]

# short and shapeless on purpose: see "Keep fabricated credentials in tests below full length"
TOKEN = "fake-access"
API_KEY = "fake-key"
STATUS = ["pc", "auth", "status", "--json"]
LOGIN = ["pc", "login"]


def signed_in(organization="Acme Corp"):
    return json.dumps(
        {
            "auth_mode": "user_token",
            "organization_name": organization,
            "token": {"access_token": TOKEN, "refresh_token": "fake-refresh"},
        }
    )


SIGNED_OUT = json.dumps({"auth_mode": "user_token"})


@pytest.fixture
def cli(monkeypatch):
    """A Pinecone CLI that answers `auth status` with the next queued answer."""
    seen = SimpleNamespace(ran=[], statuses=[signed_in()], installed=True, printed=[], opened=[])

    def open_terminal(path, *args, **kwargs):
        if path != "/dev/tty":
            return open(path, *args, **kwargs)
        seen.opened.append(path)
        return contextlib.nullcontext("the terminal")

    monkeypatch.setattr(wizard, "open", open_terminal, raising=False)

    def run(command, **kwargs):
        seen.ran.append((command, kwargs))
        if command == STATUS:
            asked = sum(1 for ran, _ in seen.ran if ran == STATUS)
            return SimpleNamespace(
                stdout=seen.statuses[min(asked, len(seen.statuses)) - 1], stderr="", returncode=0
            )
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(wizard.subprocess, "run", run)
    monkeypatch.setattr(wizard.shutil, "which", lambda name: name if seen.installed else None)
    monkeypatch.setattr(
        wizard.console, "print", lambda *args, **_kwargs: seen.printed.append(str(args))
    )
    return seen


def answering(monkeypatch, wizard_, answer):
    asked = []

    def prompt(message, default=None, **_kwargs):
        asked.append(message)
        return answer

    monkeypatch.setattr(wizard_, "_prompt", prompt)
    return asked


def commands(cli):
    return [command for command, _ in cli.ran]


def test_the_wizard_and_the_package_run_the_same_cli():
    assert wizard.PINECONE_CLI == pinecone_cli.CLI
    assert wizard.PINECONE_CLI_INSTALL == pinecone_cli.INSTALL_COMMAND


def test_bootstrap_installs_the_cli_the_documented_way():
    bootstrap = (REPO / "bootstrap.sh").read_text()

    assert 'PINECONE_CLI_INSTALL_URL="https://pinecone.io/install.sh"' in bootstrap
    assert 'curl -fsSL "$PINECONE_CLI_INSTALL_URL" | sh' in bootstrap
    assert pinecone_cli.INSTALL_COMMAND == "curl -fsSL https://pinecone.io/install.sh | sh"
    assert re.search(r'check_command "pc" "Pinecone CLI" .* \|\| missing=1', bootstrap)
    assert "API_KEY" not in bootstrap


def test_someone_already_signed_in_only_confirms_the_organization(cli, monkeypatch):
    wizard_ = AWSSetupWizard()
    asked = answering(monkeypatch, wizard_, "Y")

    assert wizard_._signed_in_to_pinecone() is True
    assert commands(cli) == [STATUS]
    assert asked == ["Install BYOC for organization Acme Corp? (Y/n)"]


def test_someone_signed_out_is_sent_to_the_browser_login(cli, monkeypatch):
    cli.statuses[:] = [SIGNED_OUT, signed_in()]
    wizard_ = AWSSetupWizard()
    answering(monkeypatch, wizard_, "")

    assert wizard_._signed_in_to_pinecone() is True
    assert commands(cli) == [STATUS, LOGIN, STATUS]
    login_kwargs = cli.ran[1][1]
    assert "capture_output" not in login_kwargs and "stdout" not in login_kwargs, (
        "captured, the CLI takes its two-step flow for scripts and opens no browser"
    )
    assert cli.opened == ["/dev/tty"], "under `curl | bash` our own stdin is a spent pipe"
    assert login_kwargs["stdin"] == "the terminal"


def test_a_machine_without_a_terminal_device_still_logs_in(cli, monkeypatch):
    def no_terminal(path, *args, **kwargs):
        if path != "/dev/tty":
            return open(path, *args, **kwargs)
        raise OSError("no such device")

    monkeypatch.setattr(wizard, "open", no_terminal, raising=False)
    cli.statuses[:] = [SIGNED_OUT, signed_in()]
    wizard_ = AWSSetupWizard()
    answering(monkeypatch, wizard_, "")

    assert wizard_._signed_in_to_pinecone() is True
    assert cli.ran[1][1]["stdin"] is None


def test_a_login_that_did_not_happen_stops_the_wizard(cli, monkeypatch):
    cli.statuses[:] = [SIGNED_OUT]
    wizard_ = AWSSetupWizard()
    asked = answering(monkeypatch, wizard_, "Y")

    assert wizard_._signed_in_to_pinecone() is False
    assert asked == []


def test_the_wrong_organization_stops_the_wizard_and_says_how_to_change_it(cli, monkeypatch):
    wizard_ = AWSSetupWizard()
    answering(monkeypatch, wizard_, "n")

    assert wizard_._signed_in_to_pinecone() is False
    assert "pc target --org" in cli.printed[-1]


def test_a_missing_cli_stops_the_wizard_and_says_how_to_install_it(cli, monkeypatch):
    cli.installed = False
    wizard_ = AWSSetupWizard()
    answering(monkeypatch, wizard_, "Y")

    assert wizard_._signed_in_to_pinecone() is False
    assert cli.ran == []
    assert "https://pinecone.io/install.sh" in "".join(cli.printed)


def test_the_token_the_cli_prints_goes_nowhere(cli, monkeypatch):
    wizard_ = AWSSetupWizard()
    answering(monkeypatch, wizard_, "Y")

    login = wizard_._pinecone_login()
    wizard_._signed_in_to_pinecone()

    assert "token" not in login and TOKEN not in json.dumps(login)
    assert login["signed_in"] is True
    assert TOKEN not in "".join(cli.printed)
    assert all(kwargs.get("capture_output") for command, kwargs in cli.ran if command == STATUS)


@pytest.mark.parametrize("cls", WIZARDS, ids=lambda c: c.__name__)
def test_a_person_is_never_asked_for_an_api_key(cls, cli, monkeypatch, tmp_path):
    monkeypatch.setenv("PINECONE_API_KEY", API_KEY)
    wizard_ = cls()
    asked = answering(monkeypatch, wizard_, "Y")

    assert wizard_._authorized(str(tmp_path)) is True
    assert not [message for message in asked if "key" in message.lower()]
    assert not [command for command in commands(cli) if command[0] == "pulumi"]


@pytest.mark.parametrize("cls", WIZARDS, ids=lambda c: c.__name__)
def test_a_headless_run_asks_nobody_to_sign_in(cls, cli):
    assert cls(non_interactive=True)._authorized(".") is True
    assert cli.ran == []


def test_no_wizard_knows_of_an_api_key():
    source = Path(wizard.__file__).read_text().lower()

    assert not re.search(r"pinecone[-_]api[-_]key", source)
