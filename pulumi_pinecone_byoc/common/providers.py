"""
Pulumi Dynamic Providers for Pinecone resources.

These providers manage Pinecone control plane resources like environments,
service accounts, and API keys through the Pulumi resource lifecycle.
"""

import asyncio
import time
from collections.abc import Sequence
from typing import Any

import pulumi
from pulumi import Output
from pulumi.dynamic import (
    CreateResult,
    DiffResult,
    Resource,
    ResourceProvider,
    UpdateResult,
)

from .api import (
    ISSUER_PROOF_AUDIENCE,
    CreatedEnvironmentRefused,
    PineconeApiError,
    PineconeApiInternalError,
    create_amp_access,
    create_api_key,
    create_cpgw_api_key,
    create_datadog_api_key,
    create_dns_delegation,
    create_environment,
    create_service_account,
    delete_amp_access,
    delete_api_key,
    delete_cpgw_api_key,
    delete_datadog_api_key,
    delete_dns_delegation,
    delete_environment,
    delete_service_account,
    ensure_sli_project,
    owner_headers,
    suggest_environment_name,
    tailnet_url,
)
from .cluster_token import mint_cluster_token
from .dns_delegation import DelegationCheck
from .pinecone_cli import LOGIN_COMMAND


def _as_the_owner(props: dict[str, Any]) -> dict[str, Any]:
    """What a setup call is about."""
    return {"api_url": props["api_url"], "environment_id": props["environment_id"]}


def _what_delete_needs_changed(olds: dict[str, Any], news: dict[str, Any]) -> bool:
    return any(olds.get(prop) != news.get(prop) for prop in ("api_url", "environment_id"))


def _made_by_an_earlier_installer(props: dict[str, Any], what: str) -> bool:
    """State from before environments were set up by their owner names no environment id, so
    no call can be made for it."""
    if props.get("environment_id"):
        return False
    pulumi.log.warn(
        f"This stack's state does not say which environment the {what} is for, so it is left "
        f"in place. Ask Pinecone support to remove it."
    )
    return True


# =============================================================================
# EnvironmentName Resource
# =============================================================================


class EnvironmentNameArgs:
    def __init__(
        self,
        cloud: pulumi.Input[str],
        region: pulumi.Input[str],
        global_env: pulumi.Input[str],
        api_url: pulumi.Input[str],
    ):
        self.cloud = cloud
        self.region = region
        self.global_env = global_env
        self.api_url = api_url


class EnvironmentNameProvider(ResourceProvider):
    """Holds the name the control plane suggested for this cell. Everything the cell owns
    is named after it, so it is asked for once and never again."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        suggested = asyncio.run(
            asyncio.to_thread(
                suggest_environment_name,
                cloud=props["cloud"],
                region=props["region"],
                global_env=props["global_env"],
                api_url=props["api_url"],
            )
        )
        return CreateResult(
            suggested.name,
            {
                "cloud": props["cloud"],
                "region": props["region"],
                "global_env": props["global_env"],
                "api_url": props["api_url"],
                "env_name": suggested.name,
                "org_id": suggested.org_id,
                "org_name": suggested.org_name,
            },
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # the name spells the place it was suggested for, and the network, cluster, buckets
        # and roles are named after it: it is neither reused for another place nor replaced
        for prop in ("cloud", "region", "global_env"):
            old, new = str(_olds.get(prop, "")), str(_news.get(prop, ""))
            if prop == "cloud":
                old, new = old.lower(), new.lower()
            if old != new:
                raise Exception(
                    f"this stack's environment name {_id} was suggested for {prop} {old}, "
                    f"and the stack now asks for {prop} {new}. A cell cannot move: set "
                    f"{prop} back to {old}, or destroy this stack and install again."
                )
        return DiffResult(changes=False)

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # a suggestion reserved nothing
        return None


class EnvironmentName(Resource):
    env_name: Output[str]
    org_id: Output[str]
    org_name: Output[str]

    def __init__(
        self,
        name: str,
        args: EnvironmentNameArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            EnvironmentNameProvider(),
            name,
            {
                "env_name": None,
                "org_id": None,
                "org_name": None,
                "cloud": args.cloud,
                "region": args.region,
                "global_env": args.global_env,
                "api_url": args.api_url,
            },
            opts,
        )


# =============================================================================
# Environment Resource
# =============================================================================

ENVIRONMENT_ATTEMPTS = 8
ENVIRONMENT_MAX_DELAY_SECONDS = 30


class EnvironmentArgs:
    """Arguments for creating a Pinecone Environment."""

    def __init__(
        self,
        cloud: pulumi.Input[str],
        region: pulumi.Input[str],
        global_env: pulumi.Input[str],
        api_url: pulumi.Input[str],
        name: pulumi.Input[str],
        issuer: pulumi.Input[str],
        kubeconfig: pulumi.Input[str],
        is_public_endpoint_enabled: pulumi.Input[bool] = True,
        domain: pulumi.Input[str] | None = None,
        expected_org_id: pulumi.Input[str] | None = None,
    ):
        self.cloud = cloud
        self.region = region
        self.global_env = global_env
        self.api_url = api_url
        self.name = name
        self.issuer = issuer
        self.kubeconfig = kubeconfig
        self.is_public_endpoint_enabled = is_public_endpoint_enabled
        self.domain = domain
        self.expected_org_id = expected_org_id


def _prove_and_create_environment(props: dict[str, Any]):
    try:
        return create_environment(
            cloud=props["cloud"],
            region=props["region"],
            global_env=props["global_env"],
            api_url=props["api_url"],
            name=props["name"],
            issuer=props["issuer"],
            proof=mint_cluster_token(props["kubeconfig"], ISSUER_PROOF_AUDIENCE),
            is_public_endpoint_enabled=props.get("is_public_endpoint_enabled", True),
            domain=props.get("domain"),
            expected_org_id=props.get("expected_org_id"),
        )
    except CreatedEnvironmentRefused as refused:
        # it is in no state and holds the cluster's issuer: left behind, every later run
        # would be refused for an issuer that is already bound. the credential that
        # created it deletes it
        try:
            delete_environment(
                env_id=refused.environment_id,
                api_url=props["api_url"],
            )
        except Exception as e:
            raise PineconeApiError(
                refused.code,
                f"{refused.msg}. The environment that was created "
                f"({refused.environment_id}) could not be removed ({type(e).__name__}), "
                f"and this cluster cannot be given another until it is: ask Pinecone "
                f"support to remove it",
            ) from refused
        raise PineconeApiError(
            refused.code, f"{refused.msg}. The environment that was created has been removed."
        ) from refused


class EnvironmentProvider(ResourceProvider):
    """Creates the environment together with its cluster's OIDC issuer, which the control
    plane never changes afterwards. The proof is minted here and is never in state."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        if not props.get("issuer"):
            raise Exception(
                "the cluster reports no OIDC issuer URL, so no environment can be created "
                "for it. Enable the cluster's OIDC issuer and run pulumi up again."
            )

        for attempt in range(ENVIRONMENT_ATTEMPTS):
            try:
                # a proof per attempt: one minted for the first would expire in the wait
                environment = asyncio.run(asyncio.to_thread(_prove_and_create_environment, props))
                break
            except PineconeApiInternalError as e:
                # a create that took effect and lost its answer is answered again with the
                # environment it made, so any 5xx can be sent again
                if attempt == ENVIRONMENT_ATTEMPTS - 1:
                    raise
                delay = min(5 * 2**attempt, ENVIRONMENT_MAX_DELAY_SECONDS)
                pulumi.log.info(
                    f"The control plane did not create environment {props['name']} yet ({e}), "
                    f"retrying in {delay}s..."
                )
                time.sleep(delay)

        return CreateResult(
            environment.id,
            {
                **props,
                "env_name": environment.name,
                "org_id": environment.org_id,
                "org_name": environment.org_name,
            },
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # an environment this installer made always has its issuer. any other would be given a
        # new name here, which replaces it and everything named after it
        if not _olds.get("issuer"):
            raise Exception(
                f"environment {_olds.get('env_name') or _id} was installed by an earlier version "
                f"of pulumi-pinecone-byoc, and this version would delete it and create another. "
                f"Go back to the version it was installed with."
            )

        # a replacement deletes the environment and creates it again, both as its owner.
        # owner_headers raises without the owner's login, so a replacement that could not
        # start stops here, before the delete

        # force replace if env_name is missing (state corruption)
        if not _olds.get("env_name"):
            owner_headers()
            return DiffResult(changes=True, replaces=["env_name"], delete_before_replace=True)

        # cloud is case-insensitive, don't replace on case change
        old_cloud = _olds.get("cloud", "").lower()
        new_cloud = _news.get("cloud", "").lower()
        replaces = []
        if old_cloud != new_cloud:
            replaces.append("cloud")
        for prop in ("region", "global_env", "name", "domain"):
            if _olds.get(prop) != _news.get(prop):
                replaces.append(prop)
        if _olds.get("is_public_endpoint_enabled", True) != _news.get(
            "is_public_endpoint_enabled", True
        ):
            replaces.append("is_public_endpoint_enabled")
        # the issuer is set once, so a new one is not a change this can make. what delete
        # will need is kept current without asking the control plane anything
        kept_current = any(
            _olds.get(prop) != _news.get(prop) for prop in ("cloud", "api_url", "kubeconfig")
        )
        if replaces:
            owner_headers()
        return DiffResult(
            changes=len(replaces) > 0 or kept_current,
            replaces=replaces,
            stables=["env_name", "org_id", "org_name", "issuer"],
            delete_before_replace=True,
        )

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        return UpdateResult(
            {
                **_news,
                "issuer": _olds.get("issuer"),
                "env_name": _olds.get("env_name"),
                "org_id": _olds.get("org_id"),
                "org_name": _olds.get("org_name"),
            }
        )

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        """As the environment's owner, which the gateway asks for: whoever is signed in to
        the Pinecone CLI when the destroy runs."""
        # skip delete if we don't have the required props (state corruption)
        if not _props.get("api_url"):
            return
        if not tailnet_url():
            pulumi.log.info(
                f"Deleting environment {_props.get('env_name') or _id} as the organization "
                f"owner signed in to the Pinecone CLI ('{LOGIN_COMMAND}')."
            )
        asyncio.run(
            asyncio.to_thread(
                delete_environment,
                env_id=_id,
                api_url=_props["api_url"],
                org_id=_props.get("org_id"),
            )
        )


class Environment(Resource):
    """
    A Pinecone Environment resource.

    Creates and manages a Pinecone environment in the control plane.
    """

    id: Output[str]
    env_name: Output[str]
    org_id: Output[str]
    org_name: Output[str]
    issuer: Output[str]

    def __init__(
        self,
        name: str,
        args: EnvironmentArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        full_args = {
            "id": None,
            "env_name": None,
            "org_id": None,  # returned from api (derived from auth context)
            "org_name": None,  # returned from api (derived from auth context)
            "cloud": args.cloud,
            "region": args.region,
            "global_env": args.global_env,
            "api_url": args.api_url,
            "name": args.name,
            "issuer": args.issuer,
            "kubeconfig": pulumi.Output.secret(args.kubeconfig),
            "is_public_endpoint_enabled": args.is_public_endpoint_enabled,
            "domain": args.domain,
            "expected_org_id": args.expected_org_id,
        }
        super().__init__(
            EnvironmentProvider(),
            name,
            full_args,
            pulumi.ResourceOptions.merge(
                opts, pulumi.ResourceOptions(additional_secret_outputs=["kubeconfig"])
            ),
        )


# =============================================================================
# ServiceAccount Resource
# =============================================================================


class ServiceAccountArgs:
    """Arguments for creating a Pinecone Service Account."""

    name: pulumi.Input[str]
    api_url: pulumi.Input[str]
    secret: pulumi.Input[str]

    def __init__(
        self,
        name: pulumi.Input[str],
        api_url: pulumi.Input[str],
        secret: pulumi.Input[str],
    ):
        self.name = name
        self.api_url = api_url
        self.secret = secret


class ServiceAccountProvider(ResourceProvider):
    """Kept for stacks installed earlier: Pulumi unpickles it by import path to delete their
    service account, so it must stay importable here with a working delete."""

    """Provider for managing Pinecone service accounts."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        name, api_url, secret = (
            props["name"],
            props["api_url"],
            props["secret"],
        )
        service_account_id, client_id, client_secret = asyncio.run(
            asyncio.to_thread(
                create_service_account,
                name=name,
                api_url=api_url,
                secret=secret,
            )
        )

        return CreateResult(
            service_account_id,
            {**props, "client_id": client_id, "client_secret": client_secret},
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # force replace if client_id or client_secret is missing (state corruption)
        if not _olds.get("client_id") or not _olds.get("client_secret"):
            return DiffResult(changes=True, replaces=["client_id"], delete_before_replace=True)
        # replace if name changes
        replaces = []
        if _olds.get("name") != _news.get("name"):
            replaces.append("name")
        return DiffResult(
            changes=len(replaces) > 0,
            replaces=replaces,
            stables=["client_id", "client_secret"],
            delete_before_replace=True,
        )

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # skip delete if missing required props (state corruption)
        if not all([_props.get("api_url"), _props.get("secret")]):
            return
        asyncio.run(
            asyncio.to_thread(
                delete_service_account,
                id=_id,
                api_url=_props["api_url"],
                secret=_props["secret"],
            )
        )


class ServiceAccount(Resource):
    """
    A Pinecone Service Account resource.

    Creates and manages a service account for programmatic access to Pinecone.
    """

    id: Output[str]
    client_id: Output[str]
    client_secret: Output[str]

    def __init__(
        self,
        name: str,
        args: ServiceAccountArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        full_args = {
            "id": None,
            "client_id": None,
            "client_secret": None,
            "name": args.name,
            "api_url": args.api_url,
            "secret": args.secret,
        }
        super().__init__(
            ServiceAccountProvider(),
            name,
            full_args,
            opts,
        )


# =============================================================================
# ApiKey Resource
# =============================================================================


class ApiKeyArgs:
    org_id: pulumi.Input[str]
    project_name: pulumi.Input[str]
    key_name: pulumi.Input[str]
    api_url: pulumi.Input[str]
    auth0_domain: pulumi.Input[str]
    auth0_client_id: pulumi.Input[str]
    auth0_client_secret: pulumi.Input[str]

    def __init__(
        self,
        org_id: pulumi.Input[str],
        project_name: pulumi.Input[str],
        key_name: pulumi.Input[str],
        api_url: pulumi.Input[str],
        auth0_domain: pulumi.Input[str],
        auth0_client_id: pulumi.Input[str],
        auth0_client_secret: pulumi.Input[str],
    ):
        self.org_id = org_id
        self.project_name = project_name
        self.key_name = key_name
        self.api_url = api_url
        self.auth0_domain = auth0_domain
        self.auth0_client_id = auth0_client_id
        self.auth0_client_secret = auth0_client_secret


class ApiKeyProvider(ResourceProvider):
    """Kept for stacks installed earlier: Pulumi unpickles it by import path when it reads their
    state, so it must stay importable here."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        from .api import Auth0Config

        auth0 = Auth0Config(
            domain=props["auth0_domain"],
            client_id=props["auth0_client_id"],
            client_secret=props["auth0_client_secret"],
        )
        api_key_response = asyncio.run(
            asyncio.to_thread(
                create_api_key,
                org_id=props["org_id"],
                project_name=props["project_name"],
                key_name=props["key_name"],
                api_url=props["api_url"],
                auth0=auth0,
            )
        )

        return CreateResult(
            api_key_response.key.project_id,
            {
                **props,
                "api_key_id": api_key_response.key.id,
                "value": api_key_response.value,
                "project_id": api_key_response.key.project_id,
            },
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # force replace if value is missing (state corruption / key not recoverable)
        if not _olds.get("value"):
            return DiffResult(changes=True, replaces=["value"], delete_before_replace=True)

        # replace if project_name, key_name, or auth credentials change
        replaces = []
        if _olds.get("project_name") != _news.get("project_name"):
            replaces.append("project_name")
        if _olds.get("key_name") != _news.get("key_name"):
            replaces.append("key_name")
        if _olds.get("org_id") != _news.get("org_id"):
            replaces.append("org_id")
        # credentials change means service account was replaced - must recreate
        if _olds.get("auth0_client_id") != _news.get("auth0_client_id"):
            replaces.append("auth0_client_id")
        if _olds.get("auth0_client_secret") != _news.get("auth0_client_secret"):
            replaces.append("auth0_client_secret")
        return DiffResult(
            changes=len(replaces) > 0,
            replaces=replaces,
            stables=["value", "api_key_id", "project_id"],
            delete_before_replace=True,
        )

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        from .api import Auth0Config, PineconeApiError

        # skip delete if missing required props (state corruption)
        if not all(
            [
                _props.get("auth0_domain"),
                _props.get("auth0_client_id"),
                _props.get("auth0_client_secret"),
                _props.get("api_url"),
            ]
        ):
            return

        auth0 = Auth0Config(
            domain=_props["auth0_domain"],
            client_id=_props["auth0_client_id"],
            client_secret=_props["auth0_client_secret"],
        )
        try:
            asyncio.run(
                asyncio.to_thread(
                    delete_api_key,
                    project_id=_id,
                    api_url=_props["api_url"],
                    auth0=auth0,
                )
            )
        except PineconeApiError as e:
            if e.code == 404:
                return
            raise


class ApiKey(Resource):
    id: Output[str]
    api_key_id: Output[str]
    value: Output[str]
    project_id: Output[str]

    def __init__(
        self,
        name: str,
        args: ApiKeyArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        full_args = {
            "id": None,
            "api_key_id": None,
            "value": None,
            "project_id": None,
            "org_id": args.org_id,
            "project_name": args.project_name,
            "key_name": args.key_name,
            "api_url": args.api_url,
            "auth0_domain": args.auth0_domain,
            "auth0_client_id": args.auth0_client_id,
            "auth0_client_secret": args.auth0_client_secret,
        }
        super().__init__(
            ApiKeyProvider(),
            name,
            full_args,
            opts,
        )


class RetiredApiKeyProvider(ResourceProvider):
    """Holds the state entry of an earlier installer's `ApiKey`, whose delete removed the cell's
    whole SLI project, so Pulumi never runs that delete. The gateway adopts that project."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        return CreateResult(id_="retired", outs={})

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        return DiffResult(changes=False)

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        return UpdateResult(outs={})

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        return None


class RetiredApiKey(Resource):
    def __init__(self, name: str, opts: pulumi.ResourceOptions | None = None):
        super().__init__(RetiredApiKeyProvider(), name, {}, opts)


class DnsDelegationArgs:
    """Arguments for creating a DNS delegation."""

    subdomain: pulumi.Input[str]
    nameservers: pulumi.Input[Sequence[str]]
    api_url: pulumi.Input[str]
    environment_id: pulumi.Input[str]

    def __init__(
        self,
        subdomain: pulumi.Input[str],
        nameservers: pulumi.Input[Sequence[str]],
        api_url: pulumi.Input[str],
        environment_id: pulumi.Input[str],
    ):
        self.subdomain = subdomain
        self.nameservers = nameservers
        self.api_url = api_url
        self.environment_id = environment_id


class DnsDelegationProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        result = create_dns_delegation(
            subdomain=props["subdomain"],
            nameservers=props["nameservers"],
            **_as_the_owner(props),
        )

        return CreateResult(
            result.fqdn,
            {**props, "fqdn": result.fqdn, "change_id": result.change_id},
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # force replace if subdomain changes
        replaces = []
        if _olds.get("subdomain") != _news.get("subdomain"):
            replaces.append("subdomain")
        changes = (
            len(replaces) > 0
            or _olds.get("nameservers") != _news.get("nameservers")
            or _what_delete_needs_changed(_olds, _news)
        )
        return DiffResult(changes=changes, replaces=replaces, delete_before_replace=True)

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        if _olds.get("nameservers") == _news.get("nameservers"):
            return UpdateResult(
                {**_news, "fqdn": _olds.get("fqdn"), "change_id": _olds.get("change_id")}
            )
        # re-create delegation with new nameservers
        result = create_dns_delegation(
            subdomain=_news["subdomain"],
            nameservers=_news["nameservers"],
            **_as_the_owner(_news),
        )
        return UpdateResult({**_news, "fqdn": result.fqdn, "change_id": result.change_id})

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # skip delete if we don't have the required props (state corruption)
        if not all([_props.get("subdomain"), _props.get("nameservers"), _props.get("api_url")]):
            return
        if _made_by_an_earlier_installer(_props, "DNS delegation"):
            return
        delete_dns_delegation(
            subdomain=_props["subdomain"],
            nameservers=_props["nameservers"],
            **_as_the_owner(_props),
        )


class DnsDelegation(Resource):
    id: Output[str]
    fqdn: Output[str]
    change_id: Output[str]

    def __init__(
        self,
        name: str,
        args: DnsDelegationArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        full_args = {
            "id": None,
            "fqdn": None,
            "change_id": None,
            "subdomain": args.subdomain,
            "nameservers": args.nameservers,
            "api_url": args.api_url,
            "environment_id": args.environment_id,
        }
        super().__init__(
            DnsDelegationProvider(),
            name,
            full_args,
            opts,
        )


# =============================================================================
# DatadogApiKey Resource
# =============================================================================


class DatadogApiKeyArgs:
    """Arguments for creating a Datadog API Key via cpgw."""

    api_url: pulumi.Input[str]
    environment_id: pulumi.Input[str]

    def __init__(
        self,
        api_url: pulumi.Input[str],
        environment_id: pulumi.Input[str],
    ):
        self.api_url = api_url
        self.environment_id = environment_id


class DatadogApiKeyProvider(ResourceProvider):
    """Provider for managing Datadog API keys via cpgw."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        result = create_datadog_api_key(**_as_the_owner(props))

        return CreateResult(
            result.key_id,
            {**props, "api_key": result.api_key, "key_id": result.key_id},
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # Datadog keys are immutable: only what delete will need is kept current
        return DiffResult(
            changes=_what_delete_needs_changed(_olds, _news),
            replaces=[],
            stables=["api_key", "key_id"],
            delete_before_replace=True,
        )

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        return UpdateResult(
            {**_news, "api_key": _olds.get("api_key"), "key_id": _olds.get("key_id")}
        )

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # skip delete if we don't have the required props (state corruption)
        if not all([_props.get("key_id"), _props.get("api_url")]):
            return
        if _made_by_an_earlier_installer(_props, "Datadog API key"):
            return
        delete_datadog_api_key(key_id=_props["key_id"], **_as_the_owner(_props))


class DatadogApiKey(Resource):
    """
    A Datadog API Key resource managed via cpgw.

    Creates a per-environment Datadog API key for sending metrics and traces.
    """

    id: Output[str]
    api_key: Output[str]
    key_id: Output[str]

    def __init__(
        self,
        name: str,
        args: DatadogApiKeyArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        full_args = {
            "id": None,
            "api_key": None,
            "key_id": None,
            "api_url": args.api_url,
            "environment_id": args.environment_id,
        }
        super().__init__(
            DatadogApiKeyProvider(),
            name,
            full_args,
            opts,
        )


# =============================================================================
# AmpAccess Resource
# =============================================================================


class AmpAccessArgs:
    """Arguments for creating AMP access for a BYOC environment."""

    workload_role_arn: pulumi.Input[str]
    api_url: pulumi.Input[str]
    environment_id: pulumi.Input[str]

    def __init__(
        self,
        workload_role_arn: pulumi.Input[str],
        api_url: pulumi.Input[str],
        environment_id: pulumi.Input[str],
    ):
        self.workload_role_arn = workload_role_arn
        self.api_url = api_url
        self.environment_id = environment_id


class AmpAccessProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        # retry with exponential backoff for IAM eventual consistency
        # (cross-account principal validation can fail if the role was just created)
        max_retries = 5
        last_error = None

        for attempt in range(max_retries):
            if attempt > 0:
                delay = 2**attempt  # 2s, 4s, 8s, 16s
                time.sleep(delay)

            try:
                result = create_amp_access(
                    workload_role_arn=props["workload_role_arn"], **_as_the_owner(props)
                )

                return CreateResult(
                    props["workload_role_arn"],
                    {
                        **props,
                        "pinecone_role_arn": result.pinecone_role_arn,
                        "amp_remote_write_endpoint": result.amp_remote_write_endpoint,
                        "amp_region": result.amp_region,
                    },
                )
            except PineconeApiInternalError as e:
                last_error = e
                continue

        raise last_error or Exception("AmpAccess creation failed after retries")

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        changes = _olds.get("workload_role_arn") != _news.get(
            "workload_role_arn"
        ) or _what_delete_needs_changed(_olds, _news)
        return DiffResult(
            changes=changes,
            replaces=[],
            stables=["pinecone_role_arn", "amp_remote_write_endpoint", "amp_region"],
            delete_before_replace=True,
        )

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        if _olds.get("workload_role_arn") == _news.get("workload_role_arn"):
            return UpdateResult(
                {
                    **_news,
                    **{
                        prop: _olds.get(prop)
                        for prop in ("pinecone_role_arn", "amp_remote_write_endpoint", "amp_region")
                    },
                }
            )
        # retry with exponential backoff for IAM eventual consistency
        max_retries = 5
        last_error = None

        for attempt in range(max_retries):
            if attempt > 0:
                delay = 2**attempt
                time.sleep(delay)

            try:
                result = create_amp_access(
                    workload_role_arn=_news["workload_role_arn"], **_as_the_owner(_news)
                )
                return UpdateResult(
                    {
                        **_news,
                        "pinecone_role_arn": result.pinecone_role_arn,
                        "amp_remote_write_endpoint": result.amp_remote_write_endpoint,
                        "amp_region": result.amp_region,
                    }
                )
            except PineconeApiInternalError as e:
                last_error = e
                continue

        raise last_error or Exception("AmpAccess update failed after retries")

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        if not _props.get("api_url"):
            return
        if _made_by_an_earlier_installer(_props, "metrics access"):
            return
        delete_amp_access(**_as_the_owner(_props))


class AmpAccess(Resource):
    id: Output[str]
    pinecone_role_arn: Output[str]
    amp_remote_write_endpoint: Output[str]
    amp_region: Output[str]

    def __init__(
        self,
        name: str,
        args: AmpAccessArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        full_args = {
            "id": None,
            "pinecone_role_arn": None,
            "amp_remote_write_endpoint": None,
            "amp_region": None,
            "workload_role_arn": args.workload_role_arn,
            "api_url": args.api_url,
            "environment_id": args.environment_id,
        }
        super().__init__(
            AmpAccessProvider(),
            name,
            full_args,
            opts,
        )


# =============================================================================
# SliProject Resource
# =============================================================================


class SliProjectArgs:
    def __init__(
        self,
        api_url: pulumi.Input[str],
        environment_id: pulumi.Input[str],
    ):
        self.api_url = api_url
        self.environment_id = environment_id


class SliProjectProvider(ResourceProvider):
    """The project the cell's health checks work in. The control plane removes it with the
    environment, so there is nothing to delete here."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        project = ensure_sli_project(**_as_the_owner(props))
        return CreateResult(project.project_id, {**props, "project_id": project.project_id})

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        replaces = (
            ["environment_id"] if _olds.get("environment_id") != _news.get("environment_id") else []
        )
        return DiffResult(changes=bool(replaces), replaces=replaces, stables=["project_id"])

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        return None


class SliProject(Resource):
    project_id: Output[str]

    def __init__(
        self,
        name: str,
        args: SliProjectArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            SliProjectProvider(),
            name,
            {
                "project_id": None,
                "api_url": args.api_url,
                "environment_id": args.environment_id,
            },
            opts,
        )


# =============================================================================
# CpgwApiKey Resource
# =============================================================================


class CpgwApiKeyArgs:
    environment: pulumi.Input[str]
    api_url: pulumi.Input[str]
    pinecone_api_key: pulumi.Input[str]

    def __init__(
        self,
        environment: pulumi.Input[str],
        api_url: pulumi.Input[str],
        pinecone_api_key: pulumi.Input[str],
    ):
        self.environment = environment
        self.api_url = api_url
        self.pinecone_api_key = pinecone_api_key


class CpgwApiKeyProvider(ResourceProvider):
    """Kept for stacks installed earlier: Pulumi unpickles it by import path to delete their
    gateway key, so it must stay importable here with a working delete. Nothing creates one."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        result = asyncio.run(
            asyncio.to_thread(
                create_cpgw_api_key,
                environment=props["environment"],
                api_url=props["api_url"],
                pinecone_api_key=props["pinecone_api_key"],
            )
        )

        return CreateResult(
            result.id,
            {**props, "key_id": result.id, "key": result.key},
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        replaces = []
        if _olds.get("environment") != _news.get("environment"):
            replaces.append("environment")
        return DiffResult(
            changes=len(replaces) > 0,
            replaces=replaces,
            stables=["key_id", "key"],
            delete_before_replace=True,
        )

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        if not all([_props.get("key_id"), _props.get("api_url"), _props.get("pinecone_api_key")]):
            return
        asyncio.run(
            asyncio.to_thread(
                delete_cpgw_api_key,
                key_id=_props["key_id"],
                api_url=_props["api_url"],
                pinecone_api_key=_props["pinecone_api_key"],
            )
        )


class CpgwApiKey(Resource):
    id: Output[str]
    key_id: Output[str]
    key: Output[str]

    def __init__(
        self,
        name: str,
        args: CpgwApiKeyArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        full_args = {
            "id": None,
            "key_id": None,
            "key": None,
            "environment": args.environment,
            "api_url": args.api_url,
            "pinecone_api_key": args.pinecone_api_key,
        }
        super().__init__(
            CpgwApiKeyProvider(),
            name,
            full_args,
            opts,
        )


class DelegationAttemptArgs:
    def __init__(self, fqdn: pulumi.Input[str]):
        self.fqdn = fqdn


class DelegationAttemptProvider(ResourceProvider):
    """Counts the ups that have asked for a delegation, so the first one need not wait.

    The wait itself cannot tell a first up from a later one: its create raises, so it
    is never written to state and the next up starts with no memory of it. This
    succeeds, so it is.
    """

    def create(self, props: dict[str, Any]) -> CreateResult:
        return CreateResult(id_=props["fqdn"], outs={**props, "attempts": 1})

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        return DiffResult(changes=True)

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        return UpdateResult(outs={**_news, "attempts": int(_olds.get("attempts") or 1) + 1})

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        return None


class DelegationAttempt(Resource):
    attempts: Output[int]

    def __init__(
        self,
        name: str,
        args: DelegationAttemptArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            DelegationAttemptProvider(),
            name,
            {"attempts": None, "fqdn": args.fqdn},
            opts,
        )


class DelegatedZoneArgs:
    def __init__(
        self,
        fqdn: pulumi.Input[str],
        domain: pulumi.Input[str],
        nameservers: pulumi.Input[Sequence[str]],
        wait_seconds: pulumi.Input[int] = 0,
    ):
        self.fqdn = fqdn
        self.domain = domain
        self.nameservers = nameservers
        self.wait_seconds = wait_seconds


class DelegatedZoneProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        fqdn, wanted = props["fqdn"], {n.rstrip(".").lower() for n in props["nameservers"]}
        deadline = time.time() + int(props.get("wait_seconds") or 0)

        check = DelegationCheck(fqdn, DelegationCheck.public_resolver())
        records = "\n".join(f"    {fqdn}.  NS  {n}." for n in sorted(wanted))
        told = None
        while True:
            zone = check.zone_of(props["domain"])
            served_by, above = check.nameservers(zone)
            if served_by is not None and wanted <= served_by:
                return CreateResult(id_=fqdn, outs={**props, "nameservers_seen": sorted(served_by)})
            rel = fqdn.rstrip(".").lower().removesuffix(f".{zone}")
            if served_by is None:
                message = (
                    f"No nameserver of `{zone}` gave a usable answer from here (unreachable, "
                    f"refusing or broken); the delegation of `{fqdn}` cannot be verified."
                )
            else:
                message = (
                    f"In the `{zone}` zone, create an NS record named `{rel}` "
                    f"with these values:\n\n{records}\n\n"
                )
                if above is not None:
                    owner, nameservers = above
                    message += (
                        f"`{zone}` delegates `{owner}` to {sorted(nameservers)}; records below "
                        f"it are hidden. "
                    )
                    if nameservers & wanted:
                        message += (
                            f"Remove that NS record from `{zone}`; it was meant for this cell."
                        )
                    else:
                        message += (
                            f"A separate `{owner}` zone is not supported: the cell's NS record "
                            f"must be in the `{zone}` zone."
                        )
                else:
                    message += (
                        f"`{zone}`'s nameservers currently say "
                        f"{sorted(served_by) or 'nothing'} serves it."
                    )
            if time.time() >= deadline:
                break
            if message != told:
                pulumi.log.info(message)
                told = message
            time.sleep(30)

        raise Exception(
            f"{fqdn} is not delegated to this cell's zone, so its certificates cannot be "
            f"issued and the deploy would fail an hour from now.\n\n{message}\n\n"
            f"Then run pulumi up again."
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        return DiffResult(changes=_olds.get("fqdn") != _news.get("fqdn"), replaces=["fqdn"])

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        return None


class DelegatedZone(Resource):
    nameservers_seen: Output[list]

    def __init__(
        self,
        name: str,
        args: DelegatedZoneArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            DelegatedZoneProvider(),
            name,
            {
                "nameservers_seen": None,
                "fqdn": args.fqdn,
                "domain": args.domain,
                "nameservers": args.nameservers,
                "wait_seconds": args.wait_seconds,
            },
            opts,
        )
