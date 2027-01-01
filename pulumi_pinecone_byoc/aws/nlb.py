"""
NLB component for Pinecone BYOC infrastructure.

Creates a Network Load Balancer for private endpoint access.
Architecture: NLB -> Private ALB -> gateway-proxy pods
"""

import contextlib
import time

import pulumi
import pulumi_aws as aws
import pulumi_kubernetes as k8s

from config.aws import AWSConfig

from ..common.cert_manager import ISSUER_ANNOTATIONS
from .dns import DNS
from .vpc import VPC

# https://docs.aws.amazon.com/elasticloadbalancing/latest/APIReference/API_CreateLoadBalancer.html
AWS_ALB_NAME_LIMIT = 32
AWS_TARGET_GROUP_NAME_LIMIT = 32

# Every Ingress of an ALB group must name the same policy, or the controller stops
# reconciling the group.
# https://docs.aws.amazon.com/elasticloadbalancing/latest/application/describe-ssl-policies.html
ALB_SSL_POLICY = "ELBSecurityPolicy-TLS13-1-0-PQ-2025-09"


def _alb_name(subdomain: str) -> str:
    return f"{subdomain.split('.')[0]}-priv-alb"[:AWS_ALB_NAME_LIMIT].strip("-")


def _public_alb_name(subdomain: str) -> str:
    return f"{subdomain.split('.')[0]}-alb"[:AWS_ALB_NAME_LIMIT].strip("-")


class NLB(pulumi.ComponentResource):
    """
    Creates a Network Load Balancer with:
    - Private ALB created via Kubernetes Ingress
    - NLB targeting the private ALB
    - TLS termination at NLB using ACM certificate
    """

    def __init__(
        self,
        name: str,
        config: AWSConfig,
        vpc: VPC,
        dns: DNS,
        k8s_provider: pulumi.ProviderResource,
        cluster_security_group_id: pulumi.Output[str],
        cell_name: pulumi.Input[str],
        domain: str,
        public_access_enabled: bool = True,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__("pinecone:byoc:NLB", name, None, opts)

        wildcard_host = f"*.{domain}"

        self.config = config
        self._cell_name = pulumi.Output.from_input(cell_name)
        self._resource_suffix = self._cell_name.apply(lambda cn: cn[-4:])
        child_opts = pulumi.ResourceOptions(parent=self)

        self.nlb_security_group = aws.ec2.SecurityGroup(
            f"{name}-nlb-sg",
            vpc_id=vpc.vpc_id,
            description=f"Security group for {config.resource_prefix} NLB",
            ingress=[
                aws.ec2.SecurityGroupIngressArgs(
                    protocol="tcp",
                    from_port=443,
                    to_port=443,
                    cidr_blocks=["0.0.0.0/0"],
                    description="HTTPS from anywhere",
                ),
            ],
            egress=[
                aws.ec2.SecurityGroupEgressArgs(
                    protocol="tcp",
                    from_port=443,
                    to_port=443,
                    cidr_blocks=["0.0.0.0/0"],
                    description="HTTPS to ALB",
                ),
            ],
            tags=config.tags(Name=f"{config.resource_prefix}-nlb-sg"),
            opts=child_opts,
        )

        self.alb_security_group = aws.ec2.SecurityGroup(
            f"{name}-private-alb-sg",
            vpc_id=vpc.vpc_id,
            description=f"Security group for {config.resource_prefix} private ALB - only from NLB",
            ingress=[
                aws.ec2.SecurityGroupIngressArgs(
                    protocol="tcp",
                    from_port=443,
                    to_port=443,
                    security_groups=[self.nlb_security_group.id],
                    description="HTTPS from NLB only",
                ),
            ],
            egress=[
                aws.ec2.SecurityGroupEgressArgs(
                    protocol="-1",
                    from_port=0,
                    to_port=0,
                    cidr_blocks=["0.0.0.0/0"],
                    description="All outbound traffic",
                ),
            ],
            tags=config.tags(Name=f"{config.resource_prefix}-private-alb-sg"),
            opts=child_opts,
        )

        tls_secret_name = pulumi.Output.from_input(dns.subdomain).apply(
            lambda s: f"{s.split('.')[0]}-tls"
        )

        tags_str = ",".join(f"{k}={v}" for k, v in config.tags().items())

        private_subnets = pulumi.Output.all(*vpc.private_subnet_ids).apply(
            lambda ids: ",".join(str(subnet_id) for subnet_id in ids)
        )
        public_subnets = pulumi.Output.all(*vpc.public_subnet_ids).apply(
            lambda ids: ",".join(str(subnet_id) for subnet_id in ids)
        )

        def _base_annotations(cert_arn: str, subdomain: str, subnets: str) -> dict:
            return {
                "kubernetes.io/ingress.class": "alb",
                **ISSUER_ANNOTATIONS,
                "alb.ingress.kubernetes.io/group.name": "private-pinecone",
                "alb.ingress.kubernetes.io/load-balancer-name": _alb_name(subdomain),
                "alb.ingress.kubernetes.io/scheme": "internal",
                "alb.ingress.kubernetes.io/subnets": subnets,
                "alb.ingress.kubernetes.io/target-type": "ip",
                "alb.ingress.kubernetes.io/healthcheck-path": "/",
                "alb.ingress.kubernetes.io/healthcheck-protocol": "HTTPS",
                "alb.ingress.kubernetes.io/backend-protocol": "HTTPS",
                "alb.ingress.kubernetes.io/listen-ports": '[{"HTTPS": 443}]',
                "alb.ingress.kubernetes.io/ssl-policy": ALB_SSL_POLICY,
                "alb.ingress.kubernetes.io/certificate-arn": cert_arn,
                "external-dns.alpha.kubernetes.io/ingress-hostname-source": "annotation-only",
                "alb.ingress.kubernetes.io/tags": tags_str,
            }

        def build_http2_annotations(cert_arn: str, subdomain: str, subnets: str, fqdn: str) -> dict:
            return {
                **_base_annotations(cert_arn, subdomain, subnets),
                "alb.ingress.kubernetes.io/backend-protocol-version": "HTTP2",
                "alb.ingress.kubernetes.io/conditions.gateway-proxy": '[{"field":"http-header","httpHeaderConfig":{"httpHeaderName": "Content-Type", "values":["application/grpc"]}}]',
                "external-dns.alpha.kubernetes.io/hostname": f"private-ingress.{fqdn}",
                "alb.ingress.kubernetes.io/group.order": "1",
            }

        http2_annotations = pulumi.Output.all(
            dns.private_certificate_arn, dns.subdomain, private_subnets, dns.fqdn
        ).apply(lambda args: build_http2_annotations(*args))

        # private ingress for HTTP2/gRPC traffic
        private_lb_http2 = k8s.networking.v1.Ingress(
            f"{name}-private-gloo-lb",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="private-gloo-lb",
                namespace="gloo-system",
                annotations=http2_annotations,
            ),
            spec=k8s.networking.v1.IngressSpecArgs(
                rules=[
                    k8s.networking.v1.IngressRuleArgs(
                        host=wildcard_host,
                        http=k8s.networking.v1.HTTPIngressRuleValueArgs(
                            paths=[
                                k8s.networking.v1.HTTPIngressPathArgs(
                                    path="/",
                                    path_type="Prefix",
                                    backend=k8s.networking.v1.IngressBackendArgs(
                                        service=k8s.networking.v1.IngressServiceBackendArgs(
                                            name="gateway-proxy",
                                            port=k8s.networking.v1.ServiceBackendPortArgs(
                                                number=443,
                                            ),
                                        ),
                                    ),
                                ),
                            ],
                        ),
                    ),
                ],
                tls=[
                    k8s.networking.v1.IngressTLSArgs(
                        hosts=dns.private_dns_domains,
                        secret_name=tls_secret_name,
                    ),
                ],
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=k8s_provider,
                delete_before_replace=True,
            ),
        )

        def build_http1_annotations(cert_arn: str, subdomain: str, subnets: str) -> dict:
            return {
                **_base_annotations(cert_arn, subdomain, subnets),
                "alb.ingress.kubernetes.io/backend-protocol-version": "HTTP1",
                "alb.ingress.kubernetes.io/group.order": "2",
            }

        http1_annotations = pulumi.Output.all(
            dns.private_certificate_arn, dns.subdomain, private_subnets
        ).apply(lambda args: build_http1_annotations(*args))

        # private ingress for HTTP1 traffic
        private_lb_http1 = k8s.networking.v1.Ingress(
            f"{name}-private-gloo-lb-http1",
            metadata=k8s.meta.v1.ObjectMetaArgs(
                name="private-gloo-lb-http1",
                namespace="gloo-system",
                annotations=http1_annotations,
            ),
            spec=k8s.networking.v1.IngressSpecArgs(
                rules=[
                    k8s.networking.v1.IngressRuleArgs(
                        http=k8s.networking.v1.HTTPIngressRuleValueArgs(
                            paths=[
                                k8s.networking.v1.HTTPIngressPathArgs(
                                    path="/",
                                    path_type="Exact",
                                    backend=k8s.networking.v1.IngressBackendArgs(
                                        service=k8s.networking.v1.IngressServiceBackendArgs(
                                            name="gateway-proxy",
                                            port=k8s.networking.v1.ServiceBackendPortArgs(
                                                number=443,
                                            ),
                                        ),
                                    ),
                                ),
                            ],
                        ),
                    ),
                    k8s.networking.v1.IngressRuleArgs(
                        host=wildcard_host,
                        http=k8s.networking.v1.HTTPIngressRuleValueArgs(
                            paths=[
                                k8s.networking.v1.HTTPIngressPathArgs(
                                    path="/",
                                    path_type="Prefix",
                                    backend=k8s.networking.v1.IngressBackendArgs(
                                        service=k8s.networking.v1.IngressServiceBackendArgs(
                                            name="gateway-proxy",
                                            port=k8s.networking.v1.ServiceBackendPortArgs(
                                                number=443,
                                            ),
                                        ),
                                    ),
                                ),
                            ],
                        ),
                    ),
                ],
                tls=[
                    k8s.networking.v1.IngressTLSArgs(
                        hosts=dns.private_dns_domains,
                        secret_name=tls_secret_name,
                    ),
                ],
            ),
            opts=pulumi.ResourceOptions(
                parent=self,
                provider=k8s_provider,
                delete_before_replace=True,
                depends_on=[private_lb_http2],
            ),
        )

        # target group for the private ALB
        self.target_group = aws.lb.TargetGroup(
            f"{name}-alb-tg",
            name=self._cell_name.apply(lambda cn: f"{cn}-tg"[:AWS_TARGET_GROUP_NAME_LIMIT]),
            target_type="alb",
            port=443,
            protocol="TCP",
            vpc_id=vpc.vpc_id,
            health_check=aws.lb.TargetGroupHealthCheckArgs(
                enabled=True,
                port="traffic-port",
                protocol="HTTPS",
            ),
            tags=self._cell_name.apply(lambda cn: config.tags(Name=f"{cn}-alb-tg")),
            opts=child_opts,
        )

        # wait for private ALB to be created and attach it to target group
        # the ALB is created by the AWS Load Balancer Controller when ingress is applied
        def get_private_alb_arn(_ingress_status, subdomain: str):
            """Wait for private ALB and return its ARN."""
            import boto3

            elbv2 = boto3.client("elbv2", region_name=config.region)
            alb_name = _alb_name(subdomain)
            for _ in range(30):
                try:
                    resp = elbv2.describe_load_balancers(Names=[alb_name])
                    albs = resp.get("LoadBalancers", [])
                    if albs:
                        return albs[0]["LoadBalancerArn"]
                except Exception:
                    pass
                pulumi.log.info(f"Waiting for private ALB {alb_name}...")
                time.sleep(10)
            raise Exception(f"Failed to find private ALB {alb_name}")

        private_alb_arn = pulumi.Output.all(
            private_lb_http2.status, private_lb_http1.status, dns.subdomain
        ).apply(lambda args: get_private_alb_arn(args[0], args[2]))

        aws.lb.TargetGroupAttachment(
            f"{name}-tg-attachment",
            target_group_arn=self.target_group.arn,
            target_id=private_alb_arn,
            port=443,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[private_lb_http2, private_lb_http1],
            ),
        )

        self.nlb = aws.lb.LoadBalancer(
            f"{name}-nlb",
            name=self._resource_suffix.apply(lambda s: f"{config.resource_prefix}-nlb-{s}"),
            internal=True,
            load_balancer_type="network",
            subnets=vpc.private_subnet_ids,
            security_groups=[self.nlb_security_group.id],
            enable_cross_zone_load_balancing=True,
            tags=config.tags(Name=f"{config.resource_prefix}-nlb"),
            opts=child_opts,
        )

        # TCP Listener (TLS termination happens at private ALB)
        self.listener = aws.lb.Listener(
            f"{name}-listener",
            load_balancer_arn=self.nlb.arn,
            port=443,
            protocol="TCP",
            default_actions=[
                aws.lb.ListenerDefaultActionArgs(
                    type="forward",
                    target_group_arn=self.target_group.arn,
                ),
            ],
            tags=config.tags(Name=f"{config.resource_prefix}-listener"),
            opts=child_opts,
        )

        # PrivateLink setup for private endpoint access
        # consumers create VPC endpoints to this service and get DNS resolution via PrivateLink
        self.vpc_endpoint_service = aws.ec2.VpcEndpointService(
            f"{name}-vpces",
            acceptance_required=False,
            allowed_principals=["*"],
            network_load_balancer_arns=[self.nlb.arn],
            private_dns_name=dns.fqdn.apply(lambda f: f"*.private.{f}"),
            opts=child_opts,
        )

        record_name = self.vpc_endpoint_service.private_dns_name_configurations.apply(
            lambda configs: str(configs[0].name) if configs else ""
        )
        record_value = self.vpc_endpoint_service.private_dns_name_configurations.apply(
            lambda configs: str(configs[0].value) if configs else ""
        )

        txt_record = aws.route53.Record(
            f"{name}-privatelink-dns-verification",
            zone_id=dns.zone_id,
            name=pulumi.Output.all(record_name, dns.fqdn).apply(
                lambda args: f"{args[0]}.{args[1]}" if args[0] else ""
            ),
            records=[record_value],
            type="TXT",
            ttl=1800,
            opts=child_opts,
        )

        # wait for domain verification before creating VPC endpoint with private DNS
        # AWS verifies the TXT record asynchronously, so we poll until verified
        def wait_for_domain_verification(args) -> str:
            service_id, service_name, private_dns_name, _txt_fqdn = (
                args  # _txt_fqdn ensures TXT record is created first
            )
            import boto3

            ec2 = boto3.client("ec2", region_name=config.region)

            resp = ec2.describe_vpc_endpoint_service_configurations(ServiceIds=[service_id])
            configs = resp.get("ServiceConfigurations", [])
            if configs:
                state = configs[0].get("PrivateDnsNameConfiguration", {}).get("State", "")
                if state == "verified":
                    pulumi.log.info(f"{private_dns_name} already verified for {service_id}")
                    return service_name

            pulumi.log.info(
                f"Waiting 60s for {private_dns_name} to propagate before verification..."
            )
            time.sleep(60)

            # AWS verifies the TXT record asynchronously and has taken well over
            # 20 minutes on a fresh zone; a `failed` state only means the record
            # was not visible yet, so it is retried rather than treated as final.
            deadline = time.monotonic() + 45 * 60
            attempt = 0
            while time.monotonic() < deadline:
                if attempt % 6 == 0:
                    with contextlib.suppress(Exception):
                        ec2.start_vpc_endpoint_service_private_dns_verification(
                            ServiceId=service_id
                        )
                attempt += 1
                resp = ec2.describe_vpc_endpoint_service_configurations(ServiceIds=[service_id])
                configs = resp.get("ServiceConfigurations", [])
                if configs:
                    dns_configs = configs[0].get("PrivateDnsNameConfiguration", {})
                    state = dns_configs.get("State", "")
                    if state == "verified":
                        pulumi.log.info(f"{private_dns_name} verified for {service_id}")
                        return service_name
                    pulumi.log.info(
                        f"Waiting for {private_dns_name} ({state})... attempt {attempt}"
                    )
                time.sleep(20)
            raise Exception(f"Timeout waiting for {private_dns_name} to verify ({service_id})")

        # service_name that only resolves after domain verification completes
        # include txt_record.fqdn to ensure TXT record is created before we start waiting
        verified_service_name = pulumi.Output.all(
            self.vpc_endpoint_service.id,
            self.vpc_endpoint_service.service_name,
            self.vpc_endpoint_service.private_dns_name,
            txt_record.fqdn,
        ).apply(wait_for_domain_verification)

        # VPC Endpoint for internal access (integration tests, SLI checkers)
        # this allows pods in the cluster to access *.svc.private.* via PrivateLink
        self.vpc_endpoint = aws.ec2.VpcEndpoint(
            f"{name}-vpce-internal",
            service_name=verified_service_name,
            vpc_endpoint_type="Interface",
            vpc_id=vpc.vpc_id,
            subnet_ids=vpc.private_subnet_ids,
            security_group_ids=[cluster_security_group_id],
            private_dns_enabled=True,
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[self.vpc_endpoint_service],
                custom_timeouts=pulumi.CustomTimeouts(create="15m"),
            ),
        )

        # public ALB for internet-facing access (when public access is enabled)
        if public_access_enabled:

            def build_public_http2_annotations(cert_arn: str, subdomain: str, subnets: str) -> dict:
                return {
                    "kubernetes.io/ingress.class": "alb",
                    "alb.ingress.kubernetes.io/group.name": "pinecone",
                    "alb.ingress.kubernetes.io/load-balancer-name": _public_alb_name(subdomain),
                    "alb.ingress.kubernetes.io/scheme": "internet-facing",
                    "alb.ingress.kubernetes.io/subnets": subnets,
                    "alb.ingress.kubernetes.io/target-type": "ip",
                    "alb.ingress.kubernetes.io/healthcheck-path": "/",
                    "alb.ingress.kubernetes.io/healthcheck-protocol": "HTTPS",
                    "alb.ingress.kubernetes.io/backend-protocol-version": "HTTP2",
                    "alb.ingress.kubernetes.io/backend-protocol": "HTTPS",
                    "alb.ingress.kubernetes.io/listen-ports": '[{"HTTPS": 443}]',
                    "alb.ingress.kubernetes.io/ssl-policy": ALB_SSL_POLICY,
                    "alb.ingress.kubernetes.io/conditions.gateway-proxy": '[{"field":"http-header","httpHeaderConfig":{"httpHeaderName": "Content-Type", "values":["application/grpc"]}}]',
                    "alb.ingress.kubernetes.io/certificate-arn": cert_arn,
                    "alb.ingress.kubernetes.io/tags": tags_str,
                    "alb.ingress.kubernetes.io/group.order": "1",
                    "external-dns.alpha.kubernetes.io/ingress-hostname-source": "annotation-only",
                }

            public_http2_annotations = pulumi.Output.all(
                dns.certificate_arn, dns.subdomain, public_subnets
            ).apply(lambda args: build_public_http2_annotations(*args))

            public_lb_http2 = k8s.networking.v1.Ingress(
                f"{name}-public-gloo-lb",
                metadata=k8s.meta.v1.ObjectMetaArgs(
                    name="gloo-lb",
                    namespace="gloo-system",
                    annotations=public_http2_annotations,
                ),
                spec=k8s.networking.v1.IngressSpecArgs(
                    rules=[
                        k8s.networking.v1.IngressRuleArgs(
                            host=wildcard_host,
                            http=k8s.networking.v1.HTTPIngressRuleValueArgs(
                                paths=[
                                    k8s.networking.v1.HTTPIngressPathArgs(
                                        path="/",
                                        path_type="Prefix",
                                        backend=k8s.networking.v1.IngressBackendArgs(
                                            service=k8s.networking.v1.IngressServiceBackendArgs(
                                                name="gateway-proxy",
                                                port=k8s.networking.v1.ServiceBackendPortArgs(
                                                    number=443,
                                                ),
                                            ),
                                        ),
                                    ),
                                ],
                            ),
                        ),
                    ],
                    tls=[
                        k8s.networking.v1.IngressTLSArgs(
                            hosts=[
                                dns.fqdn.apply(lambda f: f"*.svc.{f}"),
                                dns.fqdn.apply(lambda f: f"ingress.{f}"),
                                dns.fqdn.apply(lambda f: f"prometheus.{f}"),
                                dns.fqdn.apply(lambda f: f"metrics.{f}"),
                            ],
                            secret_name=tls_secret_name,
                        ),
                    ],
                ),
                opts=pulumi.ResourceOptions(
                    parent=self,
                    provider=k8s_provider,
                    delete_before_replace=True,
                ),
            )

            def build_public_http1_annotations(cert_arn: str, subdomain: str, subnets: str) -> dict:
                return {
                    "kubernetes.io/ingress.class": "alb",
                    "alb.ingress.kubernetes.io/group.name": "pinecone",
                    "alb.ingress.kubernetes.io/load-balancer-name": _public_alb_name(subdomain),
                    "alb.ingress.kubernetes.io/scheme": "internet-facing",
                    "alb.ingress.kubernetes.io/subnets": subnets,
                    "alb.ingress.kubernetes.io/target-type": "ip",
                    "alb.ingress.kubernetes.io/healthcheck-path": "/",
                    "alb.ingress.kubernetes.io/healthcheck-protocol": "HTTPS",
                    "alb.ingress.kubernetes.io/backend-protocol-version": "HTTP1",
                    "alb.ingress.kubernetes.io/backend-protocol": "HTTPS",
                    "alb.ingress.kubernetes.io/listen-ports": '[{"HTTPS": 443}]',
                    "alb.ingress.kubernetes.io/ssl-policy": ALB_SSL_POLICY,
                    "alb.ingress.kubernetes.io/certificate-arn": cert_arn,
                    "alb.ingress.kubernetes.io/tags": tags_str,
                    "alb.ingress.kubernetes.io/group.order": "2",
                    "external-dns.alpha.kubernetes.io/ingress-hostname-source": "annotation-only",
                }

            public_http1_annotations = pulumi.Output.all(
                dns.certificate_arn, dns.subdomain, public_subnets
            ).apply(lambda args: build_public_http1_annotations(*args))

            public_lb_http1 = k8s.networking.v1.Ingress(
                f"{name}-public-gloo-lb-http1",
                metadata=k8s.meta.v1.ObjectMetaArgs(
                    name="gloo-lb-http1",
                    namespace="gloo-system",
                    annotations=public_http1_annotations,
                ),
                spec=k8s.networking.v1.IngressSpecArgs(
                    rules=[
                        k8s.networking.v1.IngressRuleArgs(
                            host=wildcard_host,
                            http=k8s.networking.v1.HTTPIngressRuleValueArgs(
                                paths=[
                                    k8s.networking.v1.HTTPIngressPathArgs(
                                        path="/",
                                        path_type="Prefix",
                                        backend=k8s.networking.v1.IngressBackendArgs(
                                            service=k8s.networking.v1.IngressServiceBackendArgs(
                                                name="gateway-proxy",
                                                port=k8s.networking.v1.ServiceBackendPortArgs(
                                                    number=443,
                                                ),
                                            ),
                                        ),
                                    ),
                                ],
                            ),
                        ),
                    ],
                    tls=[
                        k8s.networking.v1.IngressTLSArgs(
                            hosts=[
                                dns.fqdn.apply(lambda f: f"*.svc.{f}"),
                                dns.fqdn.apply(lambda f: f"ingress.{f}"),
                                dns.fqdn.apply(lambda f: f"prometheus.{f}"),
                                dns.fqdn.apply(lambda f: f"metrics.{f}"),
                            ],
                            secret_name=tls_secret_name,
                        ),
                    ],
                ),
                opts=pulumi.ResourceOptions(
                    parent=self,
                    provider=k8s_provider,
                    delete_before_replace=True,
                    depends_on=[public_lb_http2],
                ),
            )

            def get_public_alb_info(_ingress_status, subdomain: str):
                """Wait for public ALB and return its DNS name and hosted zone ID."""
                import boto3

                elbv2 = boto3.client("elbv2", region_name=config.region)
                alb_name = _public_alb_name(subdomain)
                for _ in range(30):
                    try:
                        resp = elbv2.describe_load_balancers(Names=[alb_name])
                        albs = resp.get("LoadBalancers", [])
                        if albs:
                            return (
                                albs[0]["DNSName"],
                                albs[0]["CanonicalHostedZoneId"],
                            )
                    except Exception:
                        pass
                    pulumi.log.info(f"Waiting for public ALB {alb_name}...")
                    time.sleep(10)
                raise Exception(f"Failed to find public ALB {alb_name}")

            public_alb_info = pulumi.Output.all(
                public_lb_http2.status, public_lb_http1.status, dns.subdomain
            ).apply(lambda args: get_public_alb_info(args[0], args[2]))

            public_alb_dns = public_alb_info.apply(lambda info: info[0])
            public_alb_zone_id = public_alb_info.apply(lambda info: info[1])

            # Route53 ALIAS record: ingress.{fqdn} -> public ALB
            aws.route53.Record(
                f"{name}-public-alb-alias",
                zone_id=dns.zone_id,
                name=dns.fqdn.apply(lambda f: f"ingress.{f}"),
                type="A",
                aliases=[
                    aws.route53.RecordAliasArgs(
                        name=public_alb_dns,
                        zone_id=public_alb_zone_id,
                        evaluate_target_health=True,
                    ),
                ],
                opts=child_opts,
            )

        self.register_outputs(
            {
                "nlb_arn": self.nlb.arn,
                "nlb_dns_name": self.nlb.dns_name,
                "target_group_arn": self.target_group.arn,
                "private_alb_security_group_id": self.alb_security_group.id,
                "vpc_endpoint_service_name": self.vpc_endpoint_service.service_name,
            }
        )

    @property
    def nlb_arn(self) -> pulumi.Output[str]:
        return self.nlb.arn

    @property
    def nlb_dns_name(self) -> pulumi.Output[str]:
        return self.nlb.dns_name

    @property
    def target_group_arn(self) -> pulumi.Output[str]:
        return self.target_group.arn
