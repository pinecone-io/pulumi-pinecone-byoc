"""PineconeAzureCluster - main component for BYOC deployments on Azure."""

import os
from dataclasses import dataclass, field

import pulumi
import pulumi_azure_native as azure_native
import pulumi_azuread as azuread

from ..common.cred_refresher import RegistryCredentialRefresher
from ..common.global_control_plane import CONTROL_PLANE_DEFAULTS, apply_defaults
from ..common.k8s_configmaps import K8sConfigMaps
from ..common.k8s_secrets import K8sSecrets
from ..common.naming import PINECONE_HOSTED_DOMAIN, refuse_a_domain_only_aws_can_be_delegated
from ..common.naming import cell_name as _cell_name
from ..common.pinetools import Pinetools
from ..common.providers import (
    AmpAccess,
    AmpAccessArgs,
    ApiKey,
    ApiKeyArgs,
    CpgwApiKey,
    CpgwApiKeyArgs,
    DatadogApiKey,
    DatadogApiKeyArgs,
    Environment,
    EnvironmentArgs,
    ServiceAccount,
    ServiceAccountArgs,
)
from ..common.registry import AZURE_REGISTRY
from ..common.uninstaller import ClusterUninstaller
from .aks import AKS
from .dns import DNS
from .k8s_addons import K8sAddons
from .nlb import InternalLoadBalancer
from .pulumi_operator import PulumiOperator
from .storage import BlobStorage
from .vnet import VNet

AZURE_INSTALL_DEADLINE_SECONDS = 3600


# What the azure-native provider takes besides the subscription: who to authenticate
# as, and which of Azure's clouds to talk to. A default provider reads these from
# stack config; an explicit one is told, or it silently deploys as whoever is logged
# in, against the commercial cloud.
PROVIDER_SECRETS = ("clientSecret", "clientCertificatePassword", "oidcToken", "oidcRequestToken")
PROVIDER_FLAGS = ("useMsi", "useOidc", "disablePulumiPartnerId")
PROVIDER_LISTS = ("auxiliaryTenantIds",)
PROVIDER_SETTINGS = (
    "clientCertificatePath",
    "clientId",
    "environment",
    "location",
    "metadataHost",
    "msiEndpoint",
    "oidcRequestUrl",
    "partnerId",
    "tenantId",
)
# subscriptionId is the one thing config does not get to say. Pinning it is the point.
PROVIDER_PINNED = ("subscriptionId",)


def _snake(key: str) -> str:
    return "".join(f"_{letter.lower()}" if letter.isupper() else letter for letter in key)


def _provider_settings() -> dict:
    """The azure-native stack config, to hand to a provider that cannot read it itself."""
    config = pulumi.Config("azure-native")
    settings: dict = {
        **{key: config.get(key) for key in PROVIDER_SETTINGS},
        **{key: config.get_secret(key) for key in PROVIDER_SECRETS},
        **{key: config.get_bool(key) for key in PROVIDER_FLAGS},
        **{key: config.get_object(key) for key in PROVIDER_LISTS},
    }
    # unset, the SDK sends environment='public' rather than leaving the cloud open
    settings["environment"] = settings["environment"] or os.environ.get("ARM_ENVIRONMENT")
    return {_snake(key): value for key, value in settings.items() if value is not None}


def _provider_the_caller_brought(
    opts: pulumi.ResourceOptions | None,
) -> azure_native.Provider | None:
    """Their provider names their subscription, and the invokes have to ask the same one."""
    providers = getattr(opts, "providers", None) or []
    candidates = providers.values() if isinstance(providers, dict) else providers
    for candidate in candidates:
        if getattr(candidate, "package", None) == "azure-native":
            return candidate
    return None


@dataclass
class NodePool:
    name: str
    vm_size: str = "Standard_D4ps_v6"
    min_size: int = 1
    max_size: int = 10
    disk_size_gb: int = 100
    labels: dict = field(default_factory=dict)
    taints: list = field(default_factory=list)


@dataclass
class PineconeAzureClusterArgs:
    # required
    pinecone_api_key: pulumi.Input[str]
    pinecone_version: str

    # azure specific
    subscription_id: str = ""
    region: str = "eastus"
    availability_zones: list[str] = field(default_factory=lambda: ["1", "2"])

    # networking
    vpc_cidr: str = "10.0.0.0/16"

    # kubernetes
    kubernetes_version: str = "1.35"
    node_pools: list[NodePool] | None = None

    # dns
    domain: str = PINECONE_HOSTED_DOMAIN

    # features
    public_access_enabled: bool = True
    deletion_protection: bool = True

    # pinecone specific
    api_url: str = CONTROL_PLANE_DEFAULTS["api_url"]
    global_env: str = CONTROL_PLANE_DEFAULTS["global_env"]
    auth0_domain: str = CONTROL_PLANE_DEFAULTS["auth0_domain"]

    # cross-cloud: AWS account for AMP federation
    amp_aws_account_id: str = "713131977538"

    # cross-cloud: gcp project for helmfile templates
    gcp_project: str = CONTROL_PLANE_DEFAULTS["gcp_project"]

    # tags
    tags: dict[str, str] | None = None

    def __post_init__(self):
        apply_defaults(self)


class PineconeAzureCluster(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        args: PineconeAzureClusterArgs,
        opts: pulumi.ResourceOptions | None = None,
    ):
        if not args.subscription_id:
            raise ValueError("subscription_id is required for Azure deployments")

        # The subscription in the environment is not necessarily the one configured here.
        provider = _provider_the_caller_brought(opts) or azure_native.Provider(
            f"{name}-azure",
            subscription_id=args.subscription_id,
            **_provider_settings(),
            opts=pulumi.ResourceOptions(parent=opts.parent if opts else None),
        )
        opts = pulumi.ResourceOptions.merge(pulumi.ResourceOptions(providers=[provider]), opts)

        super().__init__("pinecone:byoc:PineconeAzureCluster", name, None, opts)

        self.args = args
        self._azure_provider = provider
        child_opts = pulumi.ResourceOptions(parent=self)
        config = self._build_config(args)
        self._config = config

        refuse_a_domain_only_aws_can_be_delegated(args.domain, "azure")

        client_config = azure_native.authorization.get_client_config(
            opts=pulumi.InvokeOptions(provider=provider)
        )
        tenant_id = client_config.tenant_id

        # phase 1: authentication
        self._environment = Environment(
            f"{config.resource_prefix}-environment",
            EnvironmentArgs(
                cloud="azure",
                region=args.region,
                global_env=args.global_env,
                api_url=args.api_url,
                secret=args.pinecone_api_key,
                is_public_endpoint_enabled=args.public_access_enabled,
                domain=args.domain if args.domain != PINECONE_HOSTED_DOMAIN else None,
            ),
            opts=child_opts,
        )

        self._cell_name = _cell_name(self._environment)
        self._resource_suffix = self._cell_name.apply(lambda cn: cn[-4:])

        self._cpgw_api_key = CpgwApiKey(
            f"{config.resource_prefix}-cpgw-api-key",
            CpgwApiKeyArgs(
                environment=self._environment.env_name,
                api_url=args.api_url,
                pinecone_api_key=args.pinecone_api_key,
            ),
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._environment]),
        )

        self._service_account = ServiceAccount(
            f"{config.resource_prefix}-service-account",
            ServiceAccountArgs(
                name=self._cell_name.apply(lambda cn: f"{cn}-sa"),
                api_url=args.api_url,
                secret=self._cpgw_api_key.key,
            ),
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._cpgw_api_key]),
        )

        self._api_key = ApiKey(
            f"{config.resource_prefix}-api-key",
            ApiKeyArgs(
                org_id=self._environment.org_id,
                project_name="__SLI__",
                key_name=self._cell_name.apply(lambda cn: f"{cn}-key"),
                api_url=args.api_url,
                auth0_domain=args.auth0_domain,
                auth0_client_id=self._service_account.client_id,
                auth0_client_secret=self._service_account.client_secret,
            ),
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._service_account]),
        )

        self._datadog_api_key = DatadogApiKey(
            f"{config.resource_prefix}-datadog-api-key",
            DatadogApiKeyArgs(
                api_url=args.api_url,
                cpgw_api_key=self._cpgw_api_key.key,
            ),
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._cpgw_api_key]),
        )

        # phase 2: infrastructure
        self._vnet = VNet(
            f"{config.resource_prefix}-vnet",
            config,
            self._cell_name,
            opts=child_opts,
        )

        self._aks = AKS(
            f"{config.resource_prefix}-aks",
            config,
            resource_group_name=self._vnet.resource_group_name,
            subnet_id=self._vnet.aks_subnet_id,
            cell_name=self._cell_name,
            provider=provider,
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._vnet]),
        )

        self._storage = BlobStorage(
            f"{config.resource_prefix}-storage",
            config,
            cell_name=self._cell_name,
            resource_group_name=self._vnet.resource_group_name,
            deletion_protection=args.deletion_protection,
            provider=provider,
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._aks]),
        )

        STORAGE_BLOB_DATA_CONTRIBUTOR_ROLE = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
        azure_native.authorization.RoleAssignment(
            f"{config.resource_prefix}-kubelet-blob-contributor",
            principal_id=self._aks.kubelet_identity_object_id,
            principal_type="ServicePrincipal",
            role_definition_id=pulumi.Output.from_input(config.subscription_id).apply(
                lambda sid: (
                    f"/subscriptions/{sid}/providers/Microsoft.Authorization"
                    f"/roleDefinitions/{STORAGE_BLOB_DATA_CONTRIBUTOR_ROLE}"
                )
            ),
            scope=self._storage.storage_account.id,
            opts=child_opts,
        )

        # phase 3: dns & networking
        self._subdomain = self._environment.env_name

        self._dns = DNS(
            f"{config.resource_prefix}-dns",
            subdomain=self._subdomain.apply(lambda name: name.removesuffix(".byoc")),
            parent_zone_name=f"byoc.{args.domain}",
            api_url=args.api_url,
            cpgw_api_key=self._cpgw_api_key.key,
            cell_name=self._cell_name,
            resource_group_name=self._vnet.resource_group_name,
            location=config.region,
            tags=config.tags(),
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._cpgw_api_key]),
        )

        self._k8s_addons = K8sAddons(
            f"{config.resource_prefix}-k8s-addons",
            config,
            k8s_provider=self._aks.k8s_provider,
            oidc_issuer_url=self._aks.oidc_issuer_url,
            resource_group_name=self._vnet.resource_group_name,
            dns_zone_id=self._dns.zone.id,
            cell_name=self._cell_name,
            tenant_id=tenant_id,
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._aks]),
        )

        self._nlb = InternalLoadBalancer(
            f"{config.resource_prefix}-nlb",
            config=config,
            k8s_provider=self._aks.k8s_provider,
            resource_group_name=self._vnet.resource_group_name,
            pls_subnet_name=self._vnet.pls_subnet_name,
            dns_zone_name=self._dns.zone.name,
            subdomain=self._dns.subdomain,
            external_ip_address=self._dns.external_ip.ip_address.apply(lambda ip: ip or ""),
            cell_name=self._cell_name,
            domain=args.domain,
            public_access_enabled=args.public_access_enabled,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self._vnet, self._dns, self._aks, self._k8s_addons],
            ),
        )

        # storage integration: Azure AD app for data-importer blob access
        storage_integration_app = azuread.Application(
            f"{config.resource_prefix}-storage-integration-app",
            display_name=self._cell_name.apply(lambda cn: f"{cn}-storage-integration"),
            opts=child_opts,
        )
        storage_integration_sp = azuread.ServicePrincipal(
            f"{config.resource_prefix}-storage-integration-sp",
            client_id=storage_integration_app.client_id,
            opts=child_opts,
        )
        storage_integration_password = azuread.ServicePrincipalPassword(
            f"{config.resource_prefix}-storage-integration-password",
            service_principal_id=storage_integration_sp.id,
            opts=child_opts,
        )
        # Storage Blob Data Reader at subscription scope so the data-importer
        # can read from any storage account the customer points their import URI at.
        STORAGE_BLOB_DATA_READER_ROLE = "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1"
        azure_native.authorization.RoleAssignment(
            f"{config.resource_prefix}-storage-integration-role",
            principal_id=storage_integration_sp.object_id,
            principal_type="ServicePrincipal",
            role_definition_id=pulumi.Output.from_input(config.subscription_id).apply(
                lambda sid: (
                    f"/subscriptions/{sid}/providers/Microsoft.Authorization"
                    f"/roleDefinitions/{STORAGE_BLOB_DATA_READER_ROLE}"
                )
            ),
            scope=pulumi.Output.from_input(config.subscription_id).apply(
                lambda sid: f"/subscriptions/{sid}"
            ),
            opts=child_opts,
        )

        # phase 4: k8s configuration
        self._k8s_secrets = K8sSecrets(
            f"{config.resource_prefix}-k8s-secrets",
            k8s_provider=self._aks.k8s_provider,
            cpgw_api_key=self._cpgw_api_key.key,
            gcps_api_key=self._api_key.value,
            dd_api_key=self._datadog_api_key.api_key,
            azure_storage_access_key=self._storage.access_key,
            storage_integration_credentials={
                "client-secret": storage_integration_password.value,
            },
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[
                    self._aks,
                    self._cpgw_api_key,
                    self._api_key,
                    self._datadog_api_key,
                ],
            ),
        )

        self._pulumi_operator = PulumiOperator(
            f"{config.resource_prefix}-pulumi-operator",
            config,
            resource_group_name=self._vnet.resource_group_name,
            resource_group_id=self._vnet.resource_group_id,
            storage_account=self._storage.storage_account,
            oidc_issuer_url=self._aks.oidc_issuer_url,
            tenant_id=tenant_id,
            cell_name=self._cell_name,
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._aks, self._storage]),
        )

        # AMP: CPGW acts as credential broker for Azure (no direct OIDC federation)
        # the per-customer role trusts the CPGW IAM user, which assumes it via STS
        self._amp_access = AmpAccess(
            f"{config.resource_prefix}-amp-access",
            AmpAccessArgs(
                workload_role_arn=f"arn:aws:iam::{args.amp_aws_account_id}:user/AmpCpgwIamManagerUser",
                api_url=args.api_url,
                cpgw_api_key=self._cpgw_api_key.key,
            ),
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._cpgw_api_key]),
        )

        pulumi_outputs = {
            "cell_name": self._cell_name,
            "org_name": self._environment.org_name,
            "cloud": "azure",
            "region": config.region,
            "global_env": config.global_env,
            "subdomain": self._subdomain,
            "domain": args.domain,
            "availability_zones": config.availability_zones,
            "dns_zone_name": self._dns.zone.name,
            "azure_k8s_version": args.kubernetes_version,
            "azure_subscription_id": config.subscription_id,
            "azure_subnet_id": self._vnet.aks_subnet_id,
            "azure_client_id": self._k8s_addons.dns_identity_client_id,
            "azure_kubelet_client_id": self._aks.kubelet_identity_client_id,
            "azure_certmanager_client_id": self._k8s_addons.certmanager_identity_client_id,
            "azure_tenant_id": tenant_id,
            "azure_resource_group": self._vnet.resource_group.name,
            "azure_pulumi_operator_client_id": self._pulumi_operator.identity_client_id,
            "data_storage_account_name": self._storage.account_name,
            "image_registry": AZURE_REGISTRY.base_url,
            "default_node_arch": config.default_node_arch,
            "sli_checkers_project_id": self._api_key.project_id,
            "gcp_project": args.gcp_project,
            "cpgw_admin_api_key_id": self._cpgw_api_key.key_id,
            "api_url": args.api_url,
            "auth0_domain": args.auth0_domain,
            "customer_tags": args.tags or {},
            "public_access_enabled": args.public_access_enabled,
            "pulumi_backend_url": self._pulumi_operator.backend_url,
            "pulumi_secrets_provider": self._pulumi_operator.secrets_provider,
            "aws_amp_region": self._amp_access.amp_region,
            "aws_amp_remote_write_url": self._amp_access.amp_remote_write_endpoint,
            "aws_amp_sigv4_role_arn": self._amp_access.pinecone_role_arn,
            "aws_amp_ingest_role_arn": "",
            "azure_storage_integration_tenant_id": tenant_id,
            "azure_storage_integration_client_id": storage_integration_app.client_id,
        }

        self._k8s_configmaps = K8sConfigMaps(
            f"{config.resource_prefix}-k8s-configmaps",
            k8s_provider=self._aks.k8s_provider,
            cloud="azure",
            cell_name=self._cell_name,
            env=config.global_env,
            is_prod=config.global_env == "prod",
            domain=self._subdomain,
            region=config.region,
            public_access_enabled=args.public_access_enabled,
            pulumi_outputs=pulumi_outputs,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self._aks, self._dns, self._storage],
            ),
        )

        self._acr_refresher = RegistryCredentialRefresher(
            f"{config.resource_prefix}-acr-refresher",
            k8s_provider=self._aks.k8s_provider,
            cpgw_url=args.api_url,
            registry=AZURE_REGISTRY.type,
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._k8s_secrets]),
        )

        self._pinetools = Pinetools(
            f"{config.resource_prefix}-pinetools",
            k8s_provider=self._aks.k8s_provider,
            pinecone_version=args.pinecone_version,
            pinetools_image=AZURE_REGISTRY.pinetools_image(args.pinecone_version),
            install_deadline_seconds=AZURE_INSTALL_DEADLINE_SECONDS,
            opts=pulumi.ResourceOptions(parent=self, depends_on=[self._aks, self._k8s_configmaps]),
        )

        # phase 5: cleanup
        self._uninstaller = ClusterUninstaller(
            f"{config.resource_prefix}-uninstaller",
            kubeconfig=self._aks.kubeconfig,
            pinetools_image=AZURE_REGISTRY.pinetools_image(args.pinecone_version),
            cloud="azure",
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[
                    self._api_key,
                    self._pinetools.ns,
                    self._pinetools.sa,
                    self._pinetools.crb,
                    self._k8s_addons,
                    self._k8s_secrets,
                    self._k8s_configmaps,
                    self._acr_refresher,
                    self._nlb,
                    self._pulumi_operator,
                ],
            ),
        )

        self.register_outputs(
            {
                "cluster_name": self._cell_name,
                "region": config.region,
                "organization_id": self._environment.org_id,
                "organization_name": self._environment.org_name,
                "vnet_id": self._vnet.vnet_id,
                "kubeconfig": self._aks.kubeconfig,
                "storage_account_name": self._storage.account_name,
                "environment_id": self._environment.id,
                "environment_name": self._environment.env_name,
                "service_account_id": self._service_account.id,
                "service_account_client_id": self._service_account.client_id,
                "api_key_project_id": self._api_key.project_id,
                "subdomain": self._subdomain,
                "sli_checkers_project_id": self._api_key.project_id,
                "cpgw_api_key": self._k8s_secrets.cpgw_api_key,
                "cpgw_admin_api_key_id": self._cpgw_api_key.key_id,
                "datadog_api_key_id": self._datadog_api_key.key_id,
                "customer_tags": config.custom_tags,
                "pulumi_backend_url": self._pulumi_operator.backend_url,
                "pulumi_secrets_provider": self._pulumi_operator.secrets_provider,
                "private_link_service_name": self._nlb.pls_name,
                "private_link_service_resource_group": self._vnet.resource_group_name.apply(
                    lambda rg: f"{rg}-nodepool"
                ),
            }
        )

    def _build_config(self, args: PineconeAzureClusterArgs):
        from config.azure import AzureConfig
        from config.base import NodePoolConfig

        node_pools = []
        if args.node_pools:
            for np in args.node_pools:
                node_pools.append(
                    NodePoolConfig(
                        name=np.name,
                        vm_size=np.vm_size,
                        min_size=np.min_size,
                        max_size=np.max_size,
                        disk_size_gb=np.disk_size_gb,
                        labels=np.labels,
                        taints=np.taints,
                    )
                )
        else:
            node_pools = [
                NodePoolConfig(
                    name="default",
                    vm_size="Standard_D4ps_v6",
                    min_size=1,
                    max_size=10,
                    disk_size_gb=100,
                ),
            ]

        return AzureConfig(
            region=args.region,
            global_env=args.global_env,
            cloud="azure",
            subscription_id=args.subscription_id,
            availability_zones=args.availability_zones,
            vpc_cidr=args.vpc_cidr,
            kubernetes_version=args.kubernetes_version,
            node_pools=node_pools,
            custom_tags=args.tags or {},
        )

    @property
    def provider(self) -> azure_native.Provider:
        """The provider every Azure resource here is created against."""
        return self._azure_provider

    @property
    def environment(self) -> Environment:
        return self._environment

    @property
    def name(self) -> pulumi.Output[str]:
        return self._aks.cluster.name

    @property
    def vnet(self) -> VNet:
        return self._vnet

    @property
    def aks(self) -> AKS:
        return self._aks

    @property
    def storage(self) -> BlobStorage:
        return self._storage

    @property
    def dns(self) -> DNS:
        return self._dns

    @property
    def private_link_service_name(self) -> pulumi.Output[str]:
        return self._nlb.pls_name

    @property
    def private_link_service_resource_group(self) -> pulumi.Output[str]:
        return self._vnet.resource_group_name.apply(lambda rg: f"{rg}-nodepool")
