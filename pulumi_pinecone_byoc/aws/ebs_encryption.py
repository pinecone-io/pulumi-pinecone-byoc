import json
from typing import Any

import pulumi
from kubernetes import client as kube_client
from kubernetes import config as kube_config
from pulumi.dynamic import (
    CheckResult,
    CreateResult,
    DiffResult,
    Resource,
    ResourceProvider,
    UpdateResult,
)
from pulumi.runtime.rpc import UNKNOWN

EBS_PROVISIONERS = ("ebs.csi.aws.com", "kubernetes.io/aws-ebs")

VOLUMES_NAMED_IN_A_REFUSAL = 5


def _is_ebs(volume: Any) -> bool:
    spec = volume.spec
    return bool(spec.aws_elastic_block_store) or (
        spec.csi is not None and spec.csi.driver in EBS_PROVISIONERS
    )


def ebs_volumes(storage_classes: list[Any], claims: list[Any], volumes: list[Any]) -> list[str]:
    """Claims as `namespace/name (class)`; EBS volumes no claim holds, such as ones a retain
    class kept, as `name (phase, class)`."""
    ebs_classes = {sc.metadata.name for sc in storage_classes if sc.provisioner in EBS_PROVISIONERS}
    ebs_claims = {
        (c.metadata.namespace, c.metadata.name): c.spec.storage_class_name
        for c in claims
        if c.spec.storage_class_name in ebs_classes
    }
    unclaimed = [
        f"{v.metadata.name} ({v.status.phase}, {v.spec.storage_class_name})"
        for v in volumes
        if _is_ebs(v)
        and not (
            v.spec.claim_ref is not None
            and (v.spec.claim_ref.namespace, v.spec.claim_ref.name) in ebs_claims
        )
    ]
    return sorted([f"{ns}/{name} ({sc})" for (ns, name), sc in ebs_claims.items()] + unclaimed)


def refusal(old: bool, new: bool, volumes: list[str]) -> str | None:
    """Why the setting may not move from `old` to `new` on a cluster holding `volumes`."""
    if not volumes or old == new:
        return None
    named = ", ".join(volumes[:VOLUMES_NAMED_IN_A_REFUSAL])
    more = len(volumes) - VOLUMES_NAMED_IN_A_REFUSAL
    if more > 0:
        named += f" and {more} more"
    return (
        f"EBS volume encryption is chosen at install, and this cluster already has "
        f"{len(volumes)} EBS volume(s): {named}. A StorageClass's parameters and a bound "
        "volume's StorageClass cannot change, so changing it now would leave these volumes "
        "as they are and make the next Pinecone upgrade try to move them onto new ones. "
        f"Set ebs-encryption: {str(old).lower()} again to continue. To change the encryption of an installed "
        "cluster's volumes, contact Pinecone support."
    )


def _list_ebs_volumes(kubeconfig: str) -> list[str]:
    kube_config.load_kube_config_from_dict(json.loads(kubeconfig))
    storage_classes = kube_client.StorageV1Api().list_storage_class().items
    core = kube_client.CoreV1Api()
    claims = core.list_persistent_volume_claim_for_all_namespaces().items
    return ebs_volumes(storage_classes, claims, core.list_persistent_volume().items)


def _setting(props: dict[str, Any]) -> bool:
    return bool(props.get("ebs_encryption"))


class _GuardProvider(ResourceProvider):
    def _refuse_a_move(self, olds: dict[str, Any], news: dict[str, Any]) -> None:
        if _setting(olds) == _setting(news):
            return
        reason = refusal(_setting(olds), _setting(news), _list_ebs_volumes(news["kubeconfig"]))
        if reason:
            raise Exception(reason)

    def check(self, _olds: dict[str, Any], news: dict[str, Any]) -> CheckResult:
        # a create has no diff, so this is the preview's only chance to refuse it
        if not _olds and news.get("kubeconfig") != UNKNOWN:
            self._refuse_a_move({}, news)
        return CheckResult(news, [])

    def create(self, props: dict[str, Any]) -> CreateResult:
        # an installed cell taking this resource for the first time starts from off
        self._refuse_a_move({}, props)
        return CreateResult(id_="ebs-encryption-guard", outs=props)

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # refused in the preview where the cluster can be read; update checks again
        if _news.get("kubeconfig") != UNKNOWN:
            self._refuse_a_move(_olds, _news)
        changed = any(_olds.get(k) != _news.get(k) for k in ("ebs_encryption", "kubeconfig"))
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
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            _GuardProvider(),
            name,
            {
                "kubeconfig": kubeconfig,
                "ebs_encryption": ebs_encryption,
            },
            opts,
        )
