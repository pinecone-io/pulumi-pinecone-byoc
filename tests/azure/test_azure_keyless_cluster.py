"""The Azure cell built against pulumi's mock engine: what is created, from what, and what
waits for what, decided without deploying one."""

import base64
import json
import socket
from types import SimpleNamespace
from typing import cast

import pulumi
import pulumi_azure_native as azure_native
import pytest
import yaml

from config.azure import AzureConfig
from pulumi_pinecone_byoc.azure import PineconeAzureCluster, PineconeAzureClusterArgs
from pulumi_pinecone_byoc.azure.aks import AKS
from pulumi_pinecone_byoc.azure.storage import CONTAINER_TYPES, BlobStorage

DYNAMIC = "pulumi-python:dynamic:Resource"
MANAGED_CLUSTER = "azure-native:containerservice:ManagedCluster"
STORAGE_ACCOUNT = "azure-native:storage:StorageAccount"
CONTAINER = "azure-native:storage:BlobContainer"
DNS_ZONE = "azure-native:network:Zone"
LIST_KEYS = "azure-native:storage:listStorageAccountKeys"
LIST_CREDENTIALS = "azure-native:containerservice:listManagedClusterUserCredentials"
CLUSTER = "pc-aks-cluster"
SECRET_SIG = pulumi.runtime.rpc._special_sig_key

NAME = "azure-eastus2-ab12.byoc"
CELL = "acmecorp-byoc-ab12"
SUBSCRIPTION = "11111111-2222-3333-4444-555555555555"
# AKS ends its issuer with a slash, and the tokens the cluster signs carry it that way
ISSUER = "https://eastus2.oic.prod-aks.azure.test/tenant/cluster/"
# what AKS hands out while local accounts are on: a credential in the file, no login plugin
KUBECONFIG = yaml.safe_dump(
    {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [{"name": "c", "cluster": {"server": "https://cell.hcp.azmk8s.test:443"}}],
        "users": [{"name": "u", "user": {"token": "fake-aks-user-token"}}],
        "contexts": [{"name": "x", "context": {"cluster": "c", "user": "u"}}],
        "current-context": "x",
    }
)


def plain(value):
    return value["value"] if isinstance(value, dict) and SECRET_SIG in value else value


RECORDED_ISSUER = "https://eastus2.oic.prod-aks.azure.test/tenant/another-cluster/"


class Engine(pulumi.runtime.Mocks):
    def __init__(self):
        self.resources = []
        # what the control plane and the state hold for the environment, where a test
        # needs it to differ from what went in
        self.environment = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append((args.typ, args.name, dict(args.inputs)))
        outputs = dict(args.inputs)
        if args.typ == MANAGED_CLUSTER:
            # a list going in and a map coming out, so it needs the response shape
            outputs["identity"] = {
                "type": "UserAssigned",
                "userAssignedIdentities": {
                    "/id": {"clientId": "client", "principalId": "principal"}
                },
            }
            outputs["oidcIssuerProfile"] = {"enabled": True, "issuerURL": ISSUER}
        if args.typ == DNS_ZONE:
            outputs["nameServers"] = ["ns1-01.azure-dns.test.", "ns2-01.azure-dns.test."]
        if args.typ == DYNAMIC:
            # what the control plane would answer
            outputs.update(env_name=NAME, org_id="org-1", org_name="Acme Corp")
            outputs.update(
                api_key="fake-dd", key_id="k-1", pinecone_role_arn="arn:aws:iam::2:role/p"
            )
            outputs.update(amp_remote_write_endpoint="https://amp", amp_region="us-east-1")
        if args.name == "pc-environment":
            outputs.update(self.environment)
        outputs.setdefault("name", args.name)
        return f"{args.name}-id", outputs

    def call(self, args: pulumi.runtime.MockCallArgs):
        if args.token.endswith("getClientConfig"):
            return {"tenantId": "tenant", "subscriptionId": SUBSCRIPTION, "clientId": "c"}
        if args.token == LIST_KEYS:
            return {"keys": [{"keyName": "key1", "value": "not-a-key"}]}
        if args.token == LIST_CREDENTIALS:
            encoded = base64.b64encode(KUBECONFIG.encode()).decode()
            return {"kubeconfigs": [{"name": "clusterUser", "value": encoded}]}
        return {}

    def named(self, name):
        (inputs,) = [i for _typ, n, i in self.resources if n == name]
        return {prop: value for prop, value in inputs.items() if prop != "__provider"}

    def names(self):
        return [name for _typ, name, _inputs in self.resources]

    def position(self, name):
        return self.names().index(name)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a unit test must not reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    # it resolves the API server's name before handing the kubeconfig on
    monkeypatch.setattr(AKS, "_wait_for_api_server", staticmethod(lambda kubeconfig: kubeconfig))


@pytest.fixture
def engine():
    mocks = Engine()
    pulumi.runtime.set_mocks(mocks, preview=False)
    return mocks


def a_cell(**kwargs):
    @pulumi.runtime.test
    def run():
        return PineconeAzureCluster(
            "pinecone-byoc",
            PineconeAzureClusterArgs(
                pinecone_version="main-0000000",
                subscription_id=SUBSCRIPTION,
                region="eastus2",
                availability_zones=["2", "3"],
                api_url="https://api.example.test",
                global_env="ci",
                **kwargs,
            ),
        )

    run()


def test_the_cell_is_named_after_the_suggestion_before_any_environment_exists(engine):
    a_cell()

    assert engine.named("pc-environment-name") == {
        "cloud": "azure",
        "region": "eastus2",
        "global_env": "ci",
        "api_url": "https://api.example.test",
    }
    assert engine.named(CLUSTER)["resourceName"] == f"cluster-{CELL}"
    assert engine.named("pc-storage-data")["containerName"] == f"pc-data-{CELL}"
    assert engine.named("pc-dns-zone")["zoneName"] == "azure-eastus2-ab12.byoc.pinecone.io"
    assert engine.position("pc-environment-name") < engine.position(CLUSTER)
    assert engine.position(CLUSTER) < engine.position("pc-environment")


def test_the_environment_is_created_with_the_issuer_aks_reports_as_it_reports_it(engine):
    a_cell()

    environment = engine.named("pc-environment")
    assert environment["name"] == NAME
    assert environment["issuer"] == ISSUER, "the trailing slash is part of the tokens' issuer"
    assert environment["cloud"] == "azure" and environment["region"] == "eastus2"
    assert "pinecone_api_key" not in environment and "secret" not in environment
    assert "proof" not in environment


def test_the_environment_holds_the_kubeconfig_aks_handed_out(engine):
    a_cell()

    kubeconfig = engine.named("pc-environment")["kubeconfig"]
    assert SECRET_SIG in kubeconfig, "the kubeconfig is encrypted in state"
    assert plain(kubeconfig) == KUBECONFIG
    assert "exec" not in yaml.safe_load(plain(kubeconfig))["users"][0]["user"]


def test_no_gateway_or_datadog_key_is_minted_or_stored(engine):
    a_cell()

    assert "pc-cpgw-api-key" not in engine.names()
    assert not [n for n in engine.names() if "datadog" in n]
    assert not [n for n in engine.names() if "cpgw-credentials" in n]
    assert not [i for _t, _n, i in engine.resources if "cpgw_api_key" in i]


def test_the_cell_is_told_of_no_gateway_key(engine):
    a_cell()

    assert told(engine)["cell_name"] == CELL
    assert not [key for key in told(engine) if "cpgw" in key]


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


def test_storage_is_made_after_the_environment_so_it_is_destroyed_before_it(engine):
    a_cell()

    stored = [
        n
        for typ, n, _i in engine.resources
        if typ in (STORAGE_ACCOUNT, CONTAINER) and n.startswith("pc-storage-")
    ]
    assert len(stored) == 1 + len(CONTAINER_TYPES)
    for name in stored:
        assert engine.position("pc-environment") < engine.position(name)


def test_the_account_and_each_container_wait_for_what_their_component_waits_for(monkeypatch):
    waited_for = {}

    def record(kind):
        def create(name, *_args, opts: pulumi.ResourceOptions, **_kwargs):
            waited_for[name] = (kind, opts.depends_on, opts.protect)
            return SimpleNamespace(name=pulumi.Output.from_input(name))

        return create

    monkeypatch.setattr(azure_native.storage, "StorageAccount", record("account"))
    monkeypatch.setattr(azure_native.storage, "BlobContainer", record("container"))
    monkeypatch.setattr(azure_native.storage, "BlobServiceProperties", record("other"))
    monkeypatch.setattr(azure_native.storage, "ManagementPolicy", record("other"))
    monkeypatch.setattr(
        azure_native.storage,
        "list_storage_account_keys",
        lambda **_kwargs: SimpleNamespace(keys=[SimpleNamespace(value="not-a-key")]),
    )
    pulumi.runtime.set_mocks(Engine(), preview=False)

    @pulumi.runtime.test
    def run():
        environment = azure_native.resources.ResourceGroup(
            "stands-in-for-the-environment", resource_group_name="e"
        )
        BlobStorage(
            "pc-storage",
            cast(AzureConfig, SimpleNamespace(tags=lambda: {})),
            cell_name=CELL,
            resource_group_name="rg",
            deletion_protection=True,
            opts=pulumi.ResourceOptions(depends_on=[environment]),
        )
        return environment

    run()

    data = {name: rest for name, rest in waited_for.items() if rest[0] != "other"}
    assert len(data) == 1 + len(CONTAINER_TYPES)
    for _kind, depends_on, protect in data.values():
        assert [resource._name for resource in depends_on] == ["stands-in-for-the-environment"]
        assert protect is True
