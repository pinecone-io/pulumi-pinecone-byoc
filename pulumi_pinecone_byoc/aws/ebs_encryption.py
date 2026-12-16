import json
from typing import Any

import pulumi
from kubernetes import client as kube_client
from kubernetes import config as kube_config
from pulumi.dynamic import CreateResult, DiffResult, Resource, ResourceProvider

EBS_PROVISIONERS = ("ebs.csi.aws.com", "kubernetes.io/aws-ebs")


def _is_ebs_volume(volume: Any) -> bool:
    spec = volume.spec
    return bool(spec.aws_elastic_block_store) or (
        spec.csi is not None and spec.csi.driver in EBS_PROVISIONERS
    )


def has_ebs_volumes(storage_classes: list[Any], claims: list[Any], volumes: list[Any]) -> bool:
    ebs_classes = {sc.metadata.name for sc in storage_classes if sc.provisioner in EBS_PROVISIONERS}
    return any(c.spec.storage_class_name in ebs_classes for c in claims) or any(
        _is_ebs_volume(v) for v in volumes
    )


def _cluster_has_ebs_volumes(kubeconfig: str) -> bool:
    kube_config.load_kube_config_from_dict(json.loads(kubeconfig))
    core = kube_client.CoreV1Api()
    return has_ebs_volumes(
        kube_client.StorageV1Api().list_storage_class().items,
        core.list_persistent_volume_claim_for_all_namespaces().items,
        core.list_persistent_volume().items,
    )


class _EbsEncryptionProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        enabled = not _cluster_has_ebs_volumes(props["kubeconfig"])
        return CreateResult(id_="ebs-encryption", outs={**props, "enabled": enabled})

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        return DiffResult(changes=False)


class EbsEncryption(Resource):
    enabled: pulumi.Output[bool]

    def __init__(
        self,
        name: str,
        kubeconfig: pulumi.Input[str],
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            _EbsEncryptionProvider(),
            name,
            {"kubeconfig": kubeconfig, "enabled": None},
            opts,
        )
