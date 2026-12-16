from types import SimpleNamespace

from pulumi_pinecone_byoc.common.uninstaller import (
    UNINSTALL_POD_ANNOTATIONS,
    image_pull_failure,
    installed_releases,
    job_has_failed,
)


def _status(failed=None, conditions=None):
    return SimpleNamespace(failed=failed, conditions=conditions)


def _condition(type_, status="True"):
    return SimpleNamespace(type=type_, status=status)


def test_a_pod_lost_while_the_job_can_still_retry_is_not_a_failure():
    assert not job_has_failed(_status(failed=1))
    assert not job_has_failed(_status(failed=1, conditions=[]))


def test_the_job_has_failed_once_kubernetes_gives_up_on_it():
    assert job_has_failed(_status(failed=2, conditions=[_condition("Failed")]))


def test_a_cleared_failed_condition_is_not_a_failure():
    assert not job_has_failed(_status(failed=1, conditions=[_condition("Failed", "False")]))


def test_the_autoscaler_may_not_take_the_node_from_under_the_uninstall():
    assert UNINSTALL_POD_ANNOTATIONS == {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"}


def _helm_secret(namespace, release, revision=1):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            namespace=namespace,
            name=f"sh.helm.release.v1.{release}.v{revision}",
            labels={"owner": "helm", "name": release},
        )
    )


def _pod(reason=None, message=None):
    waiting = SimpleNamespace(reason=reason, message=message) if reason else None
    return SimpleNamespace(
        status=SimpleNamespace(
            container_statuses=[SimpleNamespace(state=SimpleNamespace(waiting=waiting))]
        )
    )


def test_a_cluster_holding_only_the_releases_pulumi_installs_has_nothing_to_uninstall():
    secrets = [
        _helm_secret("kube-system", "aws-load-balancer-controller"),
        _helm_secret("kube-system", "cluster-autoscaler", revision=2),
    ]

    assert installed_releases(secrets) == []


def test_a_release_pinetools_installed_is_counted_once_across_revisions():
    secrets = [
        _helm_secret("kube-system", "cluster-autoscaler"),
        _helm_secret("gloo-system", "netstack"),
        _helm_secret("gloo-system", "netstack", revision=2),
        _helm_secret("foundationdb", "fdb-operator"),
    ]

    assert installed_releases(secrets) == ["foundationdb/fdb-operator", "gloo-system/netstack"]


def test_a_release_of_another_name_in_kube_system_counts():
    assert installed_releases([_helm_secret("kube-system", "metrics-server")]) == [
        "kube-system/metrics-server"
    ]


def test_an_image_that_cannot_be_pulled_is_reported():
    message = 'failed to pull image "x:missing": not found'

    assert image_pull_failure([_pod(), _pod("ImagePullBackOff", message)]) == message


def test_a_pod_that_is_starting_or_running_is_no_pull_failure():
    assert image_pull_failure([_pod(), _pod("ContainerCreating")]) is None
    assert image_pull_failure([SimpleNamespace(status=None)]) is None
