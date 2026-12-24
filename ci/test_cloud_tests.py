import base64
import json
import subprocess
from json import dumps

import pytest
import requests

from ci import cloud_tests
from ci.cloud_tests import PrivateRuns, app_jwt, inputs_for, wait


@pytest.mark.parametrize(
    ("files", "clouds"),
    [
        (["pulumi_pinecone_byoc/aws/eks.py"], "aws"),
        (["config/gcp.py", "pulumi_pinecone_byoc/azure/aks.py"], "gcp,azure"),
        (["pulumi_pinecone_byoc/common/api.py"], "aws,gcp,azure"),
        (["setup/wizard.py", "README.md"], "aws,gcp,azure"),
    ],
)
def test_changed_files_pick_the_clouds(files, clouds):
    assert inputs_for(files, []) == {
        "cloud": clouds,
        "shapes": "vanilla",
        "windows_client": "false",
    }


def test_a_change_no_cloud_runs_needs_no_test():
    assert inputs_for(["README.md", "ci/cloud_tests.py"], ["bug"]) is None


def test_labels_pick_the_aws_shapes():
    labels = ["test:e2e:byovpc", "test:e2e:private", "test:e2e:windows-client"]
    assert inputs_for(["README.md"], labels) == {
        "cloud": "aws",
        "shapes": "private,byovpc-public",
        "windows_client": "true",
    }


def test_the_jwt_is_signed_by_the_key(tmp_path):
    key, public = tmp_path / "key.pem", tmp_path / "public.pem"
    subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
    subprocess.run(
        ["openssl", "rsa", "-in", key, "-pubout", "-out", public], check=True, capture_output=True
    )

    head, claims, signature = app_jwt("42", key.read_text(), 1000).split(".")

    def decode(part: str) -> bytes:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    assert json.loads(decode(claims)) == {"iat": 940, "exp": 1540, "iss": "42"}
    (tmp_path / "signature").write_bytes(decode(signature))
    subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", public, "-signature", tmp_path / "signature"],
        input=f"{head}.{claims}".encode(),
        check=True,
        capture_output=True,
    )


class Github:
    """Answers the App's calls, with a run that takes `polls` looks to finish."""

    def __init__(self, monkeypatch, polls: int, hiccup: int | None = None):
        self.now = 0.0
        self.polls = polls
        self.hiccup = hiccup
        self.tokens = 0
        self.dispatched: dict = {}
        monkeypatch.setattr(cloud_tests, "app_jwt", lambda *_: "jwt")
        monkeypatch.setattr(cloud_tests.time, "time", lambda: self.now)
        monkeypatch.setattr(cloud_tests.time, "sleep", self.sleep)
        monkeypatch.setattr(cloud_tests.requests, "request", self.request)

    def sleep(self, seconds):
        self.now += seconds

    def request(self, method, url, headers, json: dict | None = None, timeout=None):
        response = requests.Response()
        response.status_code = 200
        response.url = url
        if url.endswith("/installation"):
            body = {"id": 7}
        elif url.endswith("/access_tokens"):
            self.tokens += 1
            body = {"token": f"token-{self.tokens}"}
        elif url.endswith("/dispatches"):
            self.dispatched = json or {}
            body = {"workflow_run_id": 99}
        else:
            assert headers["Authorization"] == f"Bearer token-{self.tokens}"
            self.polls -= 1
            done = self.polls <= 0
            body = {
                "status": "completed" if done else "in_progress",
                "conclusion": "failure" if done else None,
            }
            if self.hiccup:
                response.status_code, self.hiccup = self.hiccup, None
        response._content = dumps(body).encode()
        return response


def test_a_run_longer_than_a_token_is_followed_to_its_end(monkeypatch):
    github = Github(monkeypatch, polls=100, hiccup=502)
    tests = PrivateRuns("owner/private", "42", "key")

    run_id = tests.start({"ref": "abc", "cloud": "aws"})

    assert github.dispatched == {"ref": "main", "inputs": {"ref": "abc", "cloud": "aws"}}
    assert wait(tests, run_id) == "failure"
    assert github.tokens == 3


def test_a_refusal_fails_without_naming_the_repository(monkeypatch):
    Github(monkeypatch, polls=5, hiccup=404)

    with pytest.raises(requests.HTTPError) as error:
        wait(PrivateRuns("owner/private", "42", "key"), 99)

    assert "private" not in str(error.value)
