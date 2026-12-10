import os

import pytest
import wizard
import yaml
from wizard import AWSSetupWizard, NonInteractiveInputRequired

from pulumi_pinecone_byoc.aws import ebs_encryption

REGION = "us-east-2"
THEIR_KEY = f"arn:aws:kms:{REGION}:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"

ARNS = [
    THEIR_KEY,
    f"arn:aws-us-gov:kms:{REGION}:123456789012:key/mrk-1234abcd12ab34cd56ef1234567890ab",
    f"arn:aws:kms:{REGION}:123456789012:alias/pc-ebs",
    "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
    "1234abcd-12ab-34cd-56ef-1234567890ab",
    "",
]


@pytest.mark.parametrize("arn", ARNS)
def test_the_wizard_and_the_module_agree_on_a_key_arn(arn):
    assert wizard.ebs_kms_key_arn_problem(arn, REGION) == ebs_encryption.ebs_kms_key_arn_problem(
        arn, REGION
    )


@pytest.fixture
def env(monkeypatch):
    for key in ("PINECONE_EBS_ENCRYPTION", "PINECONE_EBS_KMS_KEY_ARN"):
        monkeypatch.delenv(key, raising=False)
    return lambda **values: [monkeypatch.setenv(k, v) for k, v in values.items()]


def answer():
    return AWSSetupWizard(non_interactive=True)._get_ebs_encryption(REGION)


def test_on_unless_turned_off(env):
    assert answer() == (True, None)


def test_off_when_turned_off(env):
    env(PINECONE_EBS_ENCRYPTION="n")

    assert answer() == (False, None)


def test_on_without_a_key_creates_one(env):
    env(PINECONE_EBS_ENCRYPTION="y")

    assert answer() == (True, None)


def test_on_with_their_key(env):
    env(PINECONE_EBS_ENCRYPTION="yes", PINECONE_EBS_KMS_KEY_ARN=THEIR_KEY)

    assert answer() == (True, THEIR_KEY)


@pytest.mark.parametrize("arn", ARNS[2:5])
def test_a_key_that_cannot_encrypt_the_volumes_is_refused(env, arn):
    env(PINECONE_EBS_ENCRYPTION="y", PINECONE_EBS_KMS_KEY_ARN=arn)

    with pytest.raises(NonInteractiveInputRequired) as excinfo:
        answer()

    assert excinfo.value.env_var == "PINECONE_EBS_KMS_KEY_ARN"


def test_a_key_without_encryption_is_a_mistake_not_ignored(env):
    env(PINECONE_EBS_ENCRYPTION="n", PINECONE_EBS_KMS_KEY_ARN=THEIR_KEY)

    with pytest.raises(ValueError, match="PINECONE_EBS_ENCRYPTION"):
        answer()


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


def test_the_stack_records_encryption_off(tmp_path, monkeypatch):
    config = generate(tmp_path, monkeypatch)

    assert config["pinecone-byoc:ebs-encryption"] is False
    assert "pinecone-byoc:ebs-kms-key-arn" not in config


def test_the_stack_records_encryption_and_their_key(tmp_path, monkeypatch):
    config = generate(tmp_path, monkeypatch, ebs_encryption=True, ebs_kms_key_arn=THEIR_KEY)

    assert config["pinecone-byoc:ebs-encryption"] is True
    assert config["pinecone-byoc:ebs-kms-key-arn"] == THEIR_KEY


def test_the_program_passes_both_to_the_cluster(tmp_path, monkeypatch):
    generate(tmp_path, monkeypatch)

    with open(os.path.join(tmp_path, "__main__.py")) as f:
        main_py = f.read()

    assert 'ebs_encryption=config.get_bool("ebs-encryption") or False' in main_py
    assert 'ebs_kms_key_arn=config.get("ebs-kms-key-arn")' in main_py
