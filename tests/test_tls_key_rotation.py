from pathlib import Path

import pulumi_pinecone_byoc
from pulumi_pinecone_byoc.common.cert_manager import ISSUER_ANNOTATIONS

PACKAGE = Path(pulumi_pinecone_byoc.__file__).parent


def test_every_certificate_gets_a_new_key_on_reissue():
    assert ISSUER_ANNOTATIONS["cert-manager.io/private-key-rotation-policy"] == "Always"
    naming_the_issuer = [
        path.relative_to(PACKAGE)
        for path in PACKAGE.rglob("*.py")
        if "cert-manager.io/issuer" in path.read_text()
    ]
    assert naming_the_issuer == [Path("common/cert_manager.py")]
