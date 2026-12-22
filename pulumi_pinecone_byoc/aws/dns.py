import pulumi
import pulumi_aws as aws

from ..common.naming import DNS_CNAMES, PRIVATE_CERTIFICATE_LABEL
from ..common.providers import (
    DelegatedZone,
    DelegatedZoneArgs,
    DelegationAttempt,
    DelegationAttemptArgs,
    DnsDelegation,
    DnsDelegationArgs,
)


class DNS(pulumi.ComponentResource):
    """Built in two steps. The zone, and the wait for a delegation its owner makes, need
    only the cell's name and come before anything expensive. A delegation the control plane
    writes names the environment, so it and the certificates behind it come with
    `certify`, once the cluster has an environment."""

    def __init__(
        self,
        name: str,
        subdomain: pulumi.Input[str],
        fqdn: pulumi.Input[str],
        domain: str,
        pinecone_hosted: bool,
        delegation_wait_seconds: int,
        parent_zone_id: pulumi.Input[str] | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__("pinecone:byoc:DNS", name, None, opts)

        self._name = name
        self._pinecone_hosted = pinecone_hosted
        self._tags = tags = {"pinecone:managed-by": "pulumi"}

        child_opts = pulumi.ResourceOptions(parent=self)

        fqdn = pulumi.Output.from_input(fqdn)

        self.zone = aws.route53.Zone(
            f"{name}-zone",
            name=fqdn,
            force_destroy=True,
            tags={**tags, "Name": f"{name}-zone"},
            opts=child_opts,
        )

        self.delegation: aws.route53.Record | DnsDelegation | None
        if parent_zone_id is not None:
            self.delegation = aws.route53.Record(
                f"{name}-delegation",
                zone_id=parent_zone_id,
                name=fqdn,
                type="NS",
                records=self.zone.name_servers,
                ttl=300,
                allow_overwrite=True,
                opts=pulumi.ResourceOptions(parent=self, depends_on=[self.zone]),
            )
        else:
            self.delegation = None

        if pinecone_hosted:
            self.attempt = None
            self.delegated = None
        else:
            # nobody has been told the records yet only if nothing here wrote them
            self.attempt = (
                None
                if self.delegation is not None
                else DelegationAttempt(
                    f"{name}-delegation-attempt",
                    DelegationAttemptArgs(fqdn=fqdn),
                    opts=pulumi.ResourceOptions(parent=self),
                )
            )
            self.delegated = DelegatedZone(
                f"{name}-delegated",
                DelegatedZoneArgs(
                    fqdn=fqdn,
                    domain=domain,
                    nameservers=self.zone.name_servers,
                    wait_seconds=(
                        delegation_wait_seconds
                        if self.attempt is None
                        else self.attempt.attempts.apply(
                            lambda n: 0 if not n or n <= 1 else delegation_wait_seconds
                        )
                    ),
                ),
                opts=pulumi.ResourceOptions(
                    parent=self,
                    depends_on=[self.delegation] if self.delegation is not None else [self.zone],
                ),
            )

        # create CNAME records pointing to ingress (public ALB)
        # these enable public access to data plane via the internet-facing ALB
        for cname in DNS_CNAMES:
            # use default arg to capture cname value at loop time (avoid closure issue)
            aws.route53.Record(
                f"{name}-{cname.replace('*', 'wildcard').replace('.', '-')}-cname",
                zone_id=self.zone.id,
                name=fqdn.apply(lambda f, c=cname: f"{c}.{f}"),
                type="CNAME",
                records=[fqdn.apply(lambda f: f"ingress.{f}")],
                ttl=300,
                allow_overwrite=True,
                opts=child_opts,
            )

        self._fqdn = fqdn
        self._subdomain = subdomain

    def certify(
        self,
        api_url: pulumi.Input[str],
        environment_id: pulumi.Input[str],
    ) -> None:
        name, fqdn, pinecone_hosted, tags = (
            self._name,
            self._fqdn,
            self._pinecone_hosted,
            self._tags,
        )
        child_opts = pulumi.ResourceOptions(parent=self)

        if self.delegation is None and pinecone_hosted:
            self.delegation = DnsDelegation(
                f"{name}-delegation",
                DnsDelegationArgs(
                    subdomain=self._subdomain,
                    nameservers=self.zone.name_servers,
                    api_url=api_url,
                    environment_id=environment_id,
                ),
                opts=pulumi.ResourceOptions(parent=self, depends_on=[self.zone]),
            )

        delegated = [r for r in (self.delegated or self.delegation,) if r is not None]

        # create ACM certificate - include *.svc subdomain for data plane endpoints
        # wildcard certs only match one level, so we need explicit *.svc.{fqdn}
        self.certificate = aws.acm.Certificate(
            f"{name}-cert",
            domain_name=fqdn.apply(lambda f: f"*.{f}"),
            subject_alternative_names=[
                fqdn,
                fqdn.apply(lambda f: f"*.svc.{f}"),
            ],
            validation_method="DNS",
            tags={**tags, "Name": f"{name}-cert"},
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=delegated,
                retain_on_delete=True,  # cert may be in use by ALBs
            ),
        )

        # create DNS validation records (one per domain in the cert)
        # ACM may reuse the same validation record for multiple domains
        validation_records = []
        for i in range(3):
            validation_record = aws.route53.Record(
                f"{name}-cert-validation-{i}",
                zone_id=self.zone.id,
                name=self.certificate.domain_validation_options[i].resource_record_name,
                type=self.certificate.domain_validation_options[i].resource_record_type,
                records=[self.certificate.domain_validation_options[i].resource_record_value],
                ttl=300,
                allow_overwrite=True,
                opts=child_opts,
            )
            validation_records.append(validation_record)

        # Certificate validation
        self.certificate_validation = aws.acm.CertificateValidation(
            f"{name}-cert-validation",
            certificate_arn=self.certificate.arn,
            validation_record_fqdns=[r.fqdn for r in validation_records],
            opts=pulumi.ResourceOptions(parent=self, depends_on=validation_records),
        )

        # private endpoint certificate - for PrivateLink access
        # these domains use .private suffix pattern
        private_cnames = [f"{c}.private" for c in DNS_CNAMES]
        self._private_dns_domains = [fqdn.apply(lambda f, c=c: f"{c}.{f}") for c in private_cnames]

        self.private_certificate = aws.acm.Certificate(
            f"{name}-private-cert",
            domain_name=(
                self._private_dns_domains[0]
                if pinecone_hosted
                else fqdn.apply(lambda f: f"{PRIVATE_CERTIFICATE_LABEL}.{f}")
            ),
            subject_alternative_names=(
                self._private_dns_domains[1:] if pinecone_hosted else self._private_dns_domains
            ),
            validation_method="DNS",
            tags={**tags, "Name": f"{name}-private-cert"},
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=delegated,
                retain_on_delete=True,
            ),
        )

        # number of unique validation records depends on domain count
        private_validation_records = []
        for i in range(len(private_cnames) + (0 if pinecone_hosted else 1)):
            private_validation_record = aws.route53.Record(
                f"{name}-private-cert-validation-{i}",
                zone_id=self.zone.id,
                name=self.private_certificate.domain_validation_options[i].resource_record_name,
                type=self.private_certificate.domain_validation_options[i].resource_record_type,
                records=[
                    self.private_certificate.domain_validation_options[i].resource_record_value
                ],
                ttl=300,
                allow_overwrite=True,
                opts=child_opts,
            )
            private_validation_records.append(private_validation_record)

        self.private_certificate_validation = aws.acm.CertificateValidation(
            f"{name}-private-cert-validation",
            certificate_arn=self.private_certificate.arn,
            validation_record_fqdns=[r.fqdn for r in private_validation_records],
            opts=pulumi.ResourceOptions(parent=self, depends_on=private_validation_records),
        )

        self.register_outputs(
            {
                "zone_id": self.zone.id,
                "zone_name_servers": self.zone.name_servers,
                "certificate_arn": self.certificate_validation.certificate_arn,
                "private_certificate_arn": self.private_certificate_validation.certificate_arn,
                "fqdn": fqdn,
            }
        )

    @property
    def zone_id(self) -> pulumi.Output[str]:
        return self.zone.id

    @property
    def fqdn(self) -> pulumi.Output[str]:
        return self._fqdn

    @property
    def name_servers(self) -> pulumi.Output:
        return self.zone.name_servers

    @property
    def certificate_arn(self) -> pulumi.Output[str]:
        return self.certificate_validation.certificate_arn

    @property
    def subdomain(self) -> pulumi.Input[str]:
        return self._subdomain

    @property
    def private_certificate_arn(self) -> pulumi.Output[str]:
        return self.private_certificate_validation.certificate_arn

    @property
    def private_dns_domains(self) -> list[pulumi.Output[str]]:
        return self._private_dns_domains
