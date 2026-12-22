"""
k8s configmaps for pinetools helm bootstrapping.
- pc-cluster-information/config: cluster metadata
- pc-pulumi-outputs/config: json blob of pulumi outputs
"""

import json

import pulumi
import pulumi_kubernetes as k8s

from .providers import Environment

DATA_PLANE_BACKEND = "fdb"


def _together(values: dict[str, str | None]) -> dict[str, str | None]:
    return values if all(values.values()) else dict.fromkeys(values)


def workload_token_outputs(environment: Environment) -> dict[str, pulumi.Output[str | None]]:
    """What lets the cell's auth service accept the cluster's own service-account tokens.
    It refuses to start with only some of the three, so they are told together or not at
    all. The issuer is the one the environment was created with, which is the `iss` of
    the cluster's tokens."""
    together = pulumi.Output.all(
        workload_token_issuer=environment.issuer,
        environment_id=environment.id,
        organization_id=environment.org_id,
    ).apply(_together)
    return {
        key: together.apply(lambda values, key=key: values[key])
        for key in ("workload_token_issuer", "environment_id", "organization_id")
    }


class K8sConfigMaps(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        k8s_provider: pulumi.ProviderResource,
        cloud: pulumi.Input[str],
        cell_name: pulumi.Input[str],
        env: pulumi.Input[str],
        is_prod: pulumi.Input[bool],
        domain: pulumi.Input[str],
        region: pulumi.Input[str],
        public_access_enabled: pulumi.Input[bool],
        pulumi_outputs: dict[str, pulumi.Input],
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__("pinecone:byoc:K8sConfigMaps", name, None, opts)

        cluster_info_ns = k8s.core.v1.Namespace(
            f"{name}-pc-cluster-information-ns",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="pc-cluster-information",
                labels={
                    "name": "pc-cluster-information",
                },
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=k8s_provider,
                delete_before_replace=True,
            ),
        )

        k8s.core.v1.ConfigMap(
            f"{name}-pc-cluster-information-config",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="config",
                namespace="pc-cluster-information",
            ),
            data={
                "cloud": cloud,
                "cell_name": cell_name,
                "env": env,
                "is_prod": pulumi.Output.from_input(is_prod).apply(lambda v: str(v)),
                "domain": domain,
                "region": region,
                "public_access_enabled": pulumi.Output.from_input(public_access_enabled).apply(
                    lambda v: str(v)
                ),
                "data_plane_backend": DATA_PLANE_BACKEND,
            },
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=k8s_provider,
                depends_on=[cluster_info_ns],
            ),
        )

        pulumi_outputs_ns = k8s.core.v1.Namespace(
            f"{name}-pc-pulumi-outputs-ns",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="pc-pulumi-outputs",
                labels={
                    "name": "pc-pulumi-outputs",
                },
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=k8s_provider,
                delete_before_replace=True,
            ),
        )

        outputs_json = pulumi.Output.all(
            **{
                k: pulumi.Output.from_input(v)
                for k, v in {
                    **pulumi_outputs,
                    "data_plane_backend": DATA_PLANE_BACKEND,
                }.items()
            }
        ).apply(
            lambda outputs: json.dumps({k: v for k, v in dict(outputs).items() if v is not None})
        )

        k8s.core.v1.ConfigMap(
            f"{name}-pc-pulumi-outputs-config",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="config",
                namespace="pc-pulumi-outputs",
            ),
            data={
                "pulumi-outputs": outputs_json,
            },
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=k8s_provider,
                depends_on=[pulumi_outputs_ns],
            ),
        )

        self.register_outputs(
            {
                "cluster_info_namespace": cluster_info_ns.metadata.name,
                "pulumi_outputs_namespace": pulumi_outputs_ns.metadata.name,
            }
        )
