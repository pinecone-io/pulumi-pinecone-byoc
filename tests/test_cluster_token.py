import json
from types import SimpleNamespace

import pytest
from kubernetes.client.rest import ApiException

from pulumi_pinecone_byoc.common import cluster_token
from pulumi_pinecone_byoc.common.cluster_token import (
    ClusterTokenUnavailable,
    mint_cluster_token,
    with_gcloud_token,
)

# short and shapeless on purpose: see "Keep fabricated credentials in tests below full length"
TOKEN = "fake-cluster-token"
GCLOUD_TOKEN = "fake-gcloud"
EKS_KUBECONFIG = {
    "clusters": [{"name": "c", "cluster": {"server": "https://eks.example.test"}}],
    "users": [{"name": "aws", "user": {"exec": {"command": "aws", "args": ["eks", "get-token"]}}}],
}
GKE_KUBECONFIG = {
    "users": [{"name": "gke", "user": {"exec": {"command": "gke-gcloud-auth-plugin"}}}],
}


@pytest.fixture
def cluster(monkeypatch):
    """A cluster that answers each token request with the next queued answer."""
    seen = SimpleNamespace(kubeconfigs=[], requests=[], answers=[TOKEN], slept=[])

    class CoreV1Api:
        def __init__(self, client):
            self.client = client

        def create_namespaced_service_account_token(self, name, namespace, body):
            seen.requests.append((name, namespace, body))
            answer = seen.answers[min(len(seen.requests), len(seen.answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(status=SimpleNamespace(token=answer))

    def client_from(kubeconfig):
        seen.kubeconfigs.append(kubeconfig)
        return object()

    monkeypatch.setattr(cluster_token.kube_client, "CoreV1Api", CoreV1Api)
    monkeypatch.setattr(cluster_token.kube_config, "new_client_from_config_dict", client_from)
    monkeypatch.setattr(cluster_token.time, "sleep", seen.slept.append)
    return seen


@pytest.mark.parametrize("audience", ["cpgw", "cpgw-issuer-registration"])
def test_the_cluster_signs_a_short_lived_token_for_the_audience_asked_for(cluster, audience):
    assert mint_cluster_token(json.dumps(EKS_KUBECONFIG), audience) == TOKEN

    assert cluster.kubeconfigs == [EKS_KUBECONFIG]
    ((name, namespace, body),) = cluster.requests
    assert (name, namespace) == ("default", "default")
    assert body.spec.audiences == [audience]
    assert body.spec.expiration_seconds == 600


def test_a_yaml_kubeconfig_is_read_like_a_json_one(cluster):
    mint_cluster_token("users: []\nclusters: []\n", "cpgw")

    assert cluster.kubeconfigs == [{"users": [], "clusters": []}]


def test_a_new_clusters_service_account_is_waited_for(cluster):
    cluster.answers[:] = [ApiException(status=404, reason="Not Found"), TOKEN]

    assert mint_cluster_token(json.dumps(EKS_KUBECONFIG), "cpgw") == TOKEN
    assert len(cluster.requests) == 2
    assert cluster.slept == [5]


def test_a_cluster_that_refuses_is_not_asked_again(cluster):
    cluster.answers[:] = [ApiException(status=403, reason="Forbidden")]

    with pytest.raises(ClusterTokenUnavailable, match="403 Forbidden"):
        mint_cluster_token(json.dumps(EKS_KUBECONFIG), "cpgw")

    assert len(cluster.requests) == 1


def test_a_cluster_that_is_gone_says_so_without_its_kubeconfig(cluster, monkeypatch):
    def unreachable(_kubeconfig):
        raise ConnectionError(f"no route with {GCLOUD_TOKEN}")

    monkeypatch.setattr(cluster_token.kube_config, "new_client_from_config_dict", unreachable)

    with pytest.raises(ClusterTokenUnavailable, match="ConnectionError") as raised:
        mint_cluster_token(json.dumps(EKS_KUBECONFIG), "cpgw")

    assert GCLOUD_TOKEN not in str(raised.value)


def test_gke_is_reached_with_the_token_gcloud_holds(monkeypatch):
    monkeypatch.setattr(
        cluster_token.subprocess, "check_output", lambda *_a, **_k: f"{GCLOUD_TOKEN}\n"
    )

    assert with_gcloud_token(GKE_KUBECONFIG)["users"] == [
        {"name": "gke", "user": {"token": GCLOUD_TOKEN}}
    ]


def test_without_gcloud_the_plugin_is_left_to_authenticate(monkeypatch):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError("gcloud")

    monkeypatch.setattr(cluster_token.subprocess, "check_output", missing)

    assert with_gcloud_token(GKE_KUBECONFIG) == GKE_KUBECONFIG


def test_a_kubeconfig_that_is_not_gkes_never_runs_gcloud(monkeypatch):
    monkeypatch.setattr(
        cluster_token.subprocess,
        "check_output",
        lambda *_a, **_k: pytest.fail("gcloud must not run for EKS or AKS"),
    )

    assert with_gcloud_token(EKS_KUBECONFIG) == EKS_KUBECONFIG
