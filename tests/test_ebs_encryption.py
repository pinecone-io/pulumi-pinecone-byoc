"""EBS volume encryption: the key, who may use it, and the guard on changing it."""

import json
from types import SimpleNamespace

import pulumi
import pytest

from config.aws import AWSConfig
from pulumi_pinecone_byoc.aws import ebs_encryption
from pulumi_pinecone_byoc.aws.cluster import PineconeAWSClusterArgs
from pulumi_pinecone_byoc.aws.ebs_encryption import (
    EbsEncryption,
    _GuardProvider,
    csi_role_policy,
    ebs_volumes,
    key_policy,
    refusal,
)

REGION = "us-east-2"
ACCOUNT = "123456789012"
CSI_ROLE = f"arn:aws:iam::{ACCOUNT}:role/pc-ebs-csi-ab12"
THEIR_KEY = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/1234abcd-12ab-34cd-56ef-1234567890ab"
KEY = "aws:kms/key:Key"
ALIAS = "aws:kms/alias:Alias"
ROLE_POLICY = "aws:iam/rolePolicy:RolePolicy"

OFF = {"ebs_encryption": False, "ebs_kms_key_arn": None}
OWN_KEY = {"ebs_encryption": True, "ebs_kms_key_arn": None}
THEIRS = {"ebs_encryption": True, "ebs_kms_key_arn": THEIR_KEY}


def statements_for(policy: str, principal: str) -> list[dict]:
    return [s for s in json.loads(policy)["Statement"] if s.get("Principal") == {"AWS": principal}]


def test_the_driver_may_use_the_key_only_through_ec2():
    for statement in statements_for(key_policy(ACCOUNT, REGION, CSI_ROLE), CSI_ROLE):
        assert statement["Condition"]["StringEquals"] == {
            "kms:ViaService": f"ec2.{REGION}.amazonaws.com"
        }


def test_the_driver_may_grant_only_to_an_aws_resource():
    (grant,) = [
        s
        for s in statements_for(key_policy(ACCOUNT, REGION, CSI_ROLE), CSI_ROLE)
        if s["Action"] == "kms:CreateGrant"
    ]

    assert grant["Condition"]["Bool"] == {"kms:GrantIsForAWSResource": "true"}


def test_the_key_names_no_principal_but_the_account_and_the_driver():
    principals = {
        json.dumps(s["Principal"])
        for s in json.loads(key_policy(ACCOUNT, REGION, CSI_ROLE))["Statement"]
    }

    assert principals == {
        json.dumps({"AWS": f"arn:aws:iam::{ACCOUNT}:root"}),
        json.dumps({"AWS": CSI_ROLE}),
    }


def test_the_driver_role_policy_for_their_key_is_scoped_to_it():
    statements = json.loads(csi_role_policy(REGION, THEIR_KEY))["Statement"]

    assert {s["Resource"] for s in statements} == {THEIR_KEY}
    assert all("kms:ViaService" in s["Condition"]["StringEquals"] for s in statements)
    actions = [
        a
        for s in statements
        for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    ]
    assert "kms:*" not in actions


@pytest.mark.parametrize(
    ("arn", "fine"),
    [
        (THEIR_KEY, True),
        (f"arn:aws:kms:{REGION}:{ACCOUNT}:key/mrk-1234abcd12ab34cd56ef1234567890ab", True),
        (f"arn:aws:kms:{REGION}:{ACCOUNT}:alias/pc-ebs", False),
        (f"arn:aws:kms:us-west-2:{ACCOUNT}:key/1234abcd-12ab-34cd-56ef-1234567890ab", False),
        ("1234abcd-12ab-34cd-56ef-1234567890ab", False),
    ],
)
def test_args_take_only_a_key_arn_in_the_cluster_region(arn, fine):
    def build():
        return PineconeAWSClusterArgs(
            pinecone_api_key="x",
            pinecone_version="main-0000000",
            region=REGION,
            ebs_encryption=True,
            ebs_kms_key_arn=arn,
        )

    if fine:
        assert build().ebs_kms_key_arn == arn
    else:
        with pytest.raises(ValueError):
            build()


def test_args_refuse_a_key_without_encryption():
    with pytest.raises(ValueError, match="ebs_encryption"):
        PineconeAWSClusterArgs(
            pinecone_api_key="x",
            pinecone_version="main-0000000",
            region=REGION,
            ebs_kms_key_arn=THEIR_KEY,
        )


def claim(namespace, name, storage_class):
    return SimpleNamespace(
        metadata=SimpleNamespace(namespace=namespace, name=name),
        spec=SimpleNamespace(storage_class_name=storage_class),
    )


def storage_class(name, provisioner):
    return SimpleNamespace(metadata=SimpleNamespace(name=name), provisioner=provisioner)


CLASSES = [
    storage_class("fdb-ssd-retain", "ebs.csi.aws.com"),
    storage_class("gp2", "kubernetes.io/aws-ebs"),
    storage_class("nvme-disks", "kubernetes.io/no-provisioner"),
]


def test_only_claims_on_ebs_classes_are_volumes_the_setting_concerns():
    claims = [
        claim("foundationdb", "fdb-storage-1", "fdb-ssd-retain"),
        claim("default", "scratch", "gp2"),
        claim("pc-executors", "local", "nvme-disks"),
    ]

    assert ebs_volumes(CLASSES, claims) == [
        "default/scratch (gp2)",
        "foundationdb/fdb-storage-1 (fdb-ssd-retain)",
    ]


def test_a_cluster_without_volumes_may_choose_anything():
    assert refusal(OFF, OWN_KEY, []) is None


def test_an_unchanged_setting_is_never_refused():
    assert refusal(THEIRS, dict(THEIRS), ["foundationdb/fdb-storage-1 (fdb-ssd-retain)"]) is None


@pytest.mark.parametrize(
    ("old", "new"),
    [(OFF, OWN_KEY), (OWN_KEY, OFF), (OWN_KEY, THEIRS), (THEIRS, OFF)],
    ids=["turn-on", "turn-off", "move-key", "drop-their-key"],
)
def test_any_change_on_a_cluster_with_volumes_is_refused_and_says_how_to_go_back(old, new):
    volumes = [f"foundationdb/fdb-storage-{i} (fdb-ssd-retain)" for i in range(7)]

    reason = refusal(old, new, volumes)

    assert reason is not None
    assert "7 EBS volume(s)" in reason
    assert "and 2 more" in reason
    assert (
        "ebs-encryption: false" if not old["ebs_encryption"] else "ebs-encryption: true"
    ) in reason


@pytest.fixture
def volumes(monkeypatch):
    found: list[str] = []
    asked: list[str] = []

    def listing(kubeconfig):
        asked.append(kubeconfig)
        return found

    monkeypatch.setattr(ebs_encryption, "_list_ebs_volumes", listing)
    return SimpleNamespace(found=found, asked=asked)


def test_an_installed_cell_taking_the_guard_with_encryption_off_reads_nothing(volumes):
    _GuardProvider().create({"kubeconfig": "{}", **OFF})

    assert volumes.asked == []


def test_turning_it_on_where_volumes_exist_fails_the_up(volumes):
    volumes.found.append("prometheus/prometheus-server (gp2-csi-tagged)")

    with pytest.raises(Exception, match="chosen at install"):
        _GuardProvider().create({"kubeconfig": "{}", **OWN_KEY})


def test_a_fresh_cluster_takes_encryption(volumes):
    result = _GuardProvider().create({"kubeconfig": "{}", **OWN_KEY})

    assert (result.outs or {})["ebs_encryption"] is True


def test_a_change_is_refused_in_the_preview(volumes):
    volumes.found.append("foundationdb/fdb-storage-1 (fdb-ssd-retain-encrypted)")

    with pytest.raises(Exception, match="chosen at install"):
        _GuardProvider().diff("id", {"kubeconfig": "{}", **OWN_KEY}, {"kubeconfig": "{}", **OFF})


def test_a_preview_that_cannot_read_the_cluster_leaves_the_check_to_the_update(volumes):
    volumes.found.append("foundationdb/fdb-storage-1 (fdb-ssd-retain-encrypted)")
    unknown = pulumi.runtime.rpc.UNKNOWN

    diff = _GuardProvider().diff(
        "id", {"kubeconfig": "{}", **OWN_KEY}, {"kubeconfig": unknown, **OFF}
    )

    assert diff.changes
    assert volumes.asked == []
    with pytest.raises(Exception, match="chosen at install"):
        _GuardProvider().update("id", {"kubeconfig": "{}", **OWN_KEY}, {"kubeconfig": "{}", **OFF})


class Engine(pulumi.runtime.Mocks):
    def __init__(self):
        self.resources: list[tuple[str, str, dict]] = []

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append((args.typ, args.name, args.inputs))
        outputs = dict(args.inputs)
        if args.typ == KEY:
            outputs["arn"] = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/created"
        if args.typ == "aws:iam/role:Role":
            outputs["arn"] = CSI_ROLE
        return f"{args.name}-id", outputs

    def call(self, args: pulumi.runtime.MockCallArgs):
        return {}

    def of(self, kind):
        return [inputs for typ, _, inputs in self.resources if typ == kind]


@pytest.fixture
def engine():
    mocks = Engine()
    pulumi.runtime.set_mocks(mocks, preview=False)
    return mocks


def encryption(key_arn=None):
    import pulumi_aws as aws

    config = AWSConfig(region=REGION, availability_zones=[f"{REGION}a", f"{REGION}b"])
    role = aws.iam.Role("pc-ebs-csi-role", assume_role_policy="{}")
    return EbsEncryption(
        "pc-ebs-encryption",
        config,
        account_id=ACCOUNT,
        csi_role=role,
        resource_suffix="ab12",
        key_arn=key_arn,
    )


def test_without_a_key_a_dedicated_rotating_key_is_made(engine):
    @pulumi.runtime.test
    def run():
        return encryption().key_arn

    run()

    (key,) = engine.of(KEY)
    assert key["enableKeyRotation"] is True
    assert statements_for(key["policy"], CSI_ROLE), "the key must let the driver's role use it"
    assert [a["name"] for a in engine.of(ALIAS)] == ["alias/pc-ebs-ab12"]
    assert engine.of(ROLE_POLICY) == [], "the key policy is enough for a key of our own"


def test_their_key_is_used_through_the_driver_role_and_left_alone(engine):
    @pulumi.runtime.test
    def run():
        return encryption(THEIR_KEY).key_arn.apply(lambda arn: assert_is(arn, THEIR_KEY))

    run()

    assert engine.of(KEY) == []
    (policy,) = engine.of(ROLE_POLICY)
    assert {s["Resource"] for s in json.loads(policy["policy"])["Statement"]} == {THEIR_KEY}


def assert_is(actual, expected):
    assert actual == expected
