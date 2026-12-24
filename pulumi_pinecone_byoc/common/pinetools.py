"""Pinetools setup for cluster management."""

import hashlib
import re

import pulumi
import pulumi_kubernetes as k8s

INSTALL_DEADLINE_SECONDS = 3600
INSTALL_POD_ANNOTATIONS = {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"}

API_TOKEN_DIR = "/var/run/secrets/pinecone/api"

# The public API accepts the token of `tooling-sa`, not of this pod's own service account. The
# install itself creates `tooling-sa`, so the token can't be a projected volume.
WRITE_API_TOKEN = (
    "kubectl create token tooling-sa --namespace tooling --audience pinecone-api --duration 1h"
    f" > {API_TOKEN_DIR}/token"
)
INSTALL_SCRIPT = f"pinetools cluster install && {WRITE_API_TOKEN} && pinetools cluster check"

WAIT_FOR_REGCRED_SCRIPT = """
echo "Waiting for regcred secret in pc-control-plane namespace..."
for i in $(seq 1 60); do
  if kubectl get secret regcred -n pc-control-plane >/dev/null 2>&1; then
    echo "regcred secret found!"
    exit 0
  fi
  echo "Attempt $i/60: regcred not found, waiting 10s..."
  sleep 10
done
echo "ERROR: regcred secret not found after 10 minutes"
exit 1
"""


K8S_MAX_JOB_NAME_LENGTH = 63


def _job_name(pinecone_version: str) -> str:
    name = f"pinetools-install-{re.sub(r'[^a-z0-9\-]', '', pinecone_version.lower())}".strip("-")
    if len(name) <= K8S_MAX_JOB_NAME_LENGTH:
        return name
    digest = hashlib.sha256(pinecone_version.encode()).hexdigest()[:8]
    return f"{name[: K8S_MAX_JOB_NAME_LENGTH - len(digest) - 1].rstrip('-')}-{digest}"


class Pinetools(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        k8s_provider: pulumi.ProviderResource,
        pinecone_version: pulumi.Input[str],
        pinetools_image: str,
        schedule: str = "0 * * * *",
        install_deadline_seconds: int = INSTALL_DEADLINE_SECONDS,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__("pinecone:byoc:Pinetools", name, None, opts)

        namespace = "pc-control-plane"
        self._pinetools_image = pinetools_image

        self.ns = k8s.core.v1.Namespace(
            f"{name}-namespace",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name=namespace,
            ),
            opts=pulumi.ResourceOptions(parent=self, provider=k8s_provider),
        )

        ns_opts = pulumi.ResourceOptions(
            parent=self,
            provider=k8s_provider,
            depends_on=[self.ns],
        )

        self.sa = k8s.core.v1.ServiceAccount(
            f"{name}-sa",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="pinetools",
                namespace=namespace,
            ),
            image_pull_secrets=[
                k8s.core.v1.LocalObjectReferenceArgs(name="regcred"),
            ],
            opts=ns_opts,
        )

        self.crb = k8s.rbac.v1.ClusterRoleBinding(
            f"{name}-cluster-admin",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="pinetools-cluster-admin",
            ),
            role_ref=k8s.rbac.v1.RoleRefArgs(
                api_group="rbac.authorization.k8s.io",
                kind="ClusterRole",
                name="cluster-admin",
            ),
            subjects=[
                k8s.rbac.v1.SubjectArgs(
                    kind="ServiceAccount",
                    name="pinetools",
                    namespace=namespace,
                ),
            ],
            opts=ns_opts,
        )

        tolerations = [
            k8s.core.v1.TolerationArgs(
                key="node.kubernetes.io/disk-pressure",
                operator="Exists",
                effect="NoSchedule",
            ),
            # GKE taints arm node pools kubernetes.io/arch=arm64:NoSchedule
            k8s.core.v1.TolerationArgs(
                key="kubernetes.io/arch",
                operator="Equal",
                value="arm64",
                effect="NoSchedule",
            ),
        ]

        pinetools_container = k8s.core.v1.ContainerArgs(
            name="pinetools",
            image=pinetools_image,
            command=["/bin/sh", "-c"],
            args=[INSTALL_SCRIPT],
            env=[
                k8s.core.v1.EnvVarArgs(
                    name="PINECONE_IMAGE_VERSION",
                    value=pinecone_version,
                ),
                k8s.core.v1.EnvVarArgs(
                    name="PINETOOLS_PROCESS_BUDGET_SECONDS",
                    value=str(install_deadline_seconds),
                ),
            ],
            resources=k8s.core.v1.ResourceRequirementsArgs(
                requests={"ephemeral-storage": "1Gi", "memory": "512Mi", "cpu": "100m"},
                limits={"ephemeral-storage": "5Gi", "memory": "4Gi"},
            ),
            volume_mounts=[
                k8s.core.v1.VolumeMountArgs(name="pinecone-api-token", mount_path=API_TOKEN_DIR),
            ],
        )

        wait_for_regcred_container = k8s.core.v1.ContainerArgs(
            name="wait-for-regcred",
            image="alpine/k8s:1.31.3",
            command=["/bin/sh", "-c"],
            args=[WAIT_FOR_REGCRED_SCRIPT],
        )

        def make_pod_spec(
            init_containers: list[k8s.core.v1.ContainerArgs] | None = None,
        ) -> k8s.core.v1.PodSpecArgs:
            return k8s.core.v1.PodSpecArgs(
                service_account_name="pinetools",
                # a container restarted in place is killed mid-install once the Job gives up,
                # which leaves a half-installed release behind and deletes the pod's logs
                restart_policy="Never",
                tolerations=tolerations,
                containers=[pinetools_container],
                init_containers=init_containers,
                volumes=[
                    k8s.core.v1.VolumeArgs(
                        name="pinecone-api-token",
                        empty_dir=k8s.core.v1.EmptyDirVolumeSourceArgs(medium="Memory"),
                    ),
                ],
            )

        def make_cronjob_spec() -> k8s.batch.v1.JobSpecArgs:
            return k8s.batch.v1.JobSpecArgs(
                backoff_limit=0,
                ttl_seconds_after_finished=3600,
                template=k8s.core.v1.PodTemplateSpecArgs(
                    spec=make_pod_spec(),
                ),
            )

        def make_install_job_spec(
            init_containers: list[k8s.core.v1.ContainerArgs] | None = None,
        ) -> k8s.batch.v1.JobSpecArgs:
            return k8s.batch.v1.JobSpecArgs(
                backoff_limit=1,
                active_deadline_seconds=install_deadline_seconds,
                ttl_seconds_after_finished=3600,
                template=k8s.core.v1.PodTemplateSpecArgs(
                    metadata=k8s.meta.v1.ObjectMetaArgs(annotations=INSTALL_POD_ANNOTATIONS),
                    spec=make_pod_spec(init_containers),
                ),
            )

        cronjob = k8s.batch.v1.CronJob(
            f"{name}-cronjob",
            metadata=k8s.meta.v1.ObjectMetaArgs(name="pinetools", namespace=namespace),
            spec=k8s.batch.v1.CronJobSpecArgs(
                suspend=True,  # manual trigger only
                schedule=schedule,
                successful_jobs_history_limit=3,
                failed_jobs_history_limit=3,
                concurrency_policy="Forbid",
                job_template=k8s.batch.v1.JobTemplateSpecArgs(spec=make_cronjob_spec()),
            ),
            opts=pulumi.ResourceOptions(parent=self, provider=k8s_provider, depends_on=[self.sa]),
        )

        # job name includes version suffix: same version = skip, new version = replace
        version_output = pulumi.Output.from_input(pinecone_version)
        job_name = version_output.apply(_job_name)
        install_job = k8s.batch.v1.Job(
            f"{name}-install-job",
            metadata=k8s.meta.v1.ObjectMetaArgs(name=job_name, namespace=namespace),
            spec=make_install_job_spec(init_containers=[wait_for_regcred_container]),
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=k8s_provider,
                depends_on=[self.sa, cronjob],
            ),
        )
        self.install_job_name = install_job.metadata.name

        self.namespace = namespace
        self.cronjob_name = cronjob.metadata.name

        self.register_outputs(
            {
                "namespace": self.namespace,
                "cronjob_name": self.cronjob_name,
                "install_job_name": self.install_job_name,
            }
        )

    @property
    def pinetools_image(self) -> str:
        return self._pinetools_image
