"""A certificate for the guard's own address.

OpenShell only talks to a remote guard over TLS. The certificate authority made
here signs one certificate and is then forgotten: its key is never written.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

VALID_DAYS = 90
RENEW_BEFORE = timedelta(days=30)
CLOCK_DRIFT = timedelta(minutes=5)
HOST_NAME = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
KEY_MODE = 0o600
ROUTE_PROBE = ("192.0.2.1", 9)  # documentation range; connecting a UDP socket sends nothing


class CertificateError(Exception):
    """The guard's certificate is missing or could not be made."""


@dataclass(frozen=True)
class Certificates:
    ca_cert: Path
    server_cert: Path
    server_key: Path


def _files(folder: Path) -> Certificates:
    return Certificates(folder / "ca.crt", folder / "server.crt", folder / "server.key")


def _subject(name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def _alternative(name: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(name))
    except ValueError:
        if not HOST_NAME.fullmatch(name):
            raise CertificateError(f"{name!r} is not an address or a host name") from None
        return x509.DNSName(name)


def _builder(subject: str, issuer: str, key: ec.EllipticCurvePublicKey, now: datetime) -> x509.CertificateBuilder:
    return (
        x509.CertificateBuilder()
        .subject_name(_subject(subject))
        .issuer_name(_subject(issuer))
        .public_key(key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - CLOCK_DRIFT)
        .not_valid_after(now + timedelta(days=VALID_DAYS))
    )


def _authority(key: ec.EllipticCurvePrivateKey, name: str, now: datetime) -> x509.Certificate:
    usage = x509.KeyUsage(
        digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
        key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False,
    )  # fmt: skip
    return (
        _builder(name, name, key.public_key(), now)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(usage, critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )


def _server(
    ca_key: ec.EllipticCurvePrivateKey, issuer: str, key: ec.EllipticCurvePublicKey,
    names: Sequence[x509.GeneralName], now: datetime,
) -> x509.Certificate:  # fmt: skip
    return (
        _builder("countersign guard", issuer, key, now)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )


def make_certificates(folder: Path, names: Sequence[str], now: datetime) -> Certificates:
    alternatives = [_alternative(name) for name in names]
    if not alternatives:
        raise CertificateError("the guard needs at least one address")
    issuer = "countersign guard CA"
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    pem, files = serialization.Encoding.PEM, _files(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        files.ca_cert.write_bytes(_authority(ca_key, issuer, now).public_bytes(pem))
        files.server_cert.write_bytes(_server(ca_key, issuer, key.public_key(), alternatives, now).public_bytes(pem))
        files.server_key.unlink(missing_ok=True)
        with os.fdopen(os.open(files.server_key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, KEY_MODE), "wb") as handle:
            handle.write(
                key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            )
    except OSError as exc:
        raise CertificateError(f"the certificate could not be written: {exc}") from exc
    return files


def _fits(files: Certificates, names: Sequence[str], now: datetime) -> bool:
    try:
        ca = x509.load_pem_x509_certificate(files.ca_cert.read_bytes())
        server = x509.load_pem_x509_certificate(files.server_cert.read_bytes())
        key = serialization.load_pem_private_key(files.server_key.read_bytes(), None)
        server.verify_directly_issued_by(ca)
        made_for = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (OSError, ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm, x509.ExtensionNotFound):
        return False
    return (
        list(made_for) == [_alternative(name) for name in names]
        and key.public_key() == server.public_key()
        and server.not_valid_after_utc - now > RENEW_BEFORE
    )


def ensure_certificates(folder: Path, names: Sequence[str], now: datetime) -> Certificates:
    """The certificate that is there when it still fits, otherwise a new one.

    OpenShell reads the authority once, when it starts, so a new certificate costs a restart.
    """
    files = _files(folder)
    return files if _fits(files, names, now) else make_certificates(folder, names, now)


def read_certificates(folder: Path) -> Certificates:
    files = _files(folder)
    if not all(path.is_file() for path in (files.ca_cert, files.server_cert, files.server_key)):
        raise CertificateError("the guard has no certificate yet; run 'countersign guard-setup' first")
    return files


def own_address() -> str:
    """This machine's address on its network: the one both the gateway and a container can reach."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(ROUTE_PROBE)
            return str(probe.getsockname()[0])
        except OSError as exc:
            raise CertificateError(f"no network address found, pass --address: {exc}") from exc
