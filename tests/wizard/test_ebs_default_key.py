import pytest
from wizard import AWSPreflightChecker


class Ec2:
    def __init__(self, key_id):
        self.key_id = key_id

    def get_ebs_default_kms_key_id(self):
        if isinstance(self.key_id, Exception):
            raise self.key_id
        return {"KmsKeyId": self.key_id}


class Kms:
    def __init__(self, manager):
        self.manager = manager

    def describe_key(self, KeyId):
        if isinstance(self.manager, Exception):
            raise self.manager
        return {"KeyMetadata": {"KeyId": KeyId, "KeyManager": self.manager}}


def check(key_id, manager):
    made = object.__new__(AWSPreflightChecker)
    made.results = []
    made.ec2 = Ec2(key_id)
    made.kms = Kms(manager)
    made._check_ebs_default_key()
    return made.results[-1]


def test_the_aws_managed_key_passes_quietly():
    result = check("alias/aws/ebs", "AWS")

    assert result.passed
    assert not result.warning


def test_a_customer_managed_default_warns_and_names_the_key():
    key = "arn:aws:kms:us-east-2:111122223333:key/abcd"

    result = check(key, "CUSTOMER")

    assert result.passed
    assert result.warning
    assert key in result.message
    assert "Pending" in (result.details or "")


@pytest.mark.parametrize(
    ("key_id", "manager"),
    [(RuntimeError("AccessDenied"), "AWS"), ("arn:aws:kms:x", RuntimeError("AccessDenied"))],
    ids=["ec2", "kms"],
)
def test_a_key_it_cannot_read_warns_without_failing(key_id, manager):
    result = check(key_id, manager)

    assert result.passed
    assert result.warning
