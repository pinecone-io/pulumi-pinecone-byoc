"""The GCP cell built against pulumi's mock engine: what is created, from what, and what
waits for what, decided without deploying one."""

import json
import socket
from types import SimpleNamespace
from typing import cast

import pulumi
import pulumi_gcp as gcp
import pytest
import yaml

from config.gcp import GCPConfig
from pulumi_pinecone_byoc.common import cluster_token
from pulumi_pinecone_byoc.common.cluster_token import GKE_AUTH_PLUGIN, with_gcloud_token
from pulumi_pinecone_byoc.gcp import PineconeGCPCluster, PineconeGCPClusterArgs
from pulumi_pinecone_byoc.gcp import cluster as gcp_cluster
from pulumi_pinecone_byoc.gcp.gcs import GCSBuckets
from pulumi_pinecone_byoc.gcp.gke import issuer_url

DYNAMIC = "pulumi-python:dynamic:Resource"
CLUSTER_TYPE = "gcp:container/cluster:Cluster"
CLUSTER = "pc-gke-cluster"
BUCKET = "gcp:storage/bucket:Bucket"
SECRET_SIG = pulumi.runtime.rpc._special_sig_key

NAME = "gcp-us-east4-ab12.byoc"
CELL = "acmecorp-byoc-ab12"
PROJECT = "acme-project"
ISSUER = (
    f"https://container.googleapis.com/v1/projects/{PROJECT}"
    f"/locations/us-east4/clusters/cluster-{CELL}"
)


def plain(value):
    return value["value"] if isinstance(value, dict) and SECRET_SIG in value else value


RECORDED_ISSUER = issuer_url(PROJECT, "us-east4", "cluster-another")


class Engine(pulumi.runtime.Mocks):
    def __init__(self):
        self.resources = []
        # what the control plane and the state hold for the environment, where a test
        # needs it to differ from what went in
        self.environment = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append((args.typ, args.name, dict(args.inputs)))
        outputs = dict(args.inputs)
        if args.typ == CLUSTER_TYPE:
            # GKE answers with these and with no issuer
            outputs["endpoint"] = "203.0.113.7"
            outputs["masterAuth"] = {"clusterCaCertificate": "ZmFrZS1jYQ=="}
        if args.typ == "gcp:dns/managedZone:ManagedZone":
            outputs["nameServers"] = ["ns-1.googledomains.test.", "ns-2.googledomains.test."]
        if args.typ == DYNAMIC:
            # what the control plane would answer
            outputs.update(env_name=NAME, org_id="org-1", org_name="Acme Corp")
            outputs.update(
                api_key="fake-dd", key_id="k-1", pinecone_role_arn="arn:aws:iam::2:role/p"
            )
            outputs.update(amp_remote_write_endpoint="https://amp", amp_region="us-east-1")
        if args.name == "pc-environment":
            outputs.update(self.environment)
        return f"{args.name}-id", outputs

    def call(self, args: pulumi.runtime.MockCallArgs):
        return {}

    def named(self, name):
        (inputs,) = [i for _typ, n, i in self.resources if n == name]
        return {prop: value for prop, value in inputs.items() if prop != "__provider"}

    def names(self):
        return [name for _typ, name, _inputs in self.resources]

    def position(self, name):
        return self.names().index(name)


class LoadBalancers(pulumi.ComponentResource):
    """Stands in for InternalLoadBalancer, which polls GCP for the forwarding rule a
    controller creates."""

    def __init__(self, name, *_args, opts=None, **_kwargs):
        super().__init__("pinecone:byoc:InternalLoadBalancer", name, None, opts)
        self.service_attachment = SimpleNamespace(self_link=pulumi.Output.from_input("psc"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a unit test must not reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def engine(monkeypatch):
    mocks = Engine()
    pulumi.runtime.set_mocks(mocks, preview=False)
    monkeypatch.setattr(gcp_cluster, "InternalLoadBalancer", LoadBalancers)
    return mocks


def a_cell(**kwargs):
    @pulumi.runtime.test
    def run():
        return PineconeGCPCluster(
            "pc",
            PineconeGCPClusterArgs(
                pinecone_version="main-0000000",
                project=PROJECT,
                region="us-east4",
                availability_zones=["us-east4-a", "us-east4-b"],
                api_url="https://api.example.test",
                global_env="ci",
                **kwargs,
            ),
        )

    run()


def test_the_cell_is_named_after_the_suggestion_before_any_environment_exists(engine):
    a_cell()

    assert engine.named("pc-environment-name") == {
        "cloud": "gcp",
        "region": "us-east4",
        "global_env": "ci",
        "api_url": "https://api.example.test",
    }
    assert engine.named(CLUSTER)["name"] == f"cluster-{CELL}"
    assert engine.named("pc-gcs-data")["name"] == f"pc-data-{CELL}"
    assert engine.named("pc-dns-zone")["dnsName"] == "gcp-us-east4-ab12.byoc.pinecone.io."
    assert engine.position("pc-environment-name") < engine.position(CLUSTER)
    assert engine.position(CLUSTER) < engine.position("pc-environment")


def test_the_environment_is_created_with_the_issuer_gke_never_reports(engine):
    a_cell()

    environment = engine.named("pc-environment")
    assert environment["name"] == NAME
    assert environment["issuer"] == ISSUER
    assert "pinecone_api_key" not in environment and "secret" not in environment
    assert "proof" not in environment


def test_the_environment_holds_the_kubeconfig_gcloud_authenticates(engine):
    a_cell()

    kubeconfig = engine.named("pc-environment")["kubeconfig"]
    assert SECRET_SIG in kubeconfig, "the kubeconfig is encrypted in state"
    parsed = yaml.safe_load(plain(kubeconfig))
    assert parsed["clusters"][0]["cluster"]["server"] == "https://203.0.113.7"
    assert parsed["users"][0]["user"]["exec"]["command"] == GKE_AUTH_PLUGIN


def test_that_kubeconfig_mints_tokens_with_the_token_gcloud_holds(engine, monkeypatch):
    a_cell()
    monkeypatch.setattr(
        cluster_token.subprocess, "check_output", lambda *_args, **_kwargs: "fake-gcloud-token\n"
    )

    kubeconfig = yaml.safe_load(plain(engine.named("pc-environment")["kubeconfig"]))

    assert with_gcloud_token(kubeconfig)["users"][0]["user"] == {"token": "fake-gcloud-token"}


def test_no_gateway_or_datadog_key_is_minted_or_stored(engine):
    a_cell()

    assert "pc-cpgw-api-key" not in engine.names()
    assert not [n for n in engine.names() if "datadog" in n]
    assert not [n for n in engine.names() if "cpgw-credentials" in n]
    assert not [i for _t, _n, i in engine.resources if "cpgw_api_key" in i]


def told(engine):
    return json.loads(
        engine.named("pc-k8s-configmaps-pc-pulumi-outputs-config")["data"]["pulumi-outputs"]
    )


def test_the_cell_is_told_whose_tokens_to_accept(engine):
    a_cell()

    environment = engine.named("pc-environment")
    assert told(engine)["workload_token_issuer"] == environment["issuer"] == ISSUER
    assert told(engine)["environment_id"] == "pc-environment-id"
    assert told(engine)["organization_id"] == "org-1"
    assert engine.position("pc-environment") < engine.position(
        "pc-k8s-configmaps-pc-pulumi-outputs-config"
    )


def test_the_issuer_the_cell_is_told_is_the_one_the_environment_was_created_with(engine):
    # a cluster that reports another issuer later has not changed the environment's
    engine.environment = {"issuer": RECORDED_ISSUER}
    a_cell()

    assert engine.named("pc-environment")["issuer"] != RECORDED_ISSUER
    assert told(engine)["workload_token_issuer"] == RECORDED_ISSUER


@pytest.mark.parametrize("missing", [{"issuer": ""}, {"org_id": ""}], ids=["issuer", "org"])
def test_the_cell_is_told_all_of_it_or_none_of_it(engine, missing):
    engine.environment = missing
    a_cell()

    assert not {"workload_token_issuer", "environment_id", "organization_id"} & set(told(engine))


@pytest.mark.parametrize("name", ["pc-dns-delegation", "pc-amp-access", "pc-sli-project"])
def test_the_environment_is_set_up_by_its_id_with_no_credential(engine, name):
    a_cell()

    inputs = engine.named(name)
    assert inputs["environment_id"] == "pc-environment-id"
    assert "pinecone_api_key" not in inputs
    assert "kubeconfig" not in inputs
    assert engine.position("pc-environment") < engine.position(name)


def test_a_destroy_is_told_whose_login_to_check(engine):
    a_cell()

    assert engine.named("pc-uninstaller")["owner_org_id"] == "org-1"


def test_the_cell_refreshes_registry_credentials_with_its_own_token(engine):
    a_cell()

    cronjobs = [i for typ, _n, i in engine.resources if typ == "kubernetes:batch/v1:CronJob"]
    assert cronjobs
    for cronjob in cronjobs:
        pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert "cpgw-credentials" not in str(pod) and "CPGW_API_KEY" not in str(pod)
    assert "'audience': 'cpgw'" in str(cronjobs)


def test_buckets_are_made_after_the_environment_so_they_are_destroyed_before_it(engine):
    a_cell()

    buckets = [n for typ, n, _i in engine.resources if typ == BUCKET and n.startswith("pc-gcs-")]
    assert len(buckets) == 5
    for bucket in buckets:
        assert engine.position("pc-environment") < engine.position(bucket)


def test_each_bucket_waits_for_what_its_component_waits_for(engine, monkeypatch):
    waited_for = []

    def create_bucket(self, name, bucket_type, opts: pulumi.ResourceOptions):
        waited_for.append(opts.depends_on)
        return SimpleNamespace(name=pulumi.Output.from_input(name))

    monkeypatch.setattr(GCSBuckets, "_create_bucket", create_bucket)

    @pulumi.runtime.test
    def run():
        environment = gcp.serviceaccount.Account("stands-in-for-the-environment", account_id="e")
        GCSBuckets(
            "pc-gcs",
            cast(GCPConfig, SimpleNamespace()),
            cell_name=CELL,
            opts=pulumi.ResourceOptions(depends_on=[environment]),
        )
        return environment

    run()

    assert len(waited_for) == 5
    for depends_on in waited_for:
        assert [resource._name for resource in depends_on] == ["stands-in-for-the-environment"]


def test_the_issuer_names_the_cluster_by_project_location_and_name():
    assert issuer_url(PROJECT, "us-east4", f"cluster-{CELL}") == ISSUER
