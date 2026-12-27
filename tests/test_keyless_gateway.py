"""What the installer sends the control plane, and as whom: the organization owner signed
in to the Pinecone CLI, or a machine the tailnet vouches for. The cluster signs one thing, the
proof an environment is created with."""

import json
import socket
from types import SimpleNamespace

import pytest

from pulumi_pinecone_byoc.common import api, cluster_token, cred_refresher, providers
from pulumi_pinecone_byoc.common.api import (
    PineconeApiError,
    PineconeApiInternalError,
    create_environment,
    delete_environment,
    suggest_environment_name,
)
from pulumi_pinecone_byoc.common.pinecone_cli import PineconeLoginRequired
from pulumi_pinecone_byoc.common.providers import (
    AmpAccessProvider,
    CpgwApiKeyProvider,
    DatadogApiKeyProvider,
    DnsDelegationProvider,
    EnvironmentNameProvider,
    EnvironmentProvider,
    SliProjectProvider,
)
from pulumi_pinecone_byoc.common.uninstaller import ClusterUninstallerProvider

API_URL = "https://api.example.test"
BOOTSTRAP = f"{API_URL}/internal/cpgw/infra/bootstrap"
INFRA = f"{API_URL}/internal/cpgw/infra"
NAME = "aws-us-east-2-ab12.byoc"
ISSUER = "https://oidc.eks.us-east-2.amazonaws.com/id/0123456789ABCDEF"
KUBECONFIG = json.dumps({"fake": "kubeconfig"})

# short and shapeless on purpose: see "Keep fabricated credentials in tests below full length"
ACCESS_TOKEN = "fake-access"
API_KEY = "fake-key"
GATEWAY_KEY = "fake-gateway-key"

SUGGESTION = {"name": NAME, "org_id": "org-1", "org_name": "Acme Corp"}
ENVIRONMENT = {"id": "env-1", **SUGGESTION}
OWNER = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
TAILNET_URL = "http://operator.example.test"
ON_THE_TAILNET = {"Content-Type": "application/json"}
PLACE: dict[str, str] = {"cloud": "aws", "region": "us-east-2", "global_env": "ci"}

ENVIRONMENT_PROPS = {
    **PLACE,
    "api_url": API_URL,
    "name": NAME,
    "issuer": ISSUER,
    "kubeconfig": KUBECONFIG,
    "is_public_endpoint_enabled": True,
    "domain": None,
}
ENVIRONMENT_STATE = {
    **ENVIRONMENT_PROPS,
    "env_name": NAME,
    "org_id": "org-1",
    "org_name": "Acme",
}
SETUP_PROPS = {"api_url": API_URL, "environment_id": "env-1"}
SETUP = f"{INFRA}/environments/env-1"


def outs_of(result) -> dict:
    assert result.outs is not None
    return result.outs


def answer(status, body):
    return SimpleNamespace(
        status_code=status, ok=status < 400, json=lambda: body, text=json.dumps(body)
    )


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a unit test must not reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(autouse=True)
def off_the_tailnet(monkeypatch):
    monkeypatch.delenv(api.TAILNET_URL_VARIABLE, raising=False)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    slept = []
    monkeypatch.setattr(api.time, "sleep", slept.append)
    monkeypatch.setattr(api.pulumi.log, "warn", lambda *_a, **_k: None)
    monkeypatch.setattr(providers.pulumi.log, "info", lambda *_a, **_k: None)
    monkeypatch.setattr(providers.pulumi.log, "warn", lambda *_a, **_k: None)
    return slept


@pytest.fixture
def gateway(monkeypatch):
    """Answers each request with the next queued answer, repeating the last one."""
    calls = []
    answers = [answer(200, ENVIRONMENT)]

    def request(**kwargs):
        calls.append(kwargs)
        return answers[min(len(calls), len(answers)) - 1]

    monkeypatch.setattr(api.requests, "request", request)
    return SimpleNamespace(calls=calls, answers=answers)


@pytest.fixture
def signed_in(monkeypatch):
    asked = []

    def access_token():
        asked.append("pc")
        return ACCESS_TOKEN

    monkeypatch.setattr(api, "access_token", access_token)
    monkeypatch.setattr(api, "signed_in_organization_id", lambda: "org-1")
    return asked


@pytest.fixture
def signed_out(monkeypatch):
    def access_token():
        raise PineconeLoginRequired("Run 'pc login' again.")

    monkeypatch.setattr(api, "access_token", access_token)
    monkeypatch.setattr(api, "signed_in_organization_id", access_token)


@pytest.fixture
def on_the_tailnet(monkeypatch, signed_out):
    monkeypatch.setenv(api.TAILNET_URL_VARIABLE, TAILNET_URL)


@pytest.fixture
def minted(monkeypatch):
    """The cluster signs a new token on every ask."""
    asks = SimpleNamespace(audiences=[], kubeconfigs=[])

    def mint(kubeconfig, audience):
        asks.kubeconfigs.append(kubeconfig)
        asks.audiences.append(audience)
        return f"fake-{audience}-{asks.audiences.count(audience)}"

    monkeypatch.setattr(providers, "mint_cluster_token", mint)
    return asks


def create(**overrides):
    return create_environment(
        cloud="aws",
        region="us-east-2",
        global_env="ci",
        api_url=API_URL,
        name=NAME,
        issuer=ISSUER,
        proof="fake-proof",
        **overrides,
    )


# --- the name ---------------------------------------------------------------


def test_a_name_is_asked_for_as_the_owner_signed_in_to_the_cli(gateway, signed_in):
    gateway.answers[:] = [answer(200, SUGGESTION)]

    suggested = suggest_environment_name(**PLACE, api_url=API_URL)

    assert gateway.calls == [
        {
            "method": "POST",
            "url": f"{BOOTSTRAP}/environment-names",
            "headers": OWNER,
            "json": PLACE,
        }
    ]
    assert (suggested.name, suggested.org_id, suggested.org_name) == (NAME, "org-1", "Acme Corp")


def test_the_cli_is_asked_at_each_call_never_once_for_the_run(gateway, signed_in):
    gateway.answers[:] = [answer(200, SUGGESTION), answer(200, ENVIRONMENT)]

    suggest_environment_name(**PLACE, api_url=API_URL)
    create()

    assert signed_in == ["pc", "pc"]


def test_a_login_that_ran_out_stops_before_anything_is_sent(gateway, signed_out):
    with pytest.raises(PineconeLoginRequired, match="pc login"):
        suggest_environment_name(**PLACE, api_url=API_URL)

    assert gateway.calls == []


def test_a_refused_login_says_to_log_in_again(gateway, signed_in):
    gateway.answers[:] = [answer(401, {"error": "refused"})]

    with pytest.raises(PineconeApiError, match="owner of the organization") as raised:
        suggest_environment_name(**PLACE, api_url=API_URL)

    assert raised.value.code == 401
    assert "Run 'pc login' again" in str(raised.value) and "pc target" in str(raised.value)
    assert ACCESS_TOKEN not in str(raised.value)


def test_a_forbidden_owner_is_told_what_the_control_plane_said_and_nothing_else(gateway, signed_in):
    """A 403 is a missing owner role, a plan that has no BYOC, or creation switched off:
    signing in again fixes none of them."""
    gateway.answers[:] = [answer(403, {"error": "needs the organization owner role"})]

    with pytest.raises(PineconeApiError, match="needs the organization owner role") as raised:
        suggest_environment_name(**PLACE, api_url=API_URL)

    assert raised.value.code == 403
    assert "pc login" not in str(raised.value)


def test_the_suggested_name_is_kept_and_never_asked_for_again(gateway, signed_in):
    gateway.answers[:] = [answer(200, SUGGESTION)]
    provider = EnvironmentNameProvider()

    created = provider.create({**PLACE, "api_url": API_URL})
    kept = outs_of(created)

    assert created.id == NAME
    assert kept == {
        **PLACE,
        "api_url": API_URL,
        "env_name": NAME,
        "org_id": "org-1",
        "org_name": "Acme Corp",
    }
    later = {**kept, "cloud": "AWS", "api_url": "https://other.example.test"}
    diff = provider.diff(NAME, kept, later)
    assert not diff.changes and not diff.replaces
    assert provider.delete(NAME, kept) is None
    assert len(gateway.calls) == 1


@pytest.mark.parametrize(
    "prop, value", [("region", "eu-west-1"), ("global_env", "prod"), ("cloud", "gcp")]
)
def test_a_name_suggested_for_one_place_is_not_reused_for_another(gateway, prop, value):
    kept = {**PLACE, "api_url": API_URL, **SUGGESTION, "env_name": NAME}

    with pytest.raises(Exception, match="destroy this stack and install again") as raised:
        EnvironmentNameProvider().diff(NAME, kept, {**kept, prop: value})

    assert NAME in str(raised.value) and value in str(raised.value)
    assert gateway.calls == []


# --- the environment --------------------------------------------------------


def test_the_environment_is_created_with_its_name_issuer_and_proof(gateway, signed_in):
    environment = create(domain=None)

    assert gateway.calls == [
        {
            "method": "POST",
            "url": f"{BOOTSTRAP}/environments",
            "headers": OWNER,
            "json": {
                **PLACE,
                "is_public_endpoint_enabled": True,
                "name": NAME,
                "issuer": ISSUER,
                "proof": "fake-proof",
            },
        }
    ]
    assert environment.id == "env-1"


def test_an_environment_created_under_another_name_is_refused(gateway, signed_in):
    gateway.answers[:] = [answer(200, {**ENVIRONMENT, "name": "aws-us-east-2-zz99.byoc"})]

    with pytest.raises(PineconeApiError, match="already named after"):
        create()


@pytest.mark.parametrize(
    "created, props, said",
    [
        ({"org_id": "org-2", "org_name": "Other Corp"}, {}, "org-1.*Other Corp.*org-2"),
        ({"name": "aws-us-east-2-zz99.byoc"}, {}, "already named after"),
        ({}, {"domain": "corp.example.com"}, "does not record a domain"),
        ({"domain": "pinecone.io"}, {"domain": "corp.example.com"}, "recorded domain"),
    ],
)
def test_an_environment_this_cell_cannot_use_is_removed_before_the_run_fails(
    gateway, signed_in, minted, created, props, said
):
    gateway.answers[:] = [answer(200, {**ENVIRONMENT, **created}), answer(200, {})]

    with pytest.raises(PineconeApiError, match=said) as raised:
        EnvironmentProvider().create({**ENVIRONMENT_PROPS, "expected_org_id": "org-1", **props})

    assert "has been removed" in str(raised.value)
    assert [call["method"] for call in gateway.calls] == ["POST", "DELETE"]
    assert gateway.calls[1]["url"] == f"{BOOTSTRAP}/environments/env-1"
    assert gateway.calls[1]["headers"] == OWNER, "the credential that created it removes it"
    assert minted.audiences == ["cpgw-issuer-registration"]


def test_a_refused_environment_that_cannot_be_removed_is_named_for_support(
    gateway, signed_in, minted
):
    gateway.answers[:] = [
        answer(200, {**ENVIRONMENT, "org_id": "org-2"}),
        answer(403, {"error": "forbidden"}),
    ]

    with pytest.raises(PineconeApiError, match="suggested for organization org-1") as raised:
        EnvironmentProvider().create({**ENVIRONMENT_PROPS, "expected_org_id": "org-1"})

    assert "env-1" in str(raised.value) and "could not be removed" in str(raised.value)
    assert "fake-cpgw" not in str(raised.value) and ACCESS_TOKEN not in str(raised.value)


def test_an_environment_in_the_organization_the_name_was_suggested_for_is_kept(
    gateway, signed_in, minted
):
    created = EnvironmentProvider().create({**ENVIRONMENT_PROPS, "expected_org_id": "org-1"})

    assert created.id == "env-1" and outs_of(created)["org_id"] == "org-1"
    assert [call["method"] for call in gateway.calls] == ["POST"]


def test_the_organization_a_name_was_suggested_for_never_changes_the_environment():
    news = {**ENVIRONMENT_PROPS, "expected_org_id": "org-2"}

    diff = EnvironmentProvider().diff("env-1", ENVIRONMENT_STATE, news)

    assert not diff.changes and not diff.replaces


@pytest.mark.parametrize("status", [500, 503, 504])
def test_a_create_is_never_sent_twice_by_the_request_itself(gateway, signed_in, no_waiting, status):
    gateway.answers[:] = [answer(status, "unavailable")]

    with pytest.raises(PineconeApiInternalError) as raised:
        create()

    assert raised.value.code == status
    assert len(gateway.calls) == 1
    assert no_waiting == []


def test_a_taken_name_or_a_bound_issuer_says_what_to_do(gateway, signed_in):
    gateway.answers[:] = [answer(409, {"error": "conflict"})]

    with pytest.raises(PineconeApiError, match="destroy this stack and install again") as raised:
        create()

    assert raised.value.code == 409
    assert NAME in str(raised.value)
    assert "fake-proof" not in str(raised.value) and ACCESS_TOKEN not in str(raised.value)


def test_the_proof_is_minted_in_create_and_is_never_in_state(gateway, signed_in, minted):
    created = EnvironmentProvider().create(ENVIRONMENT_PROPS)

    assert minted.audiences == ["cpgw-issuer-registration"]
    assert minted.kubeconfigs == [KUBECONFIG]
    assert gateway.calls[0]["json"]["proof"] == "fake-cpgw-issuer-registration-1"
    assert created.id == "env-1"
    assert created.outs == {
        **ENVIRONMENT_PROPS,
        "env_name": NAME,
        "org_id": "org-1",
        "org_name": "Acme Corp",
    }
    assert "fake-cpgw-issuer-registration" not in json.dumps(created.outs)
    assert ACCESS_TOKEN not in json.dumps(created.outs)


@pytest.mark.parametrize("status", [500, 503, 504])
def test_a_create_the_gateway_could_not_answer_is_sent_again_with_a_new_proof(
    gateway, signed_in, minted, no_waiting, status
):
    """503 is a new cluster whose keys are not published yet. After the others the create may
    have taken effect, and the control plane answers a repeat with the environment it made."""
    gateway.answers[:] = [answer(status, "no"), answer(status, "no"), answer(200, ENVIRONMENT)]

    EnvironmentProvider().create(ENVIRONMENT_PROPS)

    assert [call["json"]["proof"] for call in gateway.calls] == [
        f"fake-cpgw-issuer-registration-{n}" for n in (1, 2, 3)
    ]
    assert no_waiting == [5, 10]


def test_issuer_keys_that_never_become_readable_fail_the_create(
    gateway, signed_in, minted, no_waiting
):
    gateway.answers[:] = [answer(503, "no keys")]

    with pytest.raises(PineconeApiInternalError, match="no keys"):
        EnvironmentProvider().create(ENVIRONMENT_PROPS)

    assert len(gateway.calls) == providers.ENVIRONMENT_ATTEMPTS
    assert no_waiting == [5, 10, 20, 30, 30, 30, 30]


@pytest.mark.parametrize(
    "status",
    # 400 is a refused proof, a malformed name, an unknown cloud or region
    [400, 403, 409, 412],
)
def test_a_refusal_is_not_retried(gateway, signed_in, minted, no_waiting, status):
    gateway.answers[:] = [answer(status, {"error": "the control plane said why"})]

    with pytest.raises(PineconeApiError, match="the control plane said why"):
        EnvironmentProvider().create(ENVIRONMENT_PROPS)

    assert len(gateway.calls) == 1
    assert no_waiting == []


def test_a_cluster_with_no_issuer_gets_no_environment(gateway, minted):
    with pytest.raises(Exception, match="no OIDC issuer URL"):
        EnvironmentProvider().create({**ENVIRONMENT_PROPS, "issuer": ""})

    assert gateway.calls == []


@pytest.mark.parametrize(
    "news",
    [
        {"kubeconfig": json.dumps({"another": "kubeconfig"})},
        {"issuer": "https://oidc.eks.us-east-2.amazonaws.com/id/ANOTHER"},
    ],
    ids=["kubeconfig", "issuer"],
)
def test_nothing_about_the_cluster_or_the_proof_replaces_the_environment(gateway, minted, news):
    provider = EnvironmentProvider()

    diff = provider.diff("env-1", ENVIRONMENT_STATE, {**ENVIRONMENT_PROPS, **news})
    updated = outs_of(provider.update("env-1", ENVIRONMENT_STATE, {**ENVIRONMENT_PROPS, **news}))

    assert not diff.replaces
    assert updated["issuer"] == ISSUER, "the issuer is set once"
    assert updated["env_name"] == NAME
    assert gateway.calls == [] and minted.audiences == []


CLOSED = {**ENVIRONMENT_PROPS, "is_public_endpoint_enabled": False}


def test_an_environment_is_not_replaced_without_the_login_that_creates_it_again(
    gateway, signed_out, minted
):
    with pytest.raises(PineconeLoginRequired):
        EnvironmentProvider().diff("env-1", ENVIRONMENT_STATE, CLOSED)

    assert gateway.calls == [] and minted.audiences == []


def test_an_environment_is_replaced_by_a_signed_in_owner(gateway, signed_in):
    assert EnvironmentProvider().diff("env-1", ENVIRONMENT_STATE, CLOSED).replaces == [
        "is_public_endpoint_enabled"
    ]
    assert signed_in == ["pc"]


def test_an_environment_of_an_earlier_installer_is_refused_and_not_replaced(gateway, signed_in):
    earlier = {k: v for k, v in ENVIRONMENT_STATE.items() if k not in ("issuer", "name")}

    with pytest.raises(Exception, match="earlier version"):
        EnvironmentProvider().diff("env-1", {**earlier, "secret": "not-a-key"}, ENVIRONMENT_PROPS)

    assert gateway.calls == []


def test_an_unchanged_environment_has_no_diff(signed_out):
    diff = EnvironmentProvider().diff("env-1", ENVIRONMENT_STATE, ENVIRONMENT_PROPS)

    assert not diff.changes and not diff.replaces


def test_the_environment_is_deleted_as_its_owner_and_never_as_the_cluster(
    gateway, signed_in, minted
):
    gateway.answers[:] = [answer(200, "")]

    EnvironmentProvider().delete("env-1", ENVIRONMENT_STATE)

    assert gateway.calls == [
        {
            "method": "DELETE",
            "url": f"{BOOTSTRAP}/environments/env-1",
            "headers": OWNER,
            "json": None,
        }
    ]
    assert minted.audiences == [], "the control plane takes no cluster token for this"


def test_a_destroy_without_a_login_stops_before_the_environment_and_says_to_sign_in(
    gateway, signed_out, minted
):
    with pytest.raises(PineconeLoginRequired, match="pc login"):
        EnvironmentProvider().delete("env-1", ENVIRONMENT_STATE)

    assert gateway.calls == []


def test_a_login_the_control_plane_refuses_for_the_delete_says_to_sign_in_again(gateway, signed_in):
    gateway.answers[:] = [answer(401, {"error": "expired"})]

    with pytest.raises(PineconeApiError, match="Run 'pc login' again"):
        EnvironmentProvider().delete("env-1", ENVIRONMENT_STATE)


def test_a_login_to_another_organization_does_not_pass_for_a_delete(
    gateway, signed_in, monkeypatch
):
    """The control plane answers success for an environment the caller's organization does
    not hold, and deletes nothing: the state would be dropped with the environment left."""
    monkeypatch.setattr(api, "signed_in_organization_id", lambda: "org-2")

    with pytest.raises(PineconeApiError, match="org-1.*org-2.*pc target"):
        EnvironmentProvider().delete("env-1", ENVIRONMENT_STATE)

    assert gateway.calls == []


def test_a_cli_that_does_not_name_its_organization_still_deletes(gateway, signed_in, monkeypatch):
    monkeypatch.setattr(api, "signed_in_organization_id", lambda: None)
    gateway.answers[:] = [answer(200, "")]

    EnvironmentProvider().delete("env-1", ENVIRONMENT_STATE)

    assert gateway.calls[0]["headers"] == OWNER


def test_an_environment_already_removed_by_hand_is_deleted(gateway, signed_in):
    gateway.answers[:] = [answer(404, {"error": "not found"})]

    delete_environment("env-1", API_URL)

    assert len(gateway.calls) == 1


# --- an environment is set up by its owner, by its id -------------------------

DATADOG_KEY = {"api_key": "fake-dd", "key_id": "k-1"}
DELEGATION = {"change_id": "c-1", "status": "PENDING", "fqdn": "f"}
AMP = {
    "pinecone_role_arn": "arn:role",
    "amp_remote_write_endpoint": "https://amp",
    "amp_region": "us-east-1",
    "deleted": True,
}
ZONE = {"subdomain": "aws-us-east-2-ab12", "nameservers": ["ns-1", "ns-2"]}
ROLE = {"workload_role_arn": "arn:workload"}

SETUP_CALLS = [
    pytest.param(DnsDelegationProvider, ZONE, DELEGATION, "dns-delegation", ZONE, ZONE, id="dns"),
    pytest.param(AmpAccessProvider, ROLE, AMP, "amp-access", ROLE, None, id="amp"),
]


@pytest.mark.parametrize("provider, props, body, route, asked, undone", SETUP_CALLS)
def test_setup_is_made_and_undone_as_the_owner_with_nothing_from_the_cluster(
    gateway, signed_in, minted, provider, props, body, route, asked, undone
):
    gateway.answers[:] = [answer(200, body)]

    created = provider().create({**SETUP_PROPS, **props})
    provider().delete(created.id, outs_of(created))

    assert [(c["url"], c["headers"], c["json"]) for c in gateway.calls] == [
        (f"{SETUP}/{route}", OWNER, asked),
        (f"{SETUP}/{route}/delete", OWNER, undone),
    ]
    assert minted.audiences == []
    assert len(signed_in) == 2, "the CLI is asked at the moment of each call"


@pytest.mark.parametrize("provider, props, body, route, asked, undone", SETUP_CALLS)
def test_what_a_delete_needs_is_kept_current_without_asking_anything(
    gateway, provider, props, body, route, asked, undone
):
    state = {**SETUP_PROPS, **props, **body}
    news = {**SETUP_PROPS, **props, "api_url": "https://other.example.test"}

    diff = provider().diff("an-id", state, news)
    updated = outs_of(provider().update("an-id", state, news))

    assert diff.changes and not diff.replaces
    assert updated["api_url"] == "https://other.example.test"
    assert not provider().diff("an-id", state, {**SETUP_PROPS, **props}).changes
    assert gateway.calls == []


def test_a_setup_call_without_a_login_sends_nothing(gateway, signed_out):
    with pytest.raises(PineconeLoginRequired, match="pc login"):
        DnsDelegationProvider().create({**SETUP_PROPS, **ZONE})

    assert gateway.calls == []


def test_the_sli_project_is_ensured_and_left_to_the_environments_deletion(gateway, signed_in):
    gateway.answers[:] = [answer(200, {"project_id": "p-1"})]
    provider = SliProjectProvider()

    created = provider.create(SETUP_PROPS)
    provider.delete("p-1", outs_of(created))

    assert created.id == "p-1"
    assert [(c["method"], c["url"], c["headers"]) for c in gateway.calls] == [
        ("POST", f"{SETUP}/sli-project", OWNER)
    ]


def test_an_sli_project_follows_its_environment_and_nothing_else():
    provider = SliProjectProvider()
    state = {**SETUP_PROPS, "project_id": "p-1"}

    assert not provider.diff("p-1", state, {**SETUP_PROPS, "api_url": "https://other"}).changes
    assert provider.diff("p-1", state, {**SETUP_PROPS, "environment_id": "env-2"}).replaces == [
        "environment_id"
    ]


@pytest.mark.parametrize("organization, error", [("org-1", "kubeconfig"), ("org-2", "pc target")])
def test_a_destroy_checks_the_login_before_it_touches_the_cluster(
    signed_in, monkeypatch, organization, error
):
    monkeypatch.setattr(api, "signed_in_organization_id", lambda: organization)

    # with the right login it goes on to need the kubeconfig, which this state lacks
    with pytest.raises(Exception, match=error):
        ClusterUninstallerProvider().delete("u", {"owner_org_id": "org-1"})


@pytest.mark.parametrize("state", [{"owner_org_id": "org-1"}, {}])
def test_a_destroy_with_no_login_stops_before_it_touches_the_cluster(signed_out, state):
    with pytest.raises(PineconeLoginRequired, match="pc login"):
        ClusterUninstallerProvider().delete("u", state)


# --- a machine the tailnet vouches for --------------------------------------


@pytest.mark.usefixtures("on_the_tailnet")
def test_a_machine_on_the_tailnet_installs_and_destroys_with_no_credential(gateway, minted):
    gateway.answers[:] = [
        answer(200, SUGGESTION),
        answer(200, ENVIRONMENT),
        answer(200, DELEGATION),
        answer(200, {}),
    ]

    EnvironmentNameProvider().create({**PLACE, "api_url": API_URL})
    created = EnvironmentProvider().create(ENVIRONMENT_PROPS)
    DnsDelegationProvider().create({**SETUP_PROPS, **ZONE})
    EnvironmentProvider().delete("env-1", outs_of(created))

    infra = f"{TAILNET_URL}/internal/cpgw/infra"
    assert [call["url"] for call in gateway.calls] == [
        f"{infra}/bootstrap/environment-names",
        f"{infra}/bootstrap/environments",
        f"{infra}/environments/env-1/dns-delegation",
        f"{infra}/bootstrap/environments/env-1",
    ]
    assert all(call["headers"] == ON_THE_TAILNET for call in gateway.calls)
    assert outs_of(created)["api_url"] == API_URL, "the cluster is told the public address"


@pytest.mark.usefixtures("on_the_tailnet")
def test_a_machine_the_tailnet_does_not_vouch_for_is_told_what_the_gateway_said(gateway):
    gateway.answers[:] = [answer(401, {"error": "no grant"})]

    with pytest.raises(PineconeApiError, match="no grant") as raised:
        suggest_environment_name(**PLACE, api_url=API_URL)

    assert "pc login" not in str(raised.value)


@pytest.mark.usefixtures("on_the_tailnet")
def test_a_destroy_on_the_tailnet_never_asks_the_cli():
    with pytest.raises(Exception, match="kubeconfig"):
        ClusterUninstallerProvider().delete("u", {"owner_org_id": "org-1"})


def test_every_token_expires_well_before_the_control_plane_stops_taking_it():
    assert cluster_token.TOKEN_EXPIRATION_SECONDS == 600
    assert cred_refresher.CLUSTER_TOKEN_SECONDS == 3600
    assert cred_refresher.CLUSTER_TOKEN_SECONDS < api.MAX_WORKLOAD_TOKEN_SECONDS == 7200


# --- stacks installed before any of this ------------------------------------


@pytest.mark.parametrize(
    "provider, state",
    [
        (DnsDelegationProvider, ZONE),
        (DatadogApiKeyProvider, DATADOG_KEY),
        (AmpAccessProvider, ROLE),
    ],
    ids=["dns", "datadog", "amp"],
)
def test_an_earlier_installers_setup_is_left_in_place_and_does_not_stop_the_destroy(
    gateway, signed_out, provider, state
):
    provider().delete("id", {**state, "api_url": API_URL, "cpgw_api_key": GATEWAY_KEY})

    assert gateway.calls == []


def test_an_earlier_installers_gateway_key_can_still_be_deleted(gateway):
    gateway.answers[:] = [answer(200, {})]
    state = {"key_id": "gk-1", "api_url": API_URL, "pinecone_api_key": API_KEY}

    CpgwApiKeyProvider().delete("gk-1", state)

    assert gateway.calls[0]["url"] == f"{BOOTSTRAP}/cpgw-api-keys/gk-1"


def test_a_gateway_key_the_control_plane_no_longer_knows_is_deleted(gateway):
    gateway.answers[:] = [answer(404, "not found")]

    CpgwApiKeyProvider().delete(
        "gk-1", {"key_id": "gk-1", "api_url": API_URL, "pinecone_api_key": API_KEY}
    )


@pytest.mark.parametrize(
    "said", [answer(200, {"deleted": True}), answer(404, "not found")], ids=["there", "gone"]
)
def test_an_earlier_installers_datadog_key_is_deleted_as_the_owner(gateway, signed_in, said):
    gateway.answers[:] = [said]

    DatadogApiKeyProvider().delete("k-1", {**SETUP_PROPS, **DATADOG_KEY})

    assert [(c["url"], c["headers"], c["json"]) for c in gateway.calls] == [
        (f"{SETUP}/datadog-credentials/delete", OWNER, {"key_id": "k-1"})
    ]


def test_a_datadog_key_that_could_not_be_deleted_stops_the_destroy(gateway, signed_in):
    gateway.answers[:] = [answer(403, "forbidden")]

    with pytest.raises(PineconeApiError):
        DatadogApiKeyProvider().delete("k-1", {**SETUP_PROPS, **DATADOG_KEY})


def test_every_name_of_the_contract_is_in_one_place():
    assert (api.BOOTSTRAP_PATH, api.INFRA_PATH) == (
        "/internal/cpgw/infra/bootstrap",
        "/internal/cpgw/infra",
    )
    assert api.ENVIRONMENT_NAMES_ROUTE == "environment-names"
    assert api.ENVIRONMENTS_ROUTE == "environments"
    assert api.WORKLOAD_TOKEN_HEADER == "x-pinecone-workload-token"
    assert api.WORKLOAD_TOKEN_AUDIENCE == "cpgw"
    assert api.ISSUER_PROOF_AUDIENCE == "cpgw-issuer-registration"
    assert api.NAME_TAKEN_OR_ISSUER_BOUND == 409
    assert api.SIGN_IN_REFUSED == 401
