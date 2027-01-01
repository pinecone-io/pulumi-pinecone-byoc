from types import SimpleNamespace
from typing import cast

import boto3
import pulumi
import pulumi_kubernetes as k8s

from config.aws import AWSConfig
from pulumi_pinecone_byoc.aws.dns import DNS
from pulumi_pinecone_byoc.aws.nlb import NLB
from pulumi_pinecone_byoc.aws.vpc import VPC

ANNOTATION = "alb.ingress.kubernetes.io/"


class Engine(pulumi.runtime.Mocks):
    def __init__(self):
        self.ingresses = {}

    def new_resource(self, args: pulumi.runtime.MockResourceArgs):
        if args.typ == "kubernetes:networking.k8s.io/v1:Ingress":
            metadata = args.inputs["metadata"]
            self.ingresses[metadata["name"]] = metadata["annotations"]
        return f"{args.name}-id", dict(args.inputs)

    def call(self, args: pulumi.runtime.MockCallArgs):
        return {}


class AWS:
    """Answers what NLB polls AWS for: the controller's load balancers and the verified name."""

    def describe_load_balancers(self, **_kwargs):
        return {
            "LoadBalancers": [
                {"LoadBalancerArn": "arn", "DNSName": "alb", "CanonicalHostedZoneId": "Z"}
            ]
        }

    def describe_vpc_endpoint_service_configurations(self, **_kwargs):
        return {"ServiceConfigurations": [{"PrivateDnsNameConfiguration": {"State": "verified"}}]}


def test_every_alb_ingress_names_the_post_quantum_ssl_policy(monkeypatch):
    engine = Engine()
    pulumi.runtime.set_mocks(engine, preview=False)
    monkeypatch.setattr(boto3, "client", lambda *_args, **_kwargs: AWS())

    @pulumi.runtime.test
    def build():
        out = pulumi.Output.from_input
        NLB(
            "pc",
            config=cast(
                AWSConfig,
                SimpleNamespace(
                    region="us-east-2", resource_prefix="pc", tags=lambda **tags: {"a": "b", **tags}
                ),
            ),
            vpc=cast(
                VPC,
                SimpleNamespace(
                    vpc_id=out("vpc"),
                    private_subnet_ids=[out("subnet-1")],
                    public_subnet_ids=[out("subnet-2")],
                ),
            ),
            dns=cast(
                DNS,
                SimpleNamespace(
                    subdomain=out("cell.byoc"),
                    fqdn=out("cell.byoc.example.test"),
                    zone_id=out("Z"),
                    certificate_arn=out("arn:public"),
                    private_certificate_arn=out("arn:private"),
                    private_dns_domains=out(["*.svc.private.cell.byoc.example.test"]),
                ),
            ),
            k8s_provider=k8s.Provider("k8s"),
            cluster_security_group_id=out("sg"),
            cell_name="cell-ab12",
            domain="example.test",
        )

    build()

    assert {
        name: (annotations[f"{ANNOTATION}group.name"], annotations.get(f"{ANNOTATION}ssl-policy"))
        for name, annotations in engine.ingresses.items()
    } == {
        "private-gloo-lb": ("private-pinecone", "ELBSecurityPolicy-TLS13-1-0-PQ-2025-09"),
        "private-gloo-lb-http1": ("private-pinecone", "ELBSecurityPolicy-TLS13-1-0-PQ-2025-09"),
        "gloo-lb": ("pinecone", "ELBSecurityPolicy-TLS13-1-0-PQ-2025-09"),
        "gloo-lb-http1": ("pinecone", "ELBSecurityPolicy-TLS13-1-0-PQ-2025-09"),
    }
