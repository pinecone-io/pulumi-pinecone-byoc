import os

import pytest
from e2e.aws import cluster_from_outputs, unencrypted_volumes
from e2e.commands import pulumi_json
from e2e.deploy import deployed_project
from e2e.kube import ebs_volume_ids, storage_class_parameters, write_kubeconfig
from e2e.reachability import assert_answers, cell_fqdn, data_plane_host

from pulumi_pinecone_byoc.aws.ebs_encryption import ENCRYPTED_CLASSES

pytestmark = pytest.mark.e2e


@pytest.fixture
def vanilla_project(request):
    yield from deployed_project(request, "vanilla")


def assert_volumes_encrypted(project_dir, region):
    cluster = cluster_from_outputs(pulumi_json("stack", "output", "--json", cwd=project_dir))
    assert cluster, "the deploy exported no cluster to reach it through"
    kubeconfig = write_kubeconfig(cluster, region)

    for name in ENCRYPTED_CLASSES:
        parameters = storage_class_parameters(kubeconfig, name)
        assert parameters.get("encrypted") == "true", (
            f"StorageClass {name} on a new cluster is not encrypted: {parameters}"
        )

    volumes = ebs_volume_ids(kubeconfig)
    assert volumes, "a new cluster has no EBS volumes, so nothing checked their encryption"
    plain = unencrypted_volumes(volumes.values(), region)
    assert not plain, f"unencrypted EBS volumes on a new cluster: {plain}"


def test_e2e_vanilla(vanilla_project):
    assert_answers(data_plane_host(cell_fqdn(vanilla_project)))
    assert_volumes_encrypted(vanilla_project, os.environ["AWS_REGION"])
