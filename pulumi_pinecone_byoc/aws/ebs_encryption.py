import json
import re
from typing import Any

import pulumi
import pulumi_aws as aws
from kubernetes import client as kube_client
from kubernetes import config as kube_config
from pulumi.dynamic import CreateResult, DiffResult, Resource, ResourceProvider, UpdateResult
from pulumi.runtime.rpc import UNKNOWN

from config.aws import AWSConfig

# mirrored in setup/wizard.py, which cannot import this package; tests hold them equal
KMS_KEY_ARN = re.compile(r"^arn:aws[a-z-]*:kms:(?P<region>[a-z0-9-]+):\d{12}:key/[A-Za-z0-9-]+$")

EBS_PROVISIONERS = ("ebs.csi.aws.com", "kubernetes.io/aws-ebs")

SETTING = ("ebs_encryption", "ebs_kms_key_arn")

VOLUMES_NAMED_IN_A_REFUSAL = 5


def ebs_kms_key_arn_problem(arn: str, region: str) -> str | None:
    match = KMS_KEY_ARN.match(arn)
    if match is None:
        return (
            f"{arn} is not a KMS key ARN: give the key's own ARN, "
            "arn:aws:kms:<region>:<account>:key/<key id>, not an alias"
        )
    if match["region"] != region:
        return f"{arn} is in {match['region']}; EBS volumes in {region} need a key in {region}"
    return None


def _ebs_statements(region: str, resource: str, principal: dict | None = None) -> list[dict]:
    """What EC2 needs to encrypt a volume for the caller: the grant it keeps on the
    key for the volume's lifetime, and the data key operations, both only through EC2."""
    through_ec2 = {"kms:ViaService": f"ec2.{region}.amazonaws.com"}
    statements: list[dict[str, Any]] = [
        {
            "Sid": "GrantForEbsVolumes",
            "Effect": "Allow",
            "Action": "kms:CreateGrant",
            "Resource": resource,
            "Condition": {
                "StringEquals": through_ec2,
                "Bool": {"kms:GrantIsForAWSResource": "true"},
            },
        },
        {
            "Sid": "EncryptEbsVolumes",
            "Effect": "Allow",
            "Action": [
                "kms:Encrypt",
                "kms:Decrypt",
                "kms:ReEncrypt*",
                "kms:GenerateDataKey*",
                "kms:DescribeKey",
            ],
            "Resource": resource,
            "Condition": {"StringEquals": through_ec2},
        },
    ]
    if principal is not None:
        for statement in statements:
            statement["Principal"] = principal
    return statements


def key_policy(account_id: str, region: str, csi_role_arn: str) -> str:
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    # the AWS default: without it nobody, Pulumi included, can manage
                    # the key; it grants nothing on its own, it lets IAM decide
                    "Sid": "AccountAdministersKey",
                    "Effect": "Allow",
                    "Principal": {"AWS": f"arn:aws:iam::{account_id}:root"},
                    "Action": "kms:*",
                    "Resource": "*",
                },
                *_ebs_statements(region, "*", {"AWS": csi_role_arn}),
            ],
        }
    )


def csi_role_policy(region: str, key_arn: str) -> str:
    return json.dumps({"Version": "2012-10-17", "Statement": _ebs_statements(region, key_arn)})


class EbsEncryption(pulumi.ComponentResource):
    """A customer's key policy is theirs to keep, so their key is granted on the driver's
    role instead. The node role gets nothing: the driver creates and attaches volumes."""

    def __init__(
        self,
        name: str,
        config: AWSConfig,
        account_id: pulumi.Input[str],
        csi_role: aws.iam.Role,
        resource_suffix: pulumi.Input[str],
        key_arn: str | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__("pinecone:byoc:EbsEncryption", name, None, opts)
        child_opts = pulumi.ResourceOptions(parent=self)
        region = config.region

        if key_arn:
            aws.iam.RolePolicy(
                f"{name}-csi-customer-key",
                role=csi_role.id,
                policy=csi_role_policy(region, key_arn),
                opts=child_opts,
            )
            self.key_arn: pulumi.Output[str] = pulumi.Output.from_input(key_arn)
        else:
            key = aws.kms.Key(
                f"{name}-key",
                description=pulumi.Output.from_input(resource_suffix).apply(
                    lambda s: f"EBS persistent volume encryption - {s}"
                ),
                enable_key_rotation=True,
                deletion_window_in_days=30,
                policy=pulumi.Output.all(account_id, csi_role.arn).apply(
                    lambda args: key_policy(args[0], region, args[1])
                ),
                tags=config.tags(Name=f"{config.resource_prefix}-ebs"),
                opts=child_opts,
            )
            aws.kms.Alias(
                f"{name}-key-alias",
                name=pulumi.Output.from_input(resource_suffix).apply(
                    lambda s: f"alias/{config.resource_prefix}-ebs-{s}"
                ),
                target_key_id=key.id,
                opts=child_opts,
            )
            self.key_arn = key.arn

        self.register_outputs({"key_arn": self.key_arn})


def ebs_volumes(storage_classes: list[Any], claims: list[Any]) -> list[str]:
    """`namespace/name (class)` of every claim an EBS StorageClass provisions."""
    ebs_classes = {sc.metadata.name for sc in storage_classes if sc.provisioner in EBS_PROVISIONERS}
    return sorted(
        f"{c.metadata.namespace}/{c.metadata.name} ({c.spec.storage_class_name})"
        for c in claims
        if c.spec.storage_class_name in ebs_classes
    )


def _describe(setting: dict[str, Any]) -> str:
    if not setting.get("ebs_encryption"):
        return "ebs-encryption: false"
    arn = setting.get("ebs_kms_key_arn")
    return f"ebs-encryption: true, ebs-kms-key-arn: {arn or '(unset, a key of its own)'}"


def refusal(old: dict[str, Any], new: dict[str, Any], volumes: list[str]) -> str | None:
    """Why the setting may not move from `old` to `new` on a cluster holding `volumes`."""
    if not volumes or all(old.get(k) == new.get(k) for k in SETTING):
        return None
    named = ", ".join(volumes[:VOLUMES_NAMED_IN_A_REFUSAL])
    more = len(volumes) - VOLUMES_NAMED_IN_A_REFUSAL
    if more > 0:
        named += f" and {more} more"
    return (
        f"EBS volume encryption is chosen at install, and this cluster already has "
        f"{len(volumes)} EBS volume(s): {named}. A StorageClass's parameters and a bound "
        "volume's StorageClass cannot change, so changing it now would leave these volumes "
        "as they are and make the next Pinecone upgrade try to move them onto new ones, "
        "and a dedicated key that is dropped would take the volumes encrypted with it. "
        f"Set {_describe(old)} again to continue. To change the encryption of an installed "
        "cluster's volumes, contact Pinecone support."
    )


def _list_ebs_volumes(kubeconfig: str) -> list[str]:
    kube_config.load_kube_config_from_dict(json.loads(kubeconfig))
    storage_classes = kube_client.StorageV1Api().list_storage_class().items
    claims = kube_client.CoreV1Api().list_persistent_volume_claim_for_all_namespaces().items
    return ebs_volumes(storage_classes, claims)


def _setting(props: dict[str, Any]) -> dict[str, Any]:
    return {k: props.get(k) for k in SETTING}


class _GuardProvider(ResourceProvider):
    def _refuse_a_move(self, olds: dict[str, Any], news: dict[str, Any]) -> None:
        if _setting(olds) == _setting(news):
            return
        reason = refusal(_setting(olds), _setting(news), _list_ebs_volumes(news["kubeconfig"]))
        if reason:
            raise Exception(reason)

    def create(self, props: dict[str, Any]) -> CreateResult:
        # an installed cell taking this resource for the first time starts from off
        self._refuse_a_move({"ebs_encryption": False}, props)
        return CreateResult(id_="ebs-encryption-guard", outs=props)

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # refused in the preview where the cluster can be read; update checks again
        if _news.get("kubeconfig") != UNKNOWN:
            self._refuse_a_move(_olds, _news)
        changed = any(_olds.get(k) != _news.get(k) for k in (*SETTING, "kubeconfig"))
        return DiffResult(changes=changed)

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        self._refuse_a_move(_olds, _news)
        return UpdateResult(outs=_news)


class EbsEncryptionGuard(Resource):
    """Fails `pulumi preview` and `up` when the volume encryption setting changes on a
    cluster that already has EBS volumes."""

    def __init__(
        self,
        name: str,
        kubeconfig: pulumi.Input[str],
        ebs_encryption: bool,
        ebs_kms_key_arn: str | None,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            _GuardProvider(),
            name,
            {
                "kubeconfig": kubeconfig,
                "ebs_encryption": ebs_encryption,
                "ebs_kms_key_arn": ebs_kms_key_arn,
            },
            opts,
        )
