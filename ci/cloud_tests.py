"""Start the cloud tests for a pull request in their private repository, and wait for the result."""

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from fnmatch import fnmatch

import requests

API = "https://api.github.com"
WORKFLOW = "e2e.yaml"
POLL_SECONDS = 60
# an installation token lasts an hour, less than most runs
TOKEN_SECONDS = 45 * 60

CLOUDS = ("aws", "gcp", "azure")
SHARED_PATHS = (
    "pulumi_pinecone_byoc/common/*",
    "config/base.py",
    "config/__init__.py",
    "setup/wizard.py",
)
LABEL_PREFIX = "test:e2e:"
SHAPE_OF_LABEL = {
    "vanilla": "vanilla",
    "private": "private",
    "byovpc": "byovpc-public",
    "byovpc-private": "byovpc-private",
    "byosubnet": "byosubnet-public",
    "byosubnet-private": "byosubnet-private",
    "byodns": "byodns-public",
    "byodns-private": "byodns-private",
}
WINDOWS_LABEL = "windows-client"


def inputs_for(files: list[str], labels: list[str]) -> dict[str, str] | None:
    """The run's inputs, or None when nothing the pull request changes needs a cloud."""
    asked = [label.removeprefix(LABEL_PREFIX) for label in labels if label.startswith(LABEL_PREFIX)]
    shapes = [shape for label, shape in SHAPE_OF_LABEL.items() if label in asked]
    windows = WINDOWS_LABEL in asked

    def touched(cloud: str) -> bool:
        paths = (*SHARED_PATHS, f"pulumi_pinecone_byoc/{cloud}/*", f"config/{cloud}.py")
        return any(fnmatch(file, path) for file in files for path in paths)

    clouds = [c for c in CLOUDS if touched(c) or (c == "aws" and (shapes or windows))]
    if not clouds:
        return None
    return {
        "cloud": ",".join(clouds),
        "shapes": ",".join(shapes or ["vanilla"]),
        "windows_client": str(windows).lower(),
    }


def changed_files(pull_request: dict) -> list[str]:
    files: list[str] = []
    page = 1
    while True:
        response = requests.get(
            f"{pull_request['url']}/files",
            params={"per_page": 100, "page": page},
            headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"},
            timeout=30,
        )
        response.raise_for_status()
        batch = response.json()
        files += [
            name for f in batch for name in (f["filename"], f.get("previous_filename")) if name
        ]
        if len(batch) < 100:
            return files
        page += 1


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def app_jwt(app_id: str, private_key: str, now: int) -> str:
    claims = {"iat": now - 60, "exp": now + 540, "iss": app_id}
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    signed = head + b"." + _b64(json.dumps(claims).encode())
    with tempfile.NamedTemporaryFile("w") as key:
        key.write(private_key)
        key.flush()
        signature = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key.name],
            input=signed,
            capture_output=True,
            check=True,
        ).stdout
    return (signed + b"." + _b64(signature)).decode()


class PrivateRuns:
    def __init__(self, name: str, app_id: str, private_key: str):
        self.name = name
        self.app_id = app_id
        self.private_key = private_key
        self.token = ""
        self.token_until = 0.0

    def _send(self, method: str, path: str, token: str, body: dict | None = None) -> dict:
        response = requests.request(
            method,
            f"{API}/{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2026-03-10",
            },
            json=body,
            timeout=30,
        )
        if not response.ok:
            # requests' own message carries the URL, and this log is public
            raise requests.HTTPError(f"GitHub answered {response.status_code}", response=response)
        return response.json()

    def _token(self) -> str:
        if time.time() >= self.token_until:
            jwt = app_jwt(self.app_id, self.private_key, int(time.time()))
            installation = self._send("GET", f"repos/{self.name}/installation", jwt)
            self.token = self._send(
                "POST", f"app/installations/{installation['id']}/access_tokens", jwt
            )["token"]
            self.token_until = time.time() + TOKEN_SECONDS
        return self.token

    def start(self, inputs: dict[str, str]) -> int:
        path = f"repos/{self.name}/actions/workflows/{WORKFLOW}/dispatches"
        body = {"ref": "main", "inputs": inputs}
        return self._send("POST", path, self._token(), body)["workflow_run_id"]

    def conclusion(self, run_id: int) -> str | None:
        run = self._send("GET", f"repos/{self.name}/actions/runs/{run_id}", self._token())
        return run["conclusion"] if run["status"] == "completed" else None


def wait(tests: PrivateRuns, run_id: int) -> str:
    while True:
        try:
            conclusion = tests.conclusion(run_id)
        except (requests.ConnectionError, requests.Timeout):
            conclusion = None
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code < 500:
                raise
            conclusion = None
        if conclusion:
            return conclusion
        time.sleep(POLL_SECONDS)


def main() -> int:
    with open(os.environ["GITHUB_EVENT_PATH"]) as f:
        pull_request = json.load(f)["pull_request"]
    head_repository = pull_request["head"]["repo"]
    if head_repository is None or head_repository["id"] != pull_request["base"]["repo"]["id"]:
        print("Cloud tests do not run for a fork. A maintainer runs them from a branch here.")
        return 0

    inputs = inputs_for(
        changed_files(pull_request), [label["name"] for label in pull_request["labels"]]
    )
    if inputs is None:
        print("Nothing in this pull request needs a cloud test.")
        return 0

    tests = PrivateRuns(
        os.environ["CLOUD_TESTS_REPOSITORY"],
        os.environ["CLOUD_TESTS_APP_ID"],
        os.environ["CLOUD_TESTS_APP_KEY"],
    )
    run_id = tests.start({"ref": pull_request["head"]["sha"], **inputs})
    print(f"Started run {run_id}: {inputs['cloud']}", flush=True)
    conclusion = wait(tests, run_id)
    print(f"Run {run_id}: {conclusion}")
    return 0 if conclusion == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
