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
)
from .dns_delegation import DelegationCheck

# =============================================================================
# Environment Resource
# =============================================================================


class EnvironmentArgs:
    """Arguments for creating a Pinecone Environment."""

    cloud: pulumi.Input[str]
    region: pulumi.Input[str]
    global_env: pulumi.Input[str]
    api_url: pulumi.Input[str]
    secret: pulumi.Input[str]
    is_public_endpoint_enabled: pulumi.Input[bool]

    def __init__(
        self,
        cloud: pulumi.Input[str],
        region: pulumi.Input[str],
        global_env: pulumi.Input[str],
        api_url: pulumi.Input[str],
        secret: pulumi.Input[str],
        is_public_endpoint_enabled: pulumi.Input[bool] = True,
        domain: pulumi.Input[str] | None = None,
    ):
        self.cloud = cloud
        self.region = region
        self.global_env = global_env
        self.api_url = api_url
        self.secret = secret
        self.is_public_endpoint_enabled = is_public_endpoint_enabled
        self.domain = domain


class EnvironmentProvider(ResourceProvider):
    """Provider for managing Pinecone environments."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        cloud, region, global_env, api_url, secret = (
            props["cloud"],
            props["region"],
            props["global_env"],
            props["api_url"],
            props["secret"],
        )
        is_public_endpoint_enabled = props.get("is_public_endpoint_enabled", True)
        domain = props.get("domain")
        environment = asyncio.run(
            asyncio.to_thread(
                create_environment,
                cloud=cloud,
                region=region,
                global_env=global_env,
                api_url=api_url,
                secret=secret,
                is_public_endpoint_enabled=is_public_endpoint_enabled,
                domain=domain,
            )
        )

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
        # force replace if env_name is missing (state corruption)
        if not _olds.get("env_name"):
            return DiffResult(changes=True, replaces=["env_name"], delete_before_replace=True)

        # cloud is case-insensitive, don't replace on case change
        old_cloud = _olds.get("cloud", "").lower()
        new_cloud = _news.get("cloud", "").lower()
        replaces = []
        if old_cloud != new_cloud:
            replaces.append("cloud")
        if _olds.get("region") != _news.get("region"):
            replaces.append("region")
        if _olds.get("global_env") != _news.get("global_env"):
            replaces.append("global_env")
        if _olds.get("is_public_endpoint_enabled", True) != _news.get(
            "is_public_endpoint_enabled", True
        ):
            replaces.append("is_public_endpoint_enabled")
        if _olds.get("domain") != _news.get("domain"):
            replaces.append("domain")
        return DiffResult(
            changes=len(replaces) > 0 or _olds.get("cloud") != _news.get("cloud"),
            replaces=replaces,
            stables=["env_name", "org_id", "org_name"],
            delete_before_replace=True,
        )

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        # env_name, org_id, org_name are stable, carry them forward
        return UpdateResult(
            {
                **_news,
                "env_name": _olds.get("env_name"),
                "org_id": _olds.get("org_id"),
                "org_name": _olds.get("org_name"),
            }
        )

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # skip delete if we don't have the required props (state corruption)
        if not all([_props.get("api_url"), _props.get("secret")]):
            return
        asyncio.run(
            asyncio.to_thread(
                delete_environment,
                env_id=_id,
                api_url=_props["api_url"],
                secret=_props["secret"],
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
            "secret": args.secret,
            "is_public_endpoint_enabled": args.is_public_endpoint_enabled,
            "domain": args.domain,
        }
        super().__init__(
            EnvironmentProvider(),
            name,
            full_args,
            opts,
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
    cpgw_api_key: pulumi.Input[str]

    def __init__(
        self,
        subdomain: pulumi.Input[str],
        nameservers: pulumi.Input[Sequence[str]],
        api_url: pulumi.Input[str],
        cpgw_api_key: pulumi.Input[str],
    ):
        self.subdomain = subdomain
        self.nameservers = nameservers
        self.api_url = api_url
        self.cpgw_api_key = cpgw_api_key


class DnsDelegationProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        result = asyncio.run(
            asyncio.to_thread(
                create_dns_delegation,
                subdomain=props["subdomain"],
                nameservers=props["nameservers"],
                api_url=props["api_url"],
                cpgw_api_key=props["cpgw_api_key"],
            )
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
        changes = len(replaces) > 0 or _olds.get("nameservers") != _news.get("nameservers")
        return DiffResult(changes=changes, replaces=replaces, delete_before_replace=True)

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        # re-create delegation with new nameservers
        result = asyncio.run(
            asyncio.to_thread(
                create_dns_delegation,
                subdomain=_news["subdomain"],
                nameservers=_news["nameservers"],
                api_url=_news["api_url"],
                cpgw_api_key=_news["cpgw_api_key"],
            )
        )
        return UpdateResult({**_news, "fqdn": result.fqdn, "change_id": result.change_id})

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # skip delete if we don't have the required props (state corruption)
        if not all(
            [
                _props.get("subdomain"),
                _props.get("nameservers"),
                _props.get("api_url"),
                _props.get("cpgw_api_key"),
            ]
        ):
            return
        asyncio.run(
            asyncio.to_thread(
                delete_dns_delegation,
                subdomain=_props["subdomain"],
                nameservers=_props["nameservers"],
                api_url=_props["api_url"],
                cpgw_api_key=_props["cpgw_api_key"],
            )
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
            "cpgw_api_key": args.cpgw_api_key,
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
    cpgw_api_key: pulumi.Input[str]

    def __init__(
        self,
        api_url: pulumi.Input[str],
        cpgw_api_key: pulumi.Input[str],
    ):
        self.api_url = api_url
        self.cpgw_api_key = cpgw_api_key


class DatadogApiKeyProvider(ResourceProvider):
    """Provider for managing Datadog API keys via cpgw."""

    def create(self, props: dict[str, Any]) -> CreateResult:
        result = asyncio.run(
            asyncio.to_thread(
                create_datadog_api_key,
                api_url=props["api_url"],
                cpgw_api_key=props["cpgw_api_key"],
            )
        )

        return CreateResult(
            result.key_id,
            {**props, "api_key": result.api_key, "key_id": result.key_id},
        )

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # Datadog keys are immutable - no changes supported
        return DiffResult(
            changes=False,
            replaces=[],
            stables=["api_key", "key_id"],
            delete_before_replace=True,
        )

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # skip delete if we don't have the required props (state corruption)
        if not all([_props.get("key_id"), _props.get("api_url"), _props.get("cpgw_api_key")]):
            return
        asyncio.run(
            asyncio.to_thread(
                delete_datadog_api_key,
                key_id=_props["key_id"],
                api_url=_props["api_url"],
                cpgw_api_key=_props["cpgw_api_key"],
            )
        )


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
            "cpgw_api_key": args.cpgw_api_key,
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
    cpgw_api_key: pulumi.Input[str]

    def __init__(
        self,
        workload_role_arn: pulumi.Input[str],
        api_url: pulumi.Input[str],
        cpgw_api_key: pulumi.Input[str],
    ):
        self.workload_role_arn = workload_role_arn
        self.api_url = api_url
        self.cpgw_api_key = cpgw_api_key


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
                result = asyncio.run(
                    asyncio.to_thread(
                        create_amp_access,
                        workload_role_arn=props["workload_role_arn"],
                        api_url=props["api_url"],
                        cpgw_api_key=props["cpgw_api_key"],
                    )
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
        # Replace if workload_role_arn changes
        changes = _olds.get("workload_role_arn") != _news.get("workload_role_arn")
        return DiffResult(
            changes=changes,
            replaces=[],
            stables=["pinecone_role_arn", "amp_remote_write_endpoint", "amp_region"],
            delete_before_replace=True,
        )

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        # retry with exponential backoff for IAM eventual consistency
        max_retries = 5
        last_error = None

        for attempt in range(max_retries):
            if attempt > 0:
                delay = 2**attempt
                time.sleep(delay)

            try:
                result = asyncio.run(
                    asyncio.to_thread(
                        create_amp_access,
                        workload_role_arn=_news["workload_role_arn"],
                        api_url=_news["api_url"],
                        cpgw_api_key=_news["cpgw_api_key"],
                    )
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
        if not all([_props.get("api_url"), _props.get("cpgw_api_key")]):
            return
        asyncio.run(
            asyncio.to_thread(
                delete_amp_access,
                api_url=_props["api_url"],
                cpgw_api_key=_props["cpgw_api_key"],
            )
        )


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
            "cpgw_api_key": args.cpgw_api_key,
        }
        super().__init__(
            AmpAccessProvider(),
            name,
            full_args,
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
