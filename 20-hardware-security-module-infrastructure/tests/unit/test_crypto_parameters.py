"""
Static checks on key sizes and TLS group configuration in the shell and
Python tooling. These read source files only; no hardware or network needed.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

CERT_SCRIPTS = [
    ROOT / "generate_mtls_certs.sh",
    ROOT / "terraform/modules/api-gateway/templates/generate_mtls_certs.sh",
]


@pytest.mark.parametrize("script", CERT_SCRIPTS, ids=lambda p: p.name)
def test_key_size_default_is_at_least_3072(script):
    text = script.read_text()
    match = re.search(r"^KEY_SIZE=\$\{KEY_SIZE:-(\d+)\}", text, re.MULTILINE)
    assert match, "KEY_SIZE default not found"
    assert int(match.group(1)) >= 3072


def test_network_mtls_setup_has_no_small_rsa_keys():
    text = (ROOT / "network_mtls_setup.sh").read_text()
    sizes = [int(n) for n in re.findall(r"openssl genrsa [^\n]*?(\d{4})\s*$", text, re.MULTILINE)]
    assert sizes, "no genrsa calls found"
    assert all(size >= 3072 for size in sizes)


def test_network_mtls_setup_tls_config():
    text = (ROOT / "network_mtls_setup.sh").read_text()
    # These GCM suites do not exist, nginx would reject them on TLS 1.2.
    assert "AES256-GCM-SHA512" not in text
    assert re.search(r"ssl_protocols TLSv1\.3;", text)
    assert "ssl_ecdh_curve" in text
    # The hybrid group is only offered behind the OpenSSL 3.5 detection.
    assert 'hybrid="X25519MLKEM768:X25519:prime256v1"' in text
    assert 'classic="X25519:prime256v1"' in text


def test_yubihsm_rsa_keys_use_3072():
    text = (ROOT / "yubihsm_key_hierarchy.py").read_text()
    assert "ALGORITHM.RSA_2048" not in text
    assert "ALGORITHM.RSA_3072" in text


def test_yubihsm_rsa_3072_constant_exists():
    defs = pytest.importorskip("yubihsm.defs")
    assert hasattr(defs.ALGORITHM, "RSA_3072")
