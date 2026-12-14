"""EBS volume encryption: the guard on changing it once the cluster has volumes."""

from types import SimpleNamespace

import pulumi
import pytest

from pulumi_pinecone_byoc.aws import ebs_encryption
from pulumi_pinecone_byoc.aws.ebs_encryption import _GuardProvider, ebs_volumes, refusal

OFF = {"ebs_encryption": False}
ON = {"ebs_encryption": True}


def claim(namespace, name, storage_class):
    return SimpleNamespace(
        metadata=SimpleNamespace(namespace=namespace, name=name),
        spec=SimpleNamespace(storage_class_name=storage_class),
    )


def storage_class(name, provisioner):
    return SimpleNamespace(metadata=SimpleNamespace(name=name), provisioner=provisioner)


def volume(name, storage_class, phase="Bound", claim_of=None, driver="ebs.csi.aws.com"):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        spec=SimpleNamespace(
            storage_class_name=storage_class,
            aws_elastic_block_store=None,
            csi=SimpleNamespace(driver=driver) if driver else None,
            claim_ref=SimpleNamespace(namespace=claim_of[0], name=claim_of[1])
            if claim_of
            else None,
        ),
        status=SimpleNamespace(phase=phase),
    )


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

    assert ebs_volumes(CLASSES, claims, []) == [
        "default/scratch (gp2)",
        "foundationdb/fdb-storage-1 (fdb-ssd-retain)",
    ]


def test_a_retained_volume_whose_claim_is_gone_still_counts():
    claims = [claim("foundationdb", "fdb-storage-1", "fdb-ssd-retain")]
    volumes = [
        volume("pvc-held", "fdb-ssd-retain", claim_of=("foundationdb", "fdb-storage-1")),
        volume("pvc-kept", "fdb-ssd-retain", "Released", ("foundationdb", "fdb-storage-2")),
        volume("pvc-local", "nvme-disks", driver=None),
    ]

    assert ebs_volumes(CLASSES, claims, volumes) == [
        "foundationdb/fdb-storage-1 (fdb-ssd-retain)",
        "pvc-kept (Released, fdb-ssd-retain)",
    ]


def test_a_cluster_without_volumes_may_choose_anything():
    assert refusal(False, True, []) is None


def test_an_unchanged_setting_is_never_refused():
    assert refusal(True, True, ["foundationdb/fdb-storage-1 (fdb-ssd-retain)"]) is None


@pytest.mark.parametrize(("old", "new"), [(False, True), (True, False)], ids=["on", "off"])
def test_any_change_on_a_cluster_with_volumes_is_refused_and_says_how_to_go_back(old, new):
    volumes = [f"foundationdb/fdb-storage-{i} (fdb-ssd-retain)" for i in range(7)]

    reason = refusal(old, new, volumes)

    assert reason is not None
    assert "7 EBS volume(s)" in reason
    assert "and 2 more" in reason
    assert f"ebs-encryption: {str(old).lower()}" in reason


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
        _GuardProvider().create({"kubeconfig": "{}", **ON})


def test_the_preview_refuses_turning_it_on_for_an_installed_cell_taking_the_guard(volumes):
    volumes.found.append("foundationdb/fdb-storage-1 (fdb-ssd-retain)")

    with pytest.raises(Exception, match="chosen at install"):
        _GuardProvider().check({}, {"kubeconfig": "{}", **ON})


def test_the_preview_of_a_new_cluster_leaves_the_check_to_the_create(volumes):
    _GuardProvider().check({}, {"kubeconfig": pulumi.runtime.rpc.UNKNOWN, **ON})

    assert volumes.asked == []


def test_a_fresh_cluster_takes_encryption(volumes):
    result = _GuardProvider().create({"kubeconfig": "{}", **ON})

    assert (result.outs or {})["ebs_encryption"] is True


def test_a_change_is_refused_in_the_preview(volumes):
    volumes.found.append("foundationdb/fdb-storage-1 (fdb-ssd-retain)")

    with pytest.raises(Exception, match="chosen at install"):
        _GuardProvider().diff("id", {"kubeconfig": "{}", **ON}, {"kubeconfig": "{}", **OFF})


def test_a_preview_that_cannot_read_the_cluster_leaves_the_check_to_the_update(volumes):
    volumes.found.append("foundationdb/fdb-storage-1 (fdb-ssd-retain)")
    unknown = pulumi.runtime.rpc.UNKNOWN

    diff = _GuardProvider().diff("id", {"kubeconfig": "{}", **ON}, {"kubeconfig": unknown, **OFF})

    assert diff.changes
    assert volumes.asked == []
    with pytest.raises(Exception, match="chosen at install"):
        _GuardProvider().update("id", {"kubeconfig": "{}", **ON}, {"kubeconfig": "{}", **OFF})
