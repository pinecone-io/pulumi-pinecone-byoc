import pytest

from pulumi_pinecone_byoc.common.pinetools import K8S_MAX_JOB_NAME_LENGTH, _job_name


@pytest.mark.parametrize(
    "version, name",
    [
        ("main-0516f1f", "pinetools-install-main-0516f1f"),
        ("v1.2.3", "pinetools-install-v123"),
    ],
)
def test_a_version_that_fits_keeps_its_name(version, name):
    assert _job_name(version) == name


def test_a_long_version_is_cut_to_a_valid_label():
    name = _job_name("ilia-byoc-integration-tests-dd-api-key-9df7c72")
    assert len(name) <= K8S_MAX_JOB_NAME_LENGTH
    assert name.startswith("pinetools-install-ilia-byoc-integration")
    assert not name.endswith("-")


def test_long_versions_that_share_a_prefix_get_different_names():
    prefix = "a-branch-name-long-enough-to-push-past-the-label-limit"
    assert _job_name(f"{prefix}-1111111") != _job_name(f"{prefix}-2222222")
