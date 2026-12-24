import time
import uuid
from typing import Any

import boto3
import pulumi
from pulumi import Output
from pulumi.dynamic import CreateResult, DiffResult, Resource, ResourceProvider

REQUESTS = 3
WAIT_SECONDS = 75 * 60
POLL_SECONDS = 10


def _request_again(acm, refused: dict[str, Any], tags: dict[str, str]) -> str:
    return acm.request_certificate(
        DomainName=refused["DomainName"],
        SubjectAlternativeNames=refused["SubjectAlternativeNames"],
        ValidationMethod="DNS",
        # without a token of its own, ACM answers with the certificate it refused
        IdempotencyToken=uuid.uuid4().hex,
        Tags=[{"Key": key, "Value": value} for key, value in tags.items()],
    )["CertificateArn"]


def wait_until_issued(acm, arn: str, tags: dict[str, str]) -> str:
    """The certificate ACM issued: the given one, or another for the same names if ACM's
    lookup of their CAA records failed. That refusal is final for a certificate, but a new
    request usually passes, and ACM validates it with the same DNS records."""
    deadline = time.time() + WAIT_SECONDS
    requests = 1
    while True:
        certificate = acm.describe_certificate(CertificateArn=arn)["Certificate"]
        status = certificate["Status"]
        if status == "ISSUED":
            return arn
        if status != "PENDING_VALIDATION":
            reason = certificate.get("FailureReason", status)
            if reason != "CAA_ERROR" or requests == REQUESTS:
                raise Exception(
                    f"AWS did not issue the certificate for {certificate['DomainName']}: "
                    f"{reason} ({arn}, request {requests} of at most {REQUESTS})"
                )
            requests += 1
            pulumi.log.info(
                f"AWS could not check the CAA records of {certificate['DomainName']}. "
                f"Requesting the certificate again ({requests} of {REQUESTS})."
            )
            arn = _request_again(acm, certificate, tags)
        elif time.time() >= deadline:
            raise Exception(
                f"AWS did not issue the certificate for {certificate['DomainName']} within "
                f"{WAIT_SECONDS // 60} minutes ({arn})"
            )
        time.sleep(POLL_SECONDS)


class _IssuedCertificateProvider(ResourceProvider):
    def create(self, props: dict[str, Any]) -> CreateResult:
        requested = props["requested_arn"]
        acm = boto3.client("acm", region_name=requested.split(":")[3])
        arn = wait_until_issued(acm, requested, props["tags"])
        return CreateResult(id_=arn, outs={**props, "certificate_arn": arn})

    def diff(self, _id: str, _olds: dict[str, Any], _news: dict[str, Any]) -> DiffResult:
        changed = _olds.get("requested_arn") != _news.get("requested_arn")
        return DiffResult(changes=changed, replaces=["requested_arn"] if changed else [])

    def delete(self, _id: str, _props: dict[str, Any]) -> None:
        # load balancers may still use it
        return None


class IssuedCertificate(Resource):
    certificate_arn: Output[str]

    def __init__(
        self,
        name: str,
        requested_arn: pulumi.Input[str],
        tags: dict[str, str],
        opts: pulumi.ResourceOptions | None = None,
    ):
        super().__init__(
            _IssuedCertificateProvider(),
            name,
            {"certificate_arn": None, "requested_arn": requested_arn, "tags": tags},
            opts,
        )
