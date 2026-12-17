import socket

import pytest

from pulumi_pinecone_byoc.common.providers import RetiredApiKeyProvider

EARLIER_API_KEY_STATE = {
    "project_id": "earlier-sli-project",
    "key_id": "earlier-key",
    "value": "earlier-secret",
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("RetiredApiKeyProvider must not call the API")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def test_deleting_it_never_deletes_the_earlier_sli_project():
    assert RetiredApiKeyProvider().delete("earlier-sli-project", EARLIER_API_KEY_STATE) is None


def test_an_earlier_installers_state_is_never_replaced():
    diff = RetiredApiKeyProvider().diff("earlier-sli-project", EARLIER_API_KEY_STATE, {})

    assert not diff.changes
    assert not diff.replaces
