"""What the installer leaves in the cell to call the control plane with: a token the
kubelet projects for the refresher's own service account, and no stored key."""

import pulumi
import pulumi_kubernetes as k8s
import pytest

from pulumi_pinecone_byoc.common.cred_refresher import (
    RegistryCredentialRefresher,
    _build_refresher_script,
)
from pulumi_pinecone_byoc.common.k8s_secrets import K8sSecrets
from pulumi_pinecone_byoc.common.pinetools import Pinetools

CRONJOB = "kubernetes:batch/v1:CronJob"
SECRET = "kubernetes:core/v1:Secret"


class Engine(pulumi.runtime.Mocks):
    def __init__(self):
        self.resources = []

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        self.resources.append((args.typ, args.name, args.inputs))
        return f"{args.name}-id", dict(args.inputs)

    def call(self, args: pulumi.runtime.MockCallArgs):
        return {}

    def of(self, typ):
        return [inputs for t, _name, inputs in self.resources if t == typ]


@pytest.fixture
def engine():
    mocks = Engine()
    pulumi.runtime.set_mocks(mocks, preview=False)
    return mocks


@pytest.mark.parametrize("registry", ["ecr", "gcr", "acr"])
def test_the_refresher_sends_the_token_it_is_projected(registry):
    script = _build_refresher_script(registry)

    assert (
        '--header="x-pinecone-workload-token: $(cat /var/run/secrets/pinecone/cpgw/token)"'
        in script
    )
    assert f'"${{CPGW_URL}}/internal/cpgw/infra/cr-token?registry={registry}"' in script
    assert "CPGW_API_KEY" not in script and "api-key" not in script.lower()


def test_the_refresher_mounts_a_token_for_the_gateway_and_reads_no_secret(engine):
    @pulumi.runtime.test
    def run():
        RegistryCredentialRefresher(
            "pc-ecr-refresher",
            k8s_provider=k8s.Provider("k8s"),
            cpgw_url="https://api.example.test",
        )

    run()

    (cronjob,) = engine.of(CRONJOB)
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    (container,) = pod["containers"]

    assert pod["volumes"] == [
        {
            "name": "cpgw-token",
            "projected": {
                "sources": [
                    {
                        "serviceAccountToken": {
                            "audience": "cpgw",
                            "expirationSeconds": 3600,
                            "path": "token",
                        }
                    }
                ]
            },
        }
    ]
    assert container["volumeMounts"] == [
        {"name": "cpgw-token", "mountPath": "/var/run/secrets/pinecone/cpgw", "readOnly": True}
    ]
    assert [env["name"] for env in container["env"]] == ["CPGW_URL", "EXTRA_NAMESPACES"]
    assert "secretKeyRef" not in str(container)


def test_the_refresher_reads_and_changes_no_secret_but_its_own(engine):
    @pulumi.runtime.test
    def run():
        RegistryCredentialRefresher(
            "pc-ecr-refresher",
            k8s_provider=k8s.Provider("k8s"),
            cpgw_url="https://api.example.test",
        )

    run()

    (role,) = engine.of("kubernetes:rbac.authorization.k8s.io/v1:ClusterRole")
    on_secrets = [rule for rule in role["rules"] if rule["resources"] == ["secrets"]]

    assert [(rule.get("resourceNames"), rule["verbs"]) for rule in on_secrets] == [
        (["regcred"], ["get", "update", "patch"]),
        (None, ["create"]),
    ]


def test_no_gateway_key_is_written_into_the_cell(engine):
    @pulumi.runtime.test
    def run():
        K8sSecrets("pc-k8s-secrets", k8s_provider=k8s.Provider("k8s"), dd_api_key="fake-dd")

    run()

    names = [secret["metadata"]["name"] for secret in engine.of(SECRET)]
    assert "cpgw-credentials" not in names
    assert set(names) == {"gcps-api-key", "datadog-api-key"}


def test_the_autoscaler_may_not_take_the_node_from_under_the_install(engine):
    @pulumi.runtime.test
    def run():
        Pinetools(
            "pc-pinetools",
            k8s_provider=k8s.Provider("k8s"),
            pinecone_version="main-abc",
            pinetools_image="registry.example.test/pinetools:main-abc",
        )

    run()

    (job,) = engine.of("kubernetes:batch/v1:Job")
    annotations = job["spec"]["template"]["metadata"]["annotations"]
    assert annotations == {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"}

    pod = job["spec"]["template"]["spec"]
    assert pod["restartPolicy"] == "Never"


def test_the_install_checks_the_cell_with_a_token_the_public_api_accepts(engine):
    @pulumi.runtime.test
    def run():
        Pinetools(
            "pc-pinetools",
            k8s_provider=k8s.Provider("k8s"),
            pinecone_version="main-abc",
            pinetools_image="registry.example.test/pinetools:main-abc",
        )

    run()

    (job,) = engine.of("kubernetes:batch/v1:Job")
    pod = job["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    install, token, check = container["args"][0].split(" && ")

    assert (install, check) == ("pinetools cluster install", "pinetools cluster check")
    assert token == (
        "kubectl create token tooling-sa --namespace tooling --audience pinecone-api"
        " --duration 1h > /var/run/secrets/pinecone/api/token"
    )
    assert container["volumeMounts"] == [
        {"name": "pinecone-api-token", "mountPath": "/var/run/secrets/pinecone/api"}
    ]
    assert pod["volumes"] == [{"name": "pinecone-api-token", "emptyDir": {"medium": "Memory"}}]
