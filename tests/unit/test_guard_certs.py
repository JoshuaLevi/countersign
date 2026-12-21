"""The guard's own certificate, and the address it is made for."""

from __future__ import annotations

import ipaddress
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from countersign.guard.certs import (
    CertificateError,
    make_certificates,
    own_address,
    read_certificates,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)


def test_the_certificate_is_for_the_addresses_given_and_signed_by_the_ca(tmp_path: Path) -> None:
    made = make_certificates(tmp_path / "tls", ("192.0.2.10", "host.docker.internal"), NOW)
    ca = x509.load_pem_x509_certificate(made.ca_cert.read_bytes())
    server = x509.load_pem_x509_certificate(made.server_cert.read_bytes())
    server.verify_directly_issued_by(ca)
    names = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("192.0.2.10")]
    assert names.get_values_for_type(x509.DNSName) == ["host.docker.internal"]
    assert not server.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    key = load_pem_private_key(made.server_key.read_bytes(), None)
    assert key.public_key() == server.public_key()


def test_the_key_is_private_and_the_ca_key_is_never_written(tmp_path: Path) -> None:
    made = make_certificates(tmp_path / "tls", ("127.0.0.1",), NOW)
    assert stat.S_IMODE(made.server_key.stat().st_mode) == 0o600
    assert sorted(path.name for path in (tmp_path / "tls").iterdir()) == ["ca.crt", "server.crt", "server.key"]
    assert read_certificates(tmp_path / "tls") == made


def test_missing_files_and_bad_addresses_are_reported(tmp_path: Path) -> None:
    with pytest.raises(CertificateError, match="guard-setup"):
        read_certificates(tmp_path)
    for names in ((), ("not a name",), ("",)):
        with pytest.raises(CertificateError):
            make_certificates(tmp_path / "x", names, NOW)


def test_the_own_address_is_one_that_containers_can_reach() -> None:
    address = ipaddress.ip_address(own_address())
    assert not address.is_loopback and not address.is_unspecified
