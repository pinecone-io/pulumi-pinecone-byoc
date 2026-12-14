import os

import pytest
import yaml
from wizard import AWSSetupWizard

REGION = "us-east-2"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("PINECONE_EBS_ENCRYPTION", raising=False)
    return lambda value: monkeypatch.setenv("PINECONE_EBS_ENCRYPTION", value)


def answer():
    return AWSSetupWizard(non_interactive=True)._get_ebs_encryption()


def test_on_unless_turned_off(env):
    assert answer() is True


def test_off_when_turned_off(env):
    env("n")

    assert answer() is False


def generate(tmp_path, monkeypatch, **kwargs):
    wizard_ = AWSSetupWizard(non_interactive=True, skip_install=True)
    monkeypatch.setattr(wizard_, "_check_pulumi_installed", lambda: True)
    assert wizard_._generate_project(
        str(tmp_path),
        "pinecone-byoc",
        "pcsk_fake",
        REGION,
        [f"{REGION}a", f"{REGION}b"],
        "10.0.0.0/20",
        True,
        True,
        None,
        {},
        **kwargs,
    )
    with open(tmp_path / "Pulumi.prod.yaml") as f:
        return yaml.safe_load(f)["config"]


@pytest.mark.parametrize("on", [False, True])
def test_the_stack_records_the_answer(tmp_path, monkeypatch, on):
    config = generate(tmp_path, monkeypatch, ebs_encryption=on)

    assert config["pinecone-byoc:ebs-encryption"] is on


def test_the_program_passes_it_to_the_cluster(tmp_path, monkeypatch):
    generate(tmp_path, monkeypatch)

    with open(os.path.join(tmp_path, "__main__.py")) as f:
        main_py = f.read()

    assert 'ebs_encryption=config.get_bool("ebs-encryption") or False' in main_py
