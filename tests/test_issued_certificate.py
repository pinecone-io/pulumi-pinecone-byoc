import pytest

from pulumi_pinecone_byoc.aws import issued_certificate
from pulumi_pinecone_byoc.aws.issued_certificate import REQUESTS, wait_until_issued

NAMES = ["*.svc.private.cell.example.com", "metrics.private.cell.example.com"]
TAGS = {"Name": "pc-dns-private-cert"}
PENDING, ISSUED = ("PENDING_VALIDATION", None), ("ISSUED", None)
CAA_ERROR = ("FAILED", "CAA_ERROR")


class Acm:
    """Each certificate goes through its own list of (status, failure reason)."""

    def __init__(self, *certificates):
        self.certificates = [list(states) for states in certificates]
        self.requests = []

    def describe_certificate(self, CertificateArn):
        states = self.certificates[int(CertificateArn.removeprefix("arn-"))]
        status, reason = states.pop(0) if len(states) > 1 else states[0]
        certificate = {
            "Status": status,
            "DomainName": NAMES[0],
            "SubjectAlternativeNames": NAMES,
        }
        if reason:
            certificate["FailureReason"] = reason
        return {"Certificate": certificate}

    def request_certificate(self, **request):
        self.requests.append(request)
        return {"CertificateArn": f"arn-{len(self.requests)}"}


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(issued_certificate.time, "time", lambda: now[0])
    monkeypatch.setattr(
        issued_certificate.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
    )


def test_an_issued_certificate_is_kept():
    acm = Acm([PENDING, PENDING, ISSUED])
    assert wait_until_issued(acm, "arn-0", TAGS) == "arn-0"
    assert acm.requests == []


def test_a_failed_caa_lookup_is_answered_with_a_new_request_for_the_same_names():
    acm = Acm([PENDING, CAA_ERROR], [PENDING, CAA_ERROR], [PENDING, ISSUED])
    assert wait_until_issued(acm, "arn-0", TAGS) == "arn-2"
    for request in acm.requests:
        assert request["DomainName"] == NAMES[0]
        assert request["SubjectAlternativeNames"] == NAMES
        assert request["Tags"] == [{"Key": "Name", "Value": "pc-dns-private-cert"}]
    first, second = (request["IdempotencyToken"] for request in acm.requests)
    assert first != second


def test_it_gives_up_after_the_last_request():
    acm = Acm(*[[CAA_ERROR]] * REQUESTS)
    with pytest.raises(Exception, match="CAA_ERROR"):
        wait_until_issued(acm, "arn-0", TAGS)
    assert len(acm.requests) == REQUESTS - 1


def test_any_other_refusal_is_final():
    acm = Acm([("FAILED", "ADDITIONAL_VERIFICATION_REQUIRED")])
    with pytest.raises(Exception, match="ADDITIONAL_VERIFICATION_REQUIRED"):
        wait_until_issued(acm, "arn-0", TAGS)
    assert acm.requests == []


def test_a_certificate_that_stays_pending_times_out():
    with pytest.raises(Exception, match="within 75 minutes"):
        wait_until_issued(Acm([PENDING]), "arn-0", TAGS)
