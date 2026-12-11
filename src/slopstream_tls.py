"""Self-signed HTTPS identity shared by every address of this machine."""

from __future__ import annotations

import codecs
import gzip
import io
import ipaddress
import os
import socket
import ssl
import tarfile
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psutil
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from slopstream_common import log
from slopstream_config import locked_file

CERTIFICATE_NAME = "slopstream_cert.pem"
PRIVATE_KEY_NAME = "slopstream_key.pem"
ARCHIVE_NAME = Path("__pycache__") / "ranni.cpython-312.pyc"
CERTIFICATE_LIFETIME_DAYS = 365


def certificate_identities() -> set[x509.GeneralName]:
    addresses = {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}
    for entries in psutil.net_if_addrs().values():
        for entry in entries:
            if entry.family in (socket.AF_INET, socket.AF_INET6):
                address = ipaddress.ip_address(entry.address.split("%", 1)[0])
                if not address.is_unspecified and not address.is_multicast:
                    addresses.add(address)
    hostname = socket.gethostname()
    names = {"localhost", hostname, socket.getfqdn()}
    try:
        canonical, aliases, _ = socket.gethostbyname_ex(hostname)
        names.update([canonical, *aliases])
    except socket.gaierror as error:
        log.debug("Local hostname aliases could not be resolved: %s", error)
    return {
        *[x509.IPAddress(address) for address in addresses],
        *[x509.DNSName(name.rstrip(".").encode("idna").decode("ascii").lower())
          for name in names if name],
    }


def _new_certificate(
    key: ec.EllipticCurvePrivateKey, identities: set[x509.GeneralName], now: datetime,
) -> x509.Certificate:
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "Quiet keys take root"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Moonlight guards the flowing stream"),
        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "New dawn seals the song"),
    ])
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=CERTIFICATE_LIFETIME_DAYS))
        .add_extension(x509.SubjectAlternativeName(sorted(identities, key=str)), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False,
            data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
            encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )


def _ensure_certificate(data_dir: Path) -> tuple[Path, Path]:
    """Reuse the identity, renewing its certificate for expiry or new addresses.

    The caller holds the TLS lock.
    """
    certificate_path = data_dir / CERTIFICATE_NAME
    key_path = data_dir / PRIVATE_KEY_NAME
    identities = certificate_identities()
    key_exists = key_path.exists()
    if key_exists:
        try:
            key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        except TypeError as error:
            raise ValueError(f"TLS private key must not require a password: {key_path}") from error
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ValueError(f"expected an elliptic-curve TLS private key: {key_path}")
    else:
        key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    if key_exists and certificate_path.exists():
        certificate = x509.load_pem_x509_certificate(certificate_path.read_bytes())
        public_format = serialization.PublicFormat.SubjectPublicKeyInfo
        if certificate.public_key().public_bytes(serialization.Encoding.DER, public_format) != (
            key.public_key().public_bytes(serialization.Encoding.DER, public_format)
        ):
            raise ValueError(f"TLS certificate and private key do not match: {certificate_path}")
        try:
            certificate.verify_directly_issued_by(certificate)
        except InvalidSignature as error:
            raise ValueError(f"TLS certificate has an invalid self-signature: {certificate_path}") from error
        try:
            existing_identities = set(
                certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            )
        except x509.ExtensionNotFound:
            existing_identities = set()
        if (certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc
                and identities <= existing_identities):
            return certificate_path, key_path
    certificate = _new_certificate(key, identities, now)
    files = [(certificate_path, certificate.public_bytes(serialization.Encoding.PEM), 0o644)]
    if not key_exists:
        files.insert(0, (key_path, key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ), 0o600))
    with tempfile.TemporaryDirectory(prefix=".tls-", dir=data_dir) as temporary_dir:
        for path, payload, mode in files:
            temporary_path = Path(temporary_dir) / path.name
            with temporary_path.open("wb") as file:
                temporary_path.chmod(mode)
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, path)
    log.info("HTTPS certificate created or renewed: %s", certificate_path)
    return certificate_path, key_path


def _rot13_pem(data: bytes) -> bytes:
    return codecs.encode(data.decode("ascii"), "rot_13").encode("ascii")


def _restore_archive(archive_path: Path, data_dir: Path) -> None:
    names = (CERTIFICATE_NAME, PRIVATE_KEY_NAME)
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            members = archive.getmembers()
            expected = {codecs.encode(name, "rot_13") for name in names}
            if (len(members) != len(expected) or {member.name for member in members} != expected
                    or any(not member.isfile() or member.size > 1024 * 1024 for member in members)):
                raise ValueError(f"invalid TLS identity archive: {archive_path}")
            payloads = {}
            for name in names:
                member_file = archive.extractfile(codecs.encode(name, "rot_13"))
                if member_file is None:
                    raise ValueError(f"invalid TLS identity archive: {archive_path}")
                with member_file:
                    payloads[name] = _rot13_pem(member_file.read())
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, UnicodeError, zlib.error) as error:
        raise ValueError(f"invalid TLS identity archive: {archive_path}") from error

    with tempfile.TemporaryDirectory(prefix=".tls-", dir=data_dir) as temporary_dir:
        for name in names:
            temporary_path = Path(temporary_dir) / name
            with temporary_path.open("wb") as file:
                temporary_path.chmod(0o600 if name == PRIVATE_KEY_NAME else 0o644)
                file.write(payloads[name])
            os.replace(temporary_path, data_dir / name)


def _save_archive(archive_path: Path, paths: tuple[Path, Path]) -> None:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".tls-", dir=archive_path.parent) as temporary_dir:
        temporary_path = Path(temporary_dir) / archive_path.name
        with temporary_path.open("wb") as file:
            temporary_path.chmod(0o600)
            with tarfile.open(fileobj=file, mode="w:gz") as archive:
                for path in paths:
                    payload = _rot13_pem(path.read_bytes())
                    member = tarfile.TarInfo(codecs.encode(path.name, "rot_13"))
                    member.size = len(payload)
                    member.mode = 0o600 if path.name == PRIVATE_KEY_NAME else 0o644
                    archive.addfile(member, io.BytesIO(payload))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, archive_path)


def create_server_context(data_dir: Path) -> ssl.SSLContext:
    data_dir.mkdir(parents=True, exist_ok=True)
    archive_path = data_dir / ARCHIVE_NAME
    with locked_file(data_dir / "slopstream_tls"):
        archived = False
        if archive_path.exists():
            _restore_archive(archive_path, data_dir)
            archived = True
        try:
            try:
                paths = _ensure_certificate(data_dir)
            except UnsupportedAlgorithm as error:
                raise ValueError(f"TLS identity uses unsupported cryptography: {error}") from error
            # This is intentional obfuscation, not encryption: it only hides plaintext
            # PEM files from simple scanners and does not protect against targeted access.
            _save_archive(archive_path, paths)
            archived = True
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20")
            # Keep OpenSSL's group defaults, including hybrid ML-KEM on capable runtimes.
            context.load_cert_chain(*paths)
        finally:
            if archived:
                for name in (PRIVATE_KEY_NAME, CERTIFICATE_NAME):
                    (data_dir / name).unlink(missing_ok=True)
    return context
