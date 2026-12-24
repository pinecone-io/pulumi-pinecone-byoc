"""
EKS component for Pinecone BYOC infrastructure.

Creates a managed EKS cluster with configurable node groups.
"""

import base64
import json

import pulumi
import pulumi_aws as aws
import pulumi_eks as eks
import pulumi_kubernetes as k8s

from config.aws import AWSConfig
from config.base import node_arch

from .vpc import VPC


def ami_type_for(instance_type: str) -> str:
    return (
        "AL2023_ARM_64_STANDARD"
        if node_arch(instance_type) == "arm64"
        else "AL2023_x86_64_STANDARD"
    )


# https://docs.aws.amazon.com/eks/latest/userguide/clusters.html
AWS_EKS_CLUSTER_NAME_LIMIT = 100


def issuer_url(oidc_provider_url: str) -> str:
    """The `iss` of the cluster's tokens. IAM hands back its OIDC provider's URL with or
    without the scheme."""
    return f"https://{oidc_provider_url.removeprefix('https://')}"


class EKS(pulumi.ComponentResource):
    """
    Creates an EKS cluster with:
    - Managed node groups based on configuration
    - IAM roles for cluster and nodes
    - Security groups for cluster communication
    - OIDC provider for IAM Roles for Service Accounts (IRSA)
    """

    def __init__(
        self,
        name: str,
        config: AWSConfig,
        vpc: VPC,
        cell_name: pulumi.Input[str],
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__("pinecone:byoc:EKS", name, None, opts)

        self.config = config
        self._cell_name = pulumi.Output.from_input(cell_name)
        self._resource_suffix = self._cell_name.apply(lambda cn: cn[-4:])
        child_opts = pulumi.ResourceOptions(parent=self)

        self._create_cluster_role(name, child_opts)

        self._node_role = self._create_node_role(name, child_opts)

        self.cluster = eks.Cluster(
            resource_name=f"{config.resource_prefix}-eks-cluster",
            name=self._cell_name.apply(lambda cn: f"cluster-{cn}"[:AWS_EKS_CLUSTER_NAME_LIMIT]),
            vpc_id=vpc.vpc_id,
            public_subnet_ids=vpc.public_subnet_ids,
            private_subnet_ids=vpc.private_subnet_ids,
            version=config.kubernetes_version,
            skip_default_node_group=True,
            authentication_mode=eks.AuthenticationMode.API,
            create_oidc_provider=True,
            endpoint_private_access=True,
            endpoint_public_access=True,
            enabled_cluster_log_types=[
                "api",
                "audit",
                "authenticator",
                "controllerManager",
                "scheduler",
            ],
            tags=config.tags(),
            opts=child_opts,
        )

        self._base64_encoded_user_data = self._create_user_data() if config.custom_ami_id else None

        self.node_groups: list[aws.eks.NodeGroup] = []
        for np_config in config.node_pools:
            node_group = self._create_node_group(name, np_config, vpc, self._node_role, child_opts)
            self.node_groups.append(node_group)

        self._k8s_provider = k8s.Provider(
            f"{name}-k8s-provider",
            kubeconfig=self.cluster.kubeconfig,
            opts=child_opts,
        )

        self.register_outputs(
            {
                "cluster_name": self.cluster.eks_cluster.name,
                "kubeconfig": self.cluster.kubeconfig,
                "oidc_provider_arn": self.cluster.core.oidc_provider.arn,
            }
        )

    def _create_cluster_role(self, name: str, opts: pulumi.ResourceOptions) -> aws.iam.Role:
        """Create IAM role for EKS cluster."""
        assume_role_policy = json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "eks.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                    }
                ],
            }
        )

        role = aws.iam.Role(
            f"{name}-cluster-role",
            assume_role_policy=assume_role_policy,
            tags=self.config.tags(Name=f"{self.config.resource_prefix}-cluster-role"),
            opts=opts,
        )

        # Attach required policies
        for policy_arn in [
            "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy",
            "arn:aws:iam::aws:policy/AmazonEKSVPCResourceController",
        ]:
            policy_name = policy_arn.split("/")[-1]
            aws.iam.RolePolicyAttachment(
                f"{name}-cluster-{policy_name}",
                role=role.name,
                policy_arn=policy_arn,
                opts=opts,
            )

        return role

    def _create_node_role(self, name: str, opts: pulumi.ResourceOptions) -> aws.iam.Role:
        """Create IAM role for EKS node groups."""
        assume_role_policy = json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "ec2.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                    }
                ],
            }
        )

        role = aws.iam.Role(
            f"{name}-node-role",
            assume_role_policy=assume_role_policy,
            tags=self.config.tags(Name=f"{self.config.resource_prefix}-node-role"),
            opts=opts,
        )

        for policy_arn in [
            "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy",
            "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy",
            "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly",
            "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore",
            "arn:aws:iam::aws:policy/AmazonS3FullAccess",
            "arn:aws:iam::aws:policy/AmazonRoute53FullAccess",
        ]:
            policy_name = policy_arn.split("/")[-1]
            aws.iam.RolePolicyAttachment(
                f"{name}-node-{policy_name}",
                role=role.name,
                policy_arn=policy_arn,
                opts=opts,
            )

        # EKS makes a profile per managed node group; the operator's own scaling groups
        # find this one by the role's name
        aws.iam.InstanceProfile(
            f"{name}-node-profile",
            name=role.name,
            role=role.name,
            tags=self.config.tags(Name=f"{self.config.resource_prefix}-node-role"),
            opts=opts,
        )

        return role

    def _create_user_data(self) -> pulumi.Output[str]:
        """Create base64-encoded user data for custom AMI bootstrap via nodeadm.

        See https://awslabs.github.io/amazon-eks-ami/nodeadm/
        """
        return pulumi.Output.all(
            self.cluster.eks_cluster.name,
            self.cluster.eks_cluster.endpoint,
            self.cluster.eks_cluster.certificate_authorities[0].data,
            self.cluster.eks_cluster.kubernetes_network_configs[0].service_ipv4_cidr,
        ).apply(
            lambda args: base64.b64encode(
                f"""MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="==BOUNDARY=="

--==BOUNDARY==
Content-Type: application/node.eks.aws

---
apiVersion: node.eks.aws/v1alpha1
kind: NodeConfig
spec:
  cluster:
    name: {args[0]}
    apiServerEndpoint: {args[1]}
    certificateAuthority: {args[2]}
    cidr: {args[3]}
--==BOUNDARY==--
""".encode()
            ).decode("utf-8")
        )

    def _create_launch_template(
        self,
        name: str,
        np_config,
        opts: pulumi.ResourceOptions,
    ) -> aws.ec2.LaunchTemplate:
        """Create a launch template for the node group with IMDS settings."""
        return aws.ec2.LaunchTemplate(
            f"{name}-lt-{np_config.name}",
            name=self._resource_suffix.apply(
                lambda s: f"{self.config.resource_prefix}-{np_config.name}-lt-{s}"
            ),
            block_device_mappings=[
                aws.ec2.LaunchTemplateBlockDeviceMappingArgs(
                    device_name="/dev/xvda",
                    ebs=aws.ec2.LaunchTemplateBlockDeviceMappingEbsArgs(
                        volume_type="gp3",
                        volume_size=np_config.disk_size_gb,
                        delete_on_termination="true",
                    ),
                ),
            ],
            update_default_version=True,
            # IMDS hop limit of 2 required for pods to access instance metadata
            # http_tokens="optional" allows both IMDSv1 and IMDSv2
            metadata_options=aws.ec2.LaunchTemplateMetadataOptionsArgs(
                http_put_response_hop_limit=2,
                http_tokens="optional",
            ),
            image_id=self.config.custom_ami_id,
            user_data=self._base64_encoded_user_data,
            tag_specifications=[
                aws.ec2.LaunchTemplateTagSpecificationArgs(
                    resource_type="instance",
                    tags=self.config.tags(),
                ),
                aws.ec2.LaunchTemplateTagSpecificationArgs(
                    resource_type="volume",
                    tags=self.config.tags(),
                ),
            ],
            tags=self.config.tags(Name=f"{self.config.resource_prefix}-{np_config.name}-lt"),
            opts=opts,
        )

    def _create_node_group(
        self,
        name: str,
        np_config,
        vpc: VPC,
        node_role: aws.iam.Role,
        opts: pulumi.ResourceOptions,
    ) -> aws.eks.NodeGroup:
        """Create a managed node group."""
        launch_template = self._create_launch_template(name, np_config, opts)

        # labels must be strings, so we need to use apply
        base_labels = {"pinecone.io/nodepool": np_config.name, **np_config.labels}
        labels = self._cell_name.apply(lambda cn: {"pinecone.io/cell": cn, **base_labels})

        taints = [
            aws.eks.NodeGroupTaintArgs(key=t.key, value=t.value, effect=t.effect)
            for t in np_config.taints
        ]

        return aws.eks.NodeGroup(
            f"{name}-ng-{np_config.name}",
            cluster_name=self.cluster.eks_cluster.name,
            node_group_name=self._resource_suffix.apply(
                lambda s: f"{self.config.resource_prefix}-{np_config.name}-{s}"
            ),
            node_role_arn=node_role.arn,
            subnet_ids=vpc.private_subnet_ids,
            ami_type="CUSTOM"
            if self.config.custom_ami_id is not None
            else ami_type_for(np_config.instance_type),
            instance_types=[np_config.instance_type],
            # disk_size is configured in launch template
            scaling_config=aws.eks.NodeGroupScalingConfigArgs(
                desired_size=np_config.desired_size,
                min_size=np_config.min_size,
                max_size=np_config.max_size,
            ),
            launch_template=aws.eks.NodeGroupLaunchTemplateArgs(
                id=launch_template.id,
                version=launch_template.latest_version.apply(str),
            ),
            labels=labels,
            taints=taints if taints else None,
            tags=self.config.tags(Name=f"{self.config.resource_prefix}-{np_config.name}"),
            # ignore desired_size changes - managed by cluster autoscaler
            opts=pulumi.ResourceOptions.merge(
                opts,
                pulumi.ResourceOptions(ignore_changes=["scalingConfig.desiredSize"]),
            ),
        )

    @property
    def kubeconfig(self) -> pulumi.Output:
        return self.cluster.kubeconfig

    @property
    def provider(self) -> pulumi.ProviderResource:
        return self._k8s_provider

    @property
    def cluster_name(self) -> pulumi.Output[str]:
        return self.cluster.eks_cluster.name

    @property
    def oidc_provider_arn(self) -> pulumi.Output[str]:
        return self.cluster.core.oidc_provider.arn

    @property
    def oidc_provider_url(self) -> pulumi.Output[str]:
        return self.cluster.core.oidc_provider.url

    @property
    def oidc_issuer_url(self) -> pulumi.Output[str]:
        return self.oidc_provider_url.apply(issuer_url)

    @property
    def node_role_arn(self) -> pulumi.Output[str]:
        return self._node_role.arn

    @property
    def node_role_name(self) -> pulumi.Output[str]:
        return self._node_role.name

    @property
    def cluster_security_group_id(self) -> pulumi.Output[str]:
        return self.cluster.eks_cluster.vpc_config.cluster_security_group_id

    @property
    def base64_encoded_user_data(self) -> pulumi.Output[str] | None:
        return self._base64_encoded_user_data
