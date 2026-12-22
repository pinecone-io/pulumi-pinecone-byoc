import contextlib
import json
import os
import time
from dataclasses import dataclass

import pulumi
import requests
from pydantic import BaseModel

from .pinecone_cli import LOGIN_COMMAND, TARGET_COMMAND, access_token, signed_in_organization_id

# The gateway contract: every path, header, audience and status the installer and the
# cell depend on. Change the contract here and nowhere else.
INFRA_PATH = "/internal/cpgw/infra"
BOOTSTRAP_PATH = f"{INFRA_PATH}/bootstrap"
ENVIRONMENT_NAMES_ROUTE = "environment-names"
ENVIRONMENTS_ROUTE = "environments"
DNS_DELEGATION_ROUTE = "dns-delegation"
DATADOG_CREDENTIALS_ROUTE = "datadog-credentials"
AMP_ACCESS_ROUTE = "amp-access"
SLI_PROJECT_ROUTE = "sli-project"
REGISTRY_TOKEN_ROUTE = "cr-token"

TAILNET_URL_VARIABLE = "PINECONE_TAILNET_URL"

API_KEY_HEADER = "Api-Key"
OWNER_TOKEN_HEADER = "Authorization"
OWNER_TOKEN_SCHEME = "Bearer"
WORKLOAD_TOKEN_HEADER = "x-pinecone-workload-token"

WORKLOAD_TOKEN_AUDIENCE = "cpgw"
ISSUER_PROOF_AUDIENCE = "cpgw-issuer-registration"

NAME_TAKEN_OR_ISSUER_BOUND = 409
# a 403 is not this: it names a missing owner role, a plan or a closed route, in its own words
SIGN_IN_REFUSED = 401

# the gateway refuses a cluster token minted to live longer than this
MAX_WORKLOAD_TOKEN_SECONDS = 2 * 60 * 60


class PineconeApiError(Exception):
    code: int
    msg: str

    def __init__(self, code: int, msg: str):
        self.code = code
        self.msg = msg

    def __str__(self):
        return f"PineconeApiError: {self.msg}"


class PineconeApiInternalError(Exception):
    def __init__(self, msg: str, code: int | None = None):
        super().__init__(msg)
        self.code = code


class CreatedEnvironmentRefused(PineconeApiError):
    """The control plane created an environment this cell cannot use. It holds the
    cluster's issuer until it is deleted."""

    def __init__(self, environment_id: str, msg: str):
        super().__init__(500, msg)
        self.environment_id = environment_id


class SuggestedEnvironmentName(BaseModel):
    name: str
    org_id: str
    org_name: str


class CreateEnvironmentResponse(BaseModel):
    id: str
    name: str
    org_id: str
    org_name: str
    domain: str | None = None


class CreateServiceAccountResponse(BaseModel):
    id: str
    client_id: str
    client_secret: str


class ApiKey(BaseModel):
    id: str
    project_id: str


class CreateApiKeyResponse(BaseModel):
    key: ApiKey
    value: str


class CreateProjectResponse(BaseModel):
    id: str


@dataclass
class Auth0Config:
    domain: str
    client_id: str
    client_secret: str


def get_access_token(api_url: str, auth0: Auth0Config) -> str:
    url = f"{auth0.domain}/oauth/token"
    headers = {
        "Content-Type": "application/json",
        "cache-control": "no-cache",
    }
    data = {
        "client_id": auth0.client_id,
        "client_secret": auth0.client_secret,
        "audience": api_url + "/",
        "grant_type": "client_credentials",
    }
    response = requests.post(url, headers=headers, json=data)
    response.raise_for_status()
    return response.json().get("access_token")


def management_plane_url(api_url: str) -> str:
    return f"{api_url}/management"


def management_plane_headers(jwt: str) -> dict:
    return {
        "Authorization": f"Bearer {jwt}",
        "Content-Type": "application/json",
        "X-Pinecone-Api-Version": "unstable",
    }


def cpgw_infra_url(api_url: str) -> str:
    return f"{api_url}{INFRA_PATH}"


def cpgw_bootstrap_url(api_url: str) -> str:
    return f"{api_url}{BOOTSTRAP_PATH}"


def cpgw_headers(pulumi_sa_secret) -> dict:
    return {
        API_KEY_HEADER: pulumi_sa_secret,
        "Content-Type": "application/json",
    }


def tailnet_url() -> str | None:
    """Where a machine on Pinecone's tailnet sets environments up. The tailnet says which
    organization it acts for, so nothing it sends is a credential."""
    return os.environ.get(TAILNET_URL_VARIABLE) or None


def owner_headers() -> dict:
    """Who may create, set up or delete an environment: the org owner signed in to the
    Pinecone CLI, or a machine the tailnet vouches for. The CLI is asked on every call, so
    its 30-minute token is never held across an hour of cluster creation."""
    headers = {"Content-Type": "application/json"}
    if not tailnet_url():
        headers[OWNER_TOKEN_HEADER] = f"{OWNER_TOKEN_SCHEME} {access_token()}"
    return headers


def _owner_request(method: str, api_url: str, path: str, body: dict | None = None, **kwargs):
    url = f"{tailnet_url() or api_url}{path}"
    try:
        return request(method, url, headers=owner_headers(), body=body, **kwargs)
    except PineconeApiError as e:
        if e.code == SIGN_IN_REFUSED and not tailnet_url():
            raise PineconeApiError(
                e.code,
                f"{e.msg}. The Pinecone CLI's login was refused. Run '{LOGIN_COMMAND}' "
                f"again as an owner of the organization, select it with '{TARGET_COMMAND}', "
                f"and retry.",
            ) from e
        raise


def require_owner_of(org_id: str) -> None:
    """Fails unless the Pinecone CLI is signed in, and to `org_id` when it says to which.
    A machine on the tailnet has no CLI, and acts for one organization that never changes."""
    if tailnet_url():
        return
    access_token()
    signed_in_to = signed_in_organization_id()
    if signed_in_to and signed_in_to != org_id:
        raise PineconeApiError(
            403,
            f"this environment belongs to organization {org_id}, and the Pinecone CLI is "
            f"signed in to organization {signed_in_to}. Select the environment's "
            f"organization with '{TARGET_COMMAND}' and run again.",
        )


def request(
    method: str,
    url: str,
    headers: dict | None = None,
    body: dict | None = None,
    max_retries: int = 3,
    base_delay: float = 2.0,
):
    last_error = None
    for attempt in range(max_retries + 1):
        response = requests.request(
            method=method,
            url=url,
            headers=headers or {},
            json=body,
        )

        try:
            message = response.json()
        except json.JSONDecodeError:
            message = response.text

        if response.ok:
            return message

        error_msg = f"{response.status_code}: {message}"

        # retry on 5xx errors
        if 500 <= response.status_code < 600:
            last_error = PineconeApiInternalError(error_msg, response.status_code)
            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                pulumi.log.warn(f"request failed ({error_msg}), retrying in {delay}s...")
                time.sleep(delay)
                continue
            raise last_error
        else:
            raise PineconeApiError(response.status_code, error_msg)

    if last_error:
        raise last_error


def suggest_environment_name(
    cloud: str,
    region: str,
    global_env: str,
    api_url: str,
) -> SuggestedEnvironmentName:
    resp = _owner_request(
        "POST",
        api_url,
        f"{BOOTSTRAP_PATH}/{ENVIRONMENT_NAMES_ROUTE}",
        {"cloud": cloud, "region": region, "global_env": global_env},
    )

    try:
        return SuggestedEnvironmentName.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e


def create_environment(
    cloud: str,
    region: str,
    global_env: str,
    api_url: str,
    name: str,
    issuer: str,
    proof: str,
    is_public_endpoint_enabled: bool = True,
    domain: str | None = None,
    expected_org_id: str | None = None,
) -> CreateEnvironmentResponse:
    body = {
        "cloud": cloud,
        "region": region,
        "global_env": global_env,
        "is_public_endpoint_enabled": is_public_endpoint_enabled,
        "name": name,
        "issuer": issuer,
        "proof": proof,
    }
    if domain is not None:
        body["domain"] = domain
    try:
        # never sent twice from here: the proof would expire in the wait
        resp = _owner_request(
            "POST",
            api_url,
            f"{BOOTSTRAP_PATH}/{ENVIRONMENTS_ROUTE}",
            body,
            max_retries=0,
        )
    except PineconeApiError as e:
        if e.code == NAME_TAKEN_OR_ISSUER_BOUND:
            raise PineconeApiError(
                e.code,
                f"{e.msg}. Either the name {name} was taken since it was suggested, or "
                f"this cluster already belongs to an environment that an earlier run "
                f"created without recording it. Ask Pinecone support to remove that "
                f"environment, or destroy this stack and install again for a new name.",
            ) from e
        raise

    try:
        environment = CreateEnvironmentResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e

    if expected_org_id is not None and environment.org_id != expected_org_id:
        raise CreatedEnvironmentRefused(
            environment.id,
            f"the name {name} was suggested for organization {expected_org_id}, and the "
            f"environment was created in organization {environment.org_name} "
            f"({environment.org_id}): the credential in use changed since this stack was "
            f"first run. Everything this cell owns is named after the first organization. "
            f"Sign in to it again ('{LOGIN_COMMAND}', then '{TARGET_COMMAND}') and run "
            f"again, or destroy this stack and install again",
        )

    if environment.name != name:
        raise CreatedEnvironmentRefused(
            environment.id,
            f"control plane created environment {environment.name!r}, expected {name!r}: "
            f"everything this cell owns is already named after {name!r}",
        )

    if domain is not None:
        if not isinstance(resp, dict) or "domain" not in resp:
            raise CreatedEnvironmentRefused(
                environment.id,
                f"this control plane does not record a domain, so it would advertise hosts "
                f"under pinecone.io while the cell answers on {domain}. Every client asking "
                f"it where an index lives would be sent to a name nothing serves. Point "
                f"api-url at a control plane that records one",
            )
        elif environment.domain != domain:
            raise CreatedEnvironmentRefused(
                environment.id,
                f"control plane recorded domain {environment.domain!r}, expected {domain!r}",
            )

    return environment


def delete_environment(
    env_id: str,
    api_url: str,
    org_id: str | None = None,
):
    """Deleted as its owner: the gateway takes no cluster token here. `org_id` is the
    organization the environment belongs to, when the caller knows it."""
    if org_id:
        # the gateway answers success for an environment the login's organization does
        # not hold, and deletes nothing
        require_owner_of(org_id)
    try:
        _owner_request(
            "DELETE",
            api_url,
            f"{BOOTSTRAP_PATH}/{ENVIRONMENTS_ROUTE}/{env_id}",
        )
    except PineconeApiError as e:
        if e.code != 404:
            raise


def create_service_account(
    name: str,
    api_url: str,
    secret: str,
) -> tuple[str, str, str]:
    try:
        resp = request(
            "POST",
            f"{cpgw_infra_url(api_url)}/service-accounts",
            headers=cpgw_headers(secret),
            body={
                "name": name,
            },
        )

        service_account = CreateServiceAccountResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiInternalError(f"invalid response: {e}") from e

    return service_account.id, service_account.client_id, service_account.client_secret


def delete_service_account(
    id: str,
    api_url: str,
    secret: str,
):
    try:
        request(
            "DELETE",
            f"{cpgw_infra_url(api_url)}/service-accounts/{id}",
            headers=cpgw_headers(secret),
        )
    except Exception as e:
        raise PineconeApiInternalError(f"failed to delete service account: {e}") from e


def create_api_key(
    org_id: str,
    project_name: str,
    key_name: str,
    api_url: str,
    auth0: Auth0Config,
) -> CreateApiKeyResponse:
    resp = request(
        "POST",
        f"{management_plane_url(api_url)}/organizations/{org_id}/projects",
        headers=management_plane_headers(get_access_token(api_url, auth0)),
        body={
            "name": project_name,
        },
    )

    try:
        project = CreateProjectResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiInternalError(f"invalid response: {e}") from e

    # if this fails, clean up the project to avoid orphans
    try:
        resp = request(
            "POST",
            f"{management_plane_url(api_url)}/projects/{project.id}/api-keys",
            headers=management_plane_headers(get_access_token(api_url, auth0)),
            body={"name": key_name, "roles": ["ProjectEditor"]},
        )
        api_key = CreateApiKeyResponse.model_validate(resp)
    except Exception as e:
        with contextlib.suppress(Exception):
            request(
                "DELETE",
                f"{management_plane_url(api_url)}/projects/{project.id}",
                headers=management_plane_headers(get_access_token(api_url, auth0)),
            )
        raise PineconeApiInternalError(f"failed to create api key: {e}") from e

    return api_key


def delete_api_key(
    project_id: str,
    api_url: str,
    auth0: Auth0Config,
):
    request(
        "DELETE",
        f"{management_plane_url(api_url)}/projects/{project_id}",
        headers=management_plane_headers(get_access_token(api_url, auth0)),
    )


class CreateCpgwApiKeyResponse(BaseModel):
    id: str
    environment: str
    key: str


def create_cpgw_api_key(
    environment: str,
    api_url: str,
    pinecone_api_key: str,
) -> CreateCpgwApiKeyResponse:
    body = {
        "environment": environment,
    }
    resp = request(
        "POST",
        f"{cpgw_bootstrap_url(api_url)}/cpgw-api-keys",
        headers=cpgw_headers(pinecone_api_key),
        body=body,
    )

    try:
        result = CreateCpgwApiKeyResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e

    return result


def delete_cpgw_api_key(
    key_id: str,
    api_url: str,
    pinecone_api_key: str,
):
    try:
        request(
            "DELETE",
            f"{cpgw_bootstrap_url(api_url)}/cpgw-api-keys/{key_id}",
            headers=cpgw_headers(pinecone_api_key),
        )
    except PineconeApiError as e:
        if e.code != 404:
            raise


def _setup_request(
    route: str,
    api_url: str,
    environment_id: str,
    body: dict | None = None,
):
    return _owner_request(
        "POST",
        api_url,
        f"{INFRA_PATH}/{ENVIRONMENTS_ROUTE}/{environment_id}/{route}",
        body,
    )


class EnsuredSliProject(BaseModel):
    project_id: str


def ensure_sli_project(api_url: str, environment_id: str) -> EnsuredSliProject:
    """Repeatable: an environment that has its SLI project answers with it."""
    resp = _setup_request(SLI_PROJECT_ROUTE, api_url, environment_id)
    try:
        return EnsuredSliProject.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e


class CreateDnsDelegationResponse(BaseModel):
    change_id: str
    status: str
    fqdn: str


class DeleteDnsDelegationResponse(BaseModel):
    change_id: str
    status: str


def create_dns_delegation(
    subdomain: str,
    nameservers: list[str],
    api_url: str,
    environment_id: str,
) -> CreateDnsDelegationResponse:
    body = {
        "subdomain": subdomain,
        "nameservers": nameservers,
    }
    resp = _setup_request(DNS_DELEGATION_ROUTE, api_url, environment_id, body)

    try:
        result = CreateDnsDelegationResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e

    return result


def delete_dns_delegation(
    subdomain: str,
    nameservers: list[str],
    api_url: str,
    environment_id: str,
) -> DeleteDnsDelegationResponse:
    body = {
        "subdomain": subdomain,
        "nameservers": nameservers,
    }
    resp = _setup_request(f"{DNS_DELEGATION_ROUTE}/delete", api_url, environment_id, body)

    try:
        result = DeleteDnsDelegationResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e

    return result


class CreateAmpAccessResponse(BaseModel):
    pinecone_role_arn: str
    amp_remote_write_endpoint: str
    amp_region: str


class DeleteAmpAccessResponse(BaseModel):
    deleted: bool


def create_amp_access(
    workload_role_arn: str,
    api_url: str,
    environment_id: str,
) -> CreateAmpAccessResponse:
    body = {
        "workload_role_arn": workload_role_arn,
    }
    resp = _setup_request(AMP_ACCESS_ROUTE, api_url, environment_id, body)

    try:
        return CreateAmpAccessResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e


def delete_amp_access(
    api_url: str,
    environment_id: str,
) -> DeleteAmpAccessResponse:
    resp = _setup_request(f"{AMP_ACCESS_ROUTE}/delete", api_url, environment_id)

    try:
        return DeleteAmpAccessResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e


class CreateDatadogApiKeyResponse(BaseModel):
    api_key: str
    key_id: str


class DeleteDatadogApiKeyResponse(BaseModel):
    deleted: bool


def create_datadog_api_key(
    api_url: str,
    environment_id: str,
) -> CreateDatadogApiKeyResponse:
    resp = _setup_request(DATADOG_CREDENTIALS_ROUTE, api_url, environment_id)

    try:
        result = CreateDatadogApiKeyResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e

    return result


def delete_datadog_api_key(
    key_id: str,
    api_url: str,
    environment_id: str,
) -> DeleteDatadogApiKeyResponse:
    body = {
        "key_id": key_id,
    }
    resp = _setup_request(f"{DATADOG_CREDENTIALS_ROUTE}/delete", api_url, environment_id, body)

    try:
        result = DeleteDatadogApiKeyResponse.model_validate(resp)
    except Exception as e:
        raise PineconeApiError(500, f"invalid response: {e}") from e

    return result
