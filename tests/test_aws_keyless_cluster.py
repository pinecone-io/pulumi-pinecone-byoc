"""The AWS cell built against pulumi's mock engine: what is created, from what, and what
waits for what, decided without deploying one."""

import json
import socket
from types import SimpleNamespace
from typing import cast

import pulumi
import pulumi_aws as aws
import pulumi_kubernetes as k8s
import pytest

from config.aws import AWSConfig
from pulumi_pinecone_byoc.aws import PineconeAWSCluster, PineconeAWSClusterArgs
from pulumi_pinecone_byoc.aws import cluster as aws_cluster
from pulumi_pinecone_byoc.aws.eks import issuer_url
from pulumi_pinecone_byoc.aws.s3 import S3Buckets
from pulumi_pinecone_byoc.common.k8s_configmaps import _together
from pulumi_pinecone_byoc.common.naming import cell_name
from pulumi_pinecone_byoc.common.providers import EnvironmentName, EnvironmentNameArgs

DYNAMIC = "pulumi-python:dynamic:Resource"
CLUSTER = "pc-eks-cluster"
BUCKET = "aws:s3/bucket:Bucket"
SECRET_SIG = pulumi.runtime.rpc._special_sig_key

NAME = "aws-us-east-2-ab12.byoc"
ISSUER = "oidc.eks.us-east-2.amazonaws.com/id/0123456789ABCDEF"
KUBECONFIG = {"clusters": [{"name": "c", "cluster": {"server": "https://eks.example.test"}}]}


def plain(value):
    return value["value"] if isinstance(value, dict) and SECRET_SIG in value else value


RECORDED_ISSUER = "https://oidc.eks.us-east-2.amazonaws.com/id/FEDCBA9876543210"


class Engine(pulumi.runtime.Mocks):
    def __init__(self):
        self.resources = []
        # what the control plane and the state hold for the environment, where a test
        # needs it to differ from what went in
        self.environment = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append((args.typ, args.name, dict(args.inputs)))
        outputs = dict(args.inputs)
        if args.typ == "aws:acm/certificate:Certificate":
            outputs["domainValidationOptions"] = [
                {
                    "resourceRecordName": f"_v{i}.example.test",
                    "resourceRecordType": "CNAME",
                    "resourceRecordValue": f"_value-{i}.acm-validations.aws",
                }
                for i in range(4)
            ]
        if args.typ == "aws:route53/zone:Zone":
            outputs["nameServers"] = ["ns-1.awsdns.test", "ns-2.awsdns.test"]
        if args.typ == DYNAMIC:
            # what the control plane would answer
            outputs.update(env_name=NAME, org_id="org-1", org_name="Acme Corp")
            outputs.update(
                api_key="fake-dd", key_id="k-1", pinecone_role_arn="arn:aws:iam::2:role/p"
            )
            outputs.update(amp_remote_write_endpoint="https://amp", amp_region="us-east-1")
            outputs.update(enabled=True, nameservers_seen=[], attempts=1)
        if args.name == "pc-environment":
            outputs.update(self.environment)
        return f"{args.name}-id", outputs

    def call(self, args: pulumi.runtime.MockCallArgs):
        if args.token.endswith("getCallerIdentity"):
            return {"accountId": "123456789012", "arn": "arn:aws:iam::1:user/u", "userId": "u"}
        if args.token.endswith("getAvailabilityZones"):
            return {"names": ["us-east-2a", "us-east-2b"], "zoneIds": ["use2-az1", "use2-az2"]}
        return {}

    def named(self, name):
        (inputs,) = [i for _typ, n, i in self.resources if n == name]
        return {prop: value for prop, value in inputs.items() if prop != "__provider"}

    def names(self):
        return [name for _typ, name, _inputs in self.resources]

    def position(self, name):
        return self.names().index(name)


class Cluster(pulumi.ComponentResource):
    """Stands in for EKS, whose provider hands back resources the mock engine cannot make.
    What it knows of the cluster is known only once its one resource exists."""

    def __init__(self, name, _config, _vpc, cell_name, opts=None):
        super().__init__("pinecone:byoc:EKS", name, None, opts)
        child = pulumi.ResourceOptions(parent=self)
        made = aws.iam.Role(CLUSTER, assume_role_policy="{}", opts=child)
        self.kubeconfig = made.id.apply(lambda _: KUBECONFIG)
        self.oidc_provider_url = made.id.apply(lambda _: ISSUER)
        self.oidc_issuer_url = self.oidc_provider_url.apply(issuer_url)
        self.oidc_provider_arn = made.id.apply(lambda _: "arn:aws:iam::1:oidc-provider/eks")
        self.provider = k8s.Provider(f"{name}-k8s", opts=child)
        self.node_role_name = made.id
        self.node_role_arn = made.id
        self.cluster_name = made.id
        self.cluster_security_group_id = made.id
        self.cluster = SimpleNamespace(eks_cluster=SimpleNamespace(endpoint=made.id))
        self.base64_encoded_user_data = None


class LoadBalancers(pulumi.ComponentResource):
    """Stands in for NLB, which polls AWS for the load balancer a controller creates."""

    def __init__(self, name, *_args, opts=None, **_kwargs):
        super().__init__("pinecone:byoc:NLB", name, None, opts)
        self.vpc_endpoint_service = SimpleNamespace(service_name=pulumi.Output.from_input("svc"))
        self.nlb_dns_name = pulumi.Output.from_input("nlb.example.test")
        self.target_group_arn = pulumi.Output.from_input("arn:aws:elasticloadbalancing:tg")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a unit test must not reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture
def engine(monkeypatch):
    mocks = Engine()
    pulumi.runtime.set_mocks(mocks, preview=False)
    monkeypatch.setattr(aws_cluster, "EKS", Cluster)
    monkeypatch.setattr(aws_cluster, "NLB", LoadBalancers)
    return mocks


def a_cell(**kwargs):
    @pulumi.runtime.test
    def run():
        return PineconeAWSCluster(
            "pc",
            PineconeAWSClusterArgs(
                pinecone_version="main-0000000",
                region="us-east-2",
                availability_zones=["us-east-2a", "us-east-2b"],
                api_url="https://api.example.test",
                global_env="ci",
                **kwargs,
            ),
        )

    run()


def test_the_cell_is_named_after_the_suggestion_before_any_environment_exists(engine):
    a_cell()

    assert engine.named("pc-environment-name") == {
        "cloud": "aws",
        "region": "us-east-2",
        "global_env": "ci",
        "api_url": "https://api.example.test",
    }
    assert engine.named("pc-s3-data")["bucket"] == "pc-data-acmecorp-byoc-ab12"
    assert engine.named("pc-dns-zone")["name"] == f"{NAME}.pinecone.io"
    assert engine.position("pc-environment-name") < engine.position("pc-dns-zone")
    assert engine.position("pc-dns-zone") < engine.position("pc-environment")


def test_the_environment_is_created_with_the_clusters_issuer_and_kubeconfig(engine):
    a_cell()

    environment = engine.named("pc-environment")
    assert environment["name"] == NAME
    assert environment["issuer"] == f"https://{ISSUER}"
    assert json.loads(plain(environment["kubeconfig"])) == KUBECONFIG
    assert SECRET_SIG in environment["kubeconfig"], "the kubeconfig is encrypted in state"
    assert "pinecone_api_key" not in environment and "secret" not in environment
    assert "proof" not in environment
    assert engine.position(CLUSTER) < engine.position("pc-environment")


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
    assert told(engine)["workload_token_issuer"] == environment["issuer"] == f"https://{ISSUER}"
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


def test_the_operator_may_change_only_its_own_clusters_scaling_groups(engine):
    a_cell()

    policy = json.loads(engine.named("pc-pulumi-operator-operator-scaling-groups-policy")["policy"])
    changes, *_reads = policy["Statement"]
    assert changes["Resource"].endswith(":autoScalingGroupName/asg-*-acmecorp-byoc-ab12")
    assert told(engine)["operator_scaling_groups"] is True


def test_the_operator_may_pass_only_the_node_role(engine):
    a_cell()

    statements = json.loads(engine.named("pc-pulumi-operator-operator-eks-policy")["policy"])[
        "Statement"
    ]
    [passing] = [s for s in statements if "iam:PassRole" in s["Action"]]
    assert passing["Resource"] == told(engine)["aws_ec2_iam_role_arn"]


def test_a_destroy_is_told_whose_login_to_check(engine):
    a_cell()

    assert engine.named("pc-uninstaller")["owner_org_id"] == "org-1"


def test_certificates_follow_the_delegation_and_the_delegation_the_environment(engine):
    a_cell()

    assert engine.position("pc-environment") < engine.position("pc-dns-delegation")
    assert engine.position("pc-dns-delegation") < engine.position("pc-dns-cert")
    assert engine.position("pc-dns-delegation") < engine.position("pc-dns-private-cert")


def test_a_customers_domain_is_checked_before_anything_is_built(engine):
    a_cell(domain="corp.example.com", delegation_wait_seconds=0)

    assert "pc-dns-delegation" not in engine.names(), "their zone is theirs to delegate"
    assert engine.position("pc-dns-delegated") < engine.position(CLUSTER)
    assert engine.position("pc-dns-delegated") < engine.position("pc-environment")
    assert engine.named("pc-environment")["domain"] == "corp.example.com"


def test_buckets_are_made_after_the_environment_so_they_are_destroyed_before_it(engine):
    a_cell()

    buckets = [n for typ, n, _i in engine.resources if typ == BUCKET and n.startswith("pc-s3-")]
    assert len(buckets) == 5
    for bucket in buckets:
        assert engine.position("pc-environment") < engine.position(bucket)


def test_each_bucket_waits_for_what_its_component_waits_for(engine, monkeypatch):
    waited_for = []

    def create_bucket(self, name, bucket_type, kms_key_arn=None, *, opts: pulumi.ResourceOptions):
        waited_for.append(opts.depends_on)
        return SimpleNamespace(
            id=pulumi.Output.from_input(name), arn=pulumi.Output.from_input(name)
        )

    monkeypatch.setattr(S3Buckets, "_create_bucket", create_bucket)

    @pulumi.runtime.test
    def run():
        environment = aws.iam.Role("stands-in-for-the-environment", assume_role_policy="{}")
        S3Buckets(
            "pc-s3",
            cast(AWSConfig, SimpleNamespace()),
            cell_name="acmecorp-byoc-ab12",
            opts=pulumi.ResourceOptions(depends_on=[environment]),
        )
        return environment

    run()

    assert len(waited_for) == 5
    for depends_on in waited_for:
        assert [resource._name for resource in depends_on] == ["stands-in-for-the-environment"]


def test_the_environments_name_is_the_one_suggested(engine):
    @pulumi.runtime.test
    def run():
        name = EnvironmentName(
            "pc-environment-name",
            EnvironmentNameArgs(cloud="aws", region="us-east-2", global_env="ci", api_url="u"),
        )
        return cell_name(name).apply(lambda cell: check(cell))

    def check(cell):
        assert cell == "acmecorp-byoc-ab12"

    run()


@pytest.mark.parametrize(
    "url", [ISSUER, f"https://{ISSUER}"], ids=["without-a-scheme", "with-a-scheme"]
)
def test_the_issuer_is_the_oidc_providers_url_with_its_scheme(url):
    assert issuer_url(url) == f"https://{ISSUER}"


@pytest.mark.parametrize("missing", ["workload_token_issuer", "environment_id", "organization_id"])
@pytest.mark.parametrize("absent", [None, ""], ids=["none", "empty"])
def test_one_value_missing_leaves_none_of_the_three(missing, absent):
    whole = {
        "workload_token_issuer": f"https://{ISSUER}",
        "environment_id": "env-1",
        "organization_id": "org-1",
    }

    assert _together(whole) == whole
    assert _together({**whole, missing: absent}) == dict.fromkeys(whole)
