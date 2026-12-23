"""Tokens the cluster signs for one of its service accounts, asked for through the
kubeconfig. They prove control of the cluster to the control plane."""

import subprocess
import time
from typing import Any

import yaml
from kubernetes import client as kube_client
from kubernetes import config as kube_config
from kubernetes.client.rest import ApiException

# the shortest lifetime the TokenRequest API grants
TOKEN_EXPIRATION_SECONDS = 600

# the one service account every cluster has before anything is installed in it
TOKEN_SERVICE_ACCOUNT = "default"
TOKEN_NAMESPACE = "default"

SERVICE_ACCOUNT_ATTEMPTS = 12
SERVICE_ACCOUNT_DELAY_SECONDS = 5

GKE_AUTH_PLUGIN = "gke-gcloud-auth-plugin"


class ClusterTokenUnavailable(Exception):
    pass


def _uses_gke_auth_plugin(user: dict[str, Any]) -> bool:
    return ((user.get("user") or {}).get("exec") or {}).get("command") == GKE_AUTH_PLUGIN


def with_gcloud_token(kubeconfig: dict[str, Any]) -> dict[str, Any]:
    """GKE is reached the way ClusterUninstaller reaches it: with the access token gcloud
    holds, in place of the exec plugin that would fetch the same one. Without gcloud the
    plugin is left to authenticate."""
    users = kubeconfig.get("users") or []
    if not any(_uses_gke_auth_plugin(user) for user in users):
        return kubeconfig
    try:
        token = subprocess.check_output(
            ["gcloud", "auth", "print-access-token"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=30,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return kubeconfig
    if not token:
        return kubeconfig
    return {
        **kubeconfig,
        "users": [
            {**user, "user": {"token": token}} if _uses_gke_auth_plugin(user) else user
            for user in users
        ],
    }


def mint_cluster_token(kubeconfig: str, audience: str) -> str:
    """A token for `audience`, signed by the cluster the kubeconfig reaches. It is a
    credential: never log it, never return it from a provider."""
    failure = "the kubeconfig could not be used"
    try:
        # an isolated client: an exec plugin in the kubeconfig (aws eks get-token) runs for
        # this call alone, and the process-wide configuration other providers load is left
        # as it is
        api = kube_client.CoreV1Api(
            kube_config.new_client_from_config_dict(with_gcloud_token(yaml.safe_load(kubeconfig)))
        )
        request = kube_client.AuthenticationV1TokenRequest(
            spec=kube_client.V1TokenRequestSpec(
                audiences=[audience], expiration_seconds=TOKEN_EXPIRATION_SECONDS
            )
        )
        for attempt in range(SERVICE_ACCOUNT_ATTEMPTS):
            if attempt > 0:
                time.sleep(SERVICE_ACCOUNT_DELAY_SECONDS)
            try:
                return api.create_namespaced_service_account_token(
                    TOKEN_SERVICE_ACCOUNT, TOKEN_NAMESPACE, request
                ).status.token
            except ApiException as e:
                failure = f"{e.status} {e.reason}"
                # a new cluster creates the service account a moment after its namespace
                if e.status != 404:
                    break
    except Exception as e:
        # a cluster that is gone or unreachable fails in the client, not with a status
        failure = type(e).__name__

    raise ClusterTokenUnavailable(
        f"the cluster did not issue a token for service account "
        f"{TOKEN_NAMESPACE}/{TOKEN_SERVICE_ACCOUNT} (audience {audience}): {failure}"
    )
