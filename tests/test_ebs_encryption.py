from types import SimpleNamespace

import pytest

from pulumi_pinecone_byoc.aws import ebs_encryption
from pulumi_pinecone_byoc.aws.ebs_encryption import (
    _EbsEncryptionProvider,
    encryption_for,
    has_ebs_volumes,
)


def claim(storage_class):
    return SimpleNamespace(spec=SimpleNamespace(storage_class_name=storage_class))


def storage_class(name, provisioner="ebs.csi.aws.com", parameters=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name), provisioner=provisioner, parameters=parameters
    )


def volume(driver="ebs.csi.aws.com", in_tree=None):
    return SimpleNamespace(
        spec=SimpleNamespace(
            aws_elastic_block_store=in_tree,
            csi=SimpleNamespace(driver=driver) if driver else None,
        )
    )


CLASSES = [
    storage_class("fdb-ssd-retain", "ebs.csi.aws.com"),
    storage_class("gp2", "kubernetes.io/aws-ebs"),
    storage_class("nvme-disks", "kubernetes.io/no-provisioner"),
]


def test_a_cluster_with_nothing_on_ebs_has_no_ebs_volumes():
    assert not has_ebs_volumes(CLASSES, [claim("nvme-disks")], [volume(driver=None)])


@pytest.mark.parametrize("name", ["fdb-ssd-retain", "gp2"])
def test_a_claim_on_an_ebs_class_counts(name):
    assert has_ebs_volumes(CLASSES, [claim(name)], [])


def test_a_retained_csi_volume_whose_claim_is_gone_counts():
    assert has_ebs_volumes(CLASSES, [], [volume()])


def test_an_in_tree_ebs_volume_counts():
    assert has_ebs_volumes(CLASSES, [], [volume(driver=None, in_tree=SimpleNamespace())])


@pytest.mark.parametrize(
    ("classes", "enabled"),
    [
        ([storage_class("fdb-ssd-retain", parameters={"encrypted": "true"})], True),
        ([storage_class("fdb-ssd-retain", parameters={"type": "gp3"})], False),
        ([storage_class("gp2-csi-tagged")], False),
        (
            [
                storage_class("fdb-ssd-retain", parameters={"encrypted": "true"}),
                storage_class("gp2-csi-tagged", parameters={"encrypted": "true"}),
            ],
            True,
        ),
    ],
    ids=["encrypted", "plain", "no-parameters", "both-encrypted"],
)
def test_an_existing_class_decides_regardless_of_volumes(classes, enabled):
    assert encryption_for(classes, [], []) is enabled
    assert encryption_for(classes, [], [volume()]) is enabled


def test_an_interrupted_install_with_plain_classes_and_no_volumes_stays_off():
    assert encryption_for([storage_class("fdb-ssd-retain")], [], []) is False


@pytest.mark.parametrize(("volumes", "enabled"), [([], True), ([volume()], False)])
def test_without_our_classes_the_volumes_decide(volumes, enabled):
    assert encryption_for(CLASSES[1:], [], volumes) is enabled


@pytest.mark.parametrize("enabled", [True, False])
def test_create_records_what_the_cluster_reads(monkeypatch, enabled):
    monkeypatch.setattr(ebs_encryption, "_read_encryption", lambda _kubeconfig: enabled)

    result = _EbsEncryptionProvider().create({"kubeconfig": "{}", "enabled": None})

    assert (result.outs or {})["enabled"] is enabled


def test_the_choice_never_changes_after_create(monkeypatch):
    monkeypatch.setattr(ebs_encryption, "_read_encryption", pytest.fail)

    diff = _EbsEncryptionProvider().diff(
        "ebs-encryption",
        {"kubeconfig": "{}", "enabled": True},
        {"kubeconfig": '{"rotated": true}', "enabled": None},
    )

    assert not diff.changes
