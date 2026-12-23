"""Cluster uninstaller - runs pinetools uninstall before infrastructure teardown."""

import contextlib
import json
import time
import uuid
from typing import Any

import pulumi
from pulumi.dynamic import (
    CreateResult,
    DiffResult,
    Resource,
    ResourceProvider,
    UpdateResult,
)

from .api import owner_headers, require_owner_of
from .pinetools import API_TOKEN_DIR, WRITE_API_TOKEN

# an install that failed early has no `tooling-sa`, and no indexes to delete either
UNINSTALL_SCRIPT = f"{WRITE_API_TOKEN}; pinetools cluster uninstall --force"
UNINSTALL_POD_ANNOTATIONS = {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"}


def job_has_failed(status: Any) -> bool:
    return any(c.type == "Failed" and c.status == "True" for c in status.conditions or [])


class ClusterUninstallerProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        return CreateResult(id_="uninstaller-ready", outs=props)

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        # update state if kubeconfig or image changes, never trigger replacement
        changed = (
            _olds.get("kubeconfig") != _news.get("kubeconfig")
            or _olds.get("pinetools_image") != _news.get("pinetools_image")
            or _olds.get("cloud") != _news.get("cloud")
            or _olds.get("owner_org_id") != _news.get("owner_org_id")
        )
        return DiffResult(changes=changed)

    def update(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> UpdateResult:
        return UpdateResult(outs=_news)

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        import yaml
        from kubernetes import client, config
        from kubernetes.client.rest import ApiException

        # first in every destroy: a login that is missing or for another organization stops it
        # here, while the cell is still whole
        if _props.get("owner_org_id"):
            require_owner_of(_props["owner_org_id"])
        else:
            owner_headers()

        kubeconfig_str = _props.get("kubeconfig")
        if not kubeconfig_str:
            raise Exception("kubeconfig not provided to uninstaller")

        pinetools_image = _props.get("pinetools_image")
        if not pinetools_image:
            raise Exception("pinetools_image not provided to uninstaller")

        try:
            kubeconfig = json.loads(kubeconfig_str)
        except (json.JSONDecodeError, ValueError):
            try:
                kubeconfig = yaml.safe_load(kubeconfig_str)
            except yaml.YAMLError as e:
                raise Exception(f"Failed to parse kubeconfig as JSON or YAML: {e}") from e

        # gke exec-based auth needs a fresh gcloud token in dynamic provider context
        if _props.get("cloud") == "gcp":
            users = kubeconfig.get("users", [])
            try:
                import subprocess

                token = subprocess.check_output(
                    ["gcloud", "auth", "print-access-token"],
                    text=True,
                    timeout=10,
                ).strip()
                pulumi.log.info("Reaching the cluster with gcloud's access token")
                for user in users:
                    user["user"] = {"token": token}
            except Exception as e:
                pulumi.log.warn(f"Failed to get gcloud token: {e}")

        config.load_kube_config_from_dict(kubeconfig)

        batch_v1 = client.BatchV1Api()
        core_v1 = client.CoreV1Api()
        policy_v1 = client.PolicyV1Api()

        # aks doesn't gracefully handle PDBs during node pool drain (unlike EKS/GKE),
        # so delete all PDBs first to unblock node drain during infrastructure teardown
        if _props.get("cloud") == "azure":
            self._delete_all_pdbs(policy_v1)

        namespace = "pc-control-plane"
        job_name = f"pinetools-uninstall-{uuid.uuid4().hex[:8]}"

        job = client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=client.V1ObjectMeta(
                name=job_name,
                namespace=namespace,
            ),
            spec=client.V1JobSpec(
                backoff_limit=2,
                pod_failure_policy=client.V1PodFailurePolicy(
                    rules=[
                        client.V1PodFailurePolicyRule(
                            action="Ignore",
                            on_pod_conditions=[
                                client.V1PodFailurePolicyOnPodConditionsPattern(
                                    type="DisruptionTarget", status="True"
                                )
                            ],
                        )
                    ]
                ),
                active_deadline_seconds=1800,
                ttl_seconds_after_finished=300,
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(annotations=UNINSTALL_POD_ANNOTATIONS),
                    spec=client.V1PodSpec(
                        service_account_name="pinetools",
                        restart_policy="Never",
                        volumes=[
                            client.V1Volume(
                                name="pinecone-api-token",
                                empty_dir=client.V1EmptyDirVolumeSource(medium="Memory"),
                            ),
                        ],
                        tolerations=[
                            client.V1Toleration(
                                key="node.kubernetes.io/disk-pressure",
                                operator="Exists",
                                effect="NoSchedule",
                            ),
                            client.V1Toleration(
                                key="kubernetes.io/arch",
                                operator="Equal",
                                value="arm64",
                                effect="NoSchedule",
                            ),
                        ],
                        containers=[
                            client.V1Container(
                                name="pinetools",
                                image=pinetools_image,
                                command=["/bin/sh", "-c"],
                                args=[UNINSTALL_SCRIPT],
                                volume_mounts=[
                                    client.V1VolumeMount(
                                        name="pinecone-api-token", mount_path=API_TOKEN_DIR
                                    ),
                                ],
                                env=[
                                    client.V1EnvVar(name="PINETOOLS_RECYCLE_RUN", value="1"),
                                ],
                                resources=client.V1ResourceRequirements(
                                    requests={
                                        "ephemeral-storage": "1Gi",
                                        "memory": "512Mi",
                                        "cpu": "100m",
                                    },
                                    limits={
                                        "ephemeral-storage": "5Gi",
                                        "memory": "2Gi",
                                    },
                                ),
                            ),
                        ],
                    ),
                ),
            ),
        )

        pulumi.log.info(f"Creating uninstall job: {job_name}")

        try:
            batch_v1.create_namespaced_job(namespace=namespace, body=job)
        except ApiException as e:
            if e.status == 409:
                pulumi.log.warn(f"Uninstall job {job_name} already exists, waiting for it")
            else:
                raise Exception(f"Failed to create uninstall job: {e}") from e

        timeout_seconds = 1800
        poll_interval = 10
        elapsed = 0

        while elapsed < timeout_seconds:
            try:
                job_status = batch_v1.read_namespaced_job_status(
                    name=job_name,
                    namespace=namespace,
                )

                if job_status.status.succeeded and job_status.status.succeeded > 0:
                    pulumi.log.info(f"Uninstall job {job_name} completed successfully")
                    return

                if job_has_failed(job_status.status):
                    pods = core_v1.list_namespaced_pod(
                        namespace=namespace,
                        label_selector=f"job-name={job_name}",
                    )
                    logs = ""
                    for pod in pods.items:
                        with contextlib.suppress(Exception):
                            logs += core_v1.read_namespaced_pod_log(
                                name=pod.metadata.name,
                                namespace=namespace,
                            )

                    raise Exception(
                        f"Uninstall job {job_name} failed. "
                        f"Run 'pulumi destroy' again to retry.\n"
                        f"Logs:\n{logs}"
                    )

                pulumi.log.info(
                    f"Waiting for uninstall job {job_name}... "
                    f"(active: {job_status.status.active or 0}, "
                    f"elapsed: {elapsed}s)"
                )

            except ApiException as e:
                if e.status == 404:
                    pulumi.log.warn(f"Job {job_name} not found, may have been deleted")
                    return
                raise

            time.sleep(poll_interval)
            elapsed += poll_interval

        raise Exception(
            f"Uninstall job {job_name} timed out after {timeout_seconds}s. "
            f"Run 'pulumi destroy' again to retry."
        )

    @staticmethod
    def _delete_all_pdbs(policy_v1: Any) -> None:
        from kubernetes.client.rest import ApiException

        try:
            pdbs = policy_v1.list_pod_disruption_budget_for_all_namespaces()
            for pdb in pdbs.items:
                ns = pdb.metadata.namespace
                name = pdb.metadata.name
                try:
                    policy_v1.delete_namespaced_pod_disruption_budget(name, ns)
                    pulumi.log.info(f"Deleted PDB {ns}/{name}")
                except ApiException as e:
                    if e.status != 404:
                        pulumi.log.warn(f"Failed to delete PDB {ns}/{name}: {e}")
        except ApiException as e:
            pulumi.log.warn(f"Failed to list PDBs: {e}")


class ClusterUninstaller(Resource):
    """Runs cluster uninstall on destroy. Must depend on all K8s resources."""

    kubeconfig: pulumi.Output[str]

    def __init__(
        self,
        name: str,
        kubeconfig: pulumi.Input[str],
        pinetools_image: pulumi.Input[str],
        cloud: pulumi.Input[str],
        owner_org_id: pulumi.Input[str] | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ):
        props = {
            "kubeconfig": kubeconfig,
            "pinetools_image": pinetools_image,
            "cloud": cloud,
            "owner_org_id": owner_org_id,
        }
        super().__init__(
            ClusterUninstallerProvider(),
            name,
            props,
            opts,
        )
