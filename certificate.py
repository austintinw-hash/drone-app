"""
certificate.py
==============
A certificate for the phone lens, made here, on this computer.

A browser hands a page the live camera (and the GPS) only when the page is
"secure": https, or localhost. The dashboard is opened on this computer at
127.0.0.1, which counts as secure, so the webcam works there. A phone opens
http://192.168.x.x, which does not, so it is offered the camera app instead.

On a school Wi-Fi the only way round that is https with a certificate the phone
trusts. This module makes one:

    drone-survey-ca.pem        the little authority - installed on the phone once
    drone-survey-ca-key.pem    its private key, never leaves this folder
    phone-lens.pem             the certificate the https server really uses
    phone-lens-key.pem         its private key

Nothing is bought and nothing is published. Both certificates name only this
computer's local addresses, and they are worth nothing to anybody who has not
installed the authority on their own device - which only you can do, on your
own phone, by opening /trust.crt.

The authority is made once and then kept: the phone keeps trusting it when the
Wi-Fi hands this computer a new address. Only the server certificate is made
again when the addresses change.

    python -c "import certificate; print(certificate.fingerprint())"
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from paths import APP_DIR

CERT_DIR = APP_DIR / "certs"
CA_CERT = CERT_DIR / "drone-survey-ca.pem"
CA_KEY = CERT_DIR / "drone-survey-ca-key.pem"
LEAF_CERT = CERT_DIR / "phone-lens.pem"
LEAF_KEY = CERT_DIR / "phone-lens-key.pem"

CA_DAYS = 3650
LEAF_DAYS = 397  # Apple refuses server certificates that last longer, even ours
RENEW_BEFORE = timedelta(days=7)

_lock = threading.Lock()


class CertificateError(Exception):
    """The certificate could not be made. The message says why."""


# --------------------------------------------------------------------- #
#  Is this possible at all?
# --------------------------------------------------------------------- #
def available() -> bool:
    """True when the `cryptography` package is installed."""
    try:
        import cryptography  # noqa: F401
    except ImportError:
        return False
    return True


def local_addresses() -> list[str]:
    """IPv4 addresses this computer answers on, loopback excluded."""
    found: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            address = info[4][0]
            if address not in found and not address.startswith("127."):
                found.append(address)
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # No packet is sent; this only asks Windows which address it would use.
            probe.connect(("10.255.255.255", 9))
            address = probe.getsockname()[0]
        finally:
            probe.close()
        if address and address not in found and not address.startswith("127."):
            found.append(address)
    except OSError:
        pass
    return found


def _names() -> list:
    """Every name and address the certificate must be valid for."""
    from cryptography import x509

    wanted = [x509.DNSName("localhost")]
    try:
        hostname = socket.gethostname()
        if hostname:
            wanted.append(x509.DNSName(hostname))
    except OSError:
        pass
    for text in ["127.0.0.1", "::1", *local_addresses()]:
        try:
            wanted.append(x509.IPAddress(ipaddress.ip_address(text)))
        except ValueError:
            continue
    return wanted


# --------------------------------------------------------------------- #
#  Reading and writing
# --------------------------------------------------------------------- #
def _read_cert(path: Path):
    from cryptography import x509

    return x509.load_pem_x509_certificate(path.read_bytes())


def _write_private(path: Path, key) -> None:
    from cryptography.hazmat.primitives import serialization

    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    try:
        os.chmod(path, 0o600)  # no-op on Windows, right on everything else
    except OSError:
        pass


def _subject(common_name: str):
    from cryptography import x509

    return x509.Name(
        [
            x509.NameAttribute(x509.NameOID.ORGANIZATION_NAME, "Drone Survey"),
            x509.NameAttribute(x509.NameOID.COMMON_NAME, common_name),
        ]
    )


def _authority(force: bool):
    """The CA certificate and its key, made the first time only."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    now = datetime.now(timezone.utc)
    if not force and CA_CERT.is_file() and CA_KEY.is_file():
        try:
            cert = _read_cert(CA_CERT)
            if cert.not_valid_after_utc > now + RENEW_BEFORE:
                key = serialization.load_pem_private_key(CA_KEY.read_bytes(), password=None)
                return cert, key
        except Exception:
            pass  # damaged or unreadable: a new authority is made below

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = _subject("Drone Survey phone lens CA")
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_private(CA_KEY, key)
    CA_CERT.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert, key


def _covers(cert, addresses: list[str]) -> bool:
    """Does this certificate name every address the computer has right now?"""
    from cryptography import x509

    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    named = {str(item) for item in san.get_values_for_type(x509.IPAddress)}
    return all(address in named for address in addresses)


def _issued_by(cert, authority) -> bool:
    """A certificate made by an authority that has since changed is useless."""
    try:
        cert.verify_directly_issued_by(authority)
    except Exception:
        return False
    return True


def _server_certificate(ca_cert, ca_key, force: bool) -> None:
    """The certificate the https server uses, remade when the addresses change."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID

    now = datetime.now(timezone.utc)
    addresses = local_addresses()
    if not force and LEAF_CERT.is_file() and LEAF_KEY.is_file():
        try:
            cert = _read_cert(LEAF_CERT)
            if (
                cert.not_valid_after_utc > now + RENEW_BEFORE
                and _covers(cert, addresses)
                and _issued_by(cert, ca_cert)
            ):
                return
        except Exception:
            pass

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_subject("Drone Survey phone lens"))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=LEAF_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(x509.SubjectAlternativeName(_names()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write_private(LEAF_KEY, key)
    LEAF_CERT.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


# --------------------------------------------------------------------- #
#  What the rest of the app asks for
# --------------------------------------------------------------------- #
def ensure(force: bool = False) -> tuple[Path, Path]:
    """Make both certificates if they are missing or out of date.

    Returns:
        (certificate, key) - the pair `ssl.SSLContext.load_cert_chain()` wants.

    Raises:
        CertificateError: with a sentence that can be shown to a person.
    """
    if not available():
        raise CertificateError(
            "the 'cryptography' package is not installed - run: pip install cryptography"
        )
    try:
        with _lock:
            CERT_DIR.mkdir(parents=True, exist_ok=True)
            ca_cert, ca_key = _authority(force)
            _server_certificate(ca_cert, ca_key, force)
    except CertificateError:
        raise
    except Exception as exc:  # a broken key file, a read-only folder...
        raise CertificateError(f"{type(exc).__name__}: {exc}") from exc
    return LEAF_CERT, LEAF_KEY


def trust_certificate() -> Path:
    """The file a phone installs once. It is public; the key next to it is not."""
    return CA_CERT


def fingerprint() -> str:
    """`AB:CD:...` of the authority, so the phone can check what it installed."""
    from cryptography.hazmat.primitives import hashes

    if not CA_CERT.is_file():
        raise CertificateError("there is no certificate yet - start once with --https")
    digest = _read_cert(CA_CERT).fingerprint(hashes.SHA256())
    return ":".join(f"{byte:02X}" for byte in digest)


def expires() -> str:
    """`2027-11-25`, for the terminal and the docs."""
    if not LEAF_CERT.is_file():
        raise CertificateError("there is no certificate yet - start once with --https")
    return _read_cert(LEAF_CERT).not_valid_after_utc.date().isoformat()


__all__ = [
    "CA_CERT",
    "CERT_DIR",
    "CertificateError",
    "available",
    "ensure",
    "expires",
    "fingerprint",
    "local_addresses",
    "trust_certificate",
]
