"""An authority, and a certificate it signs for the name given: three PEM blocks, the
authority's certificate, the server's, and the server's key."""

import datetime
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

AUTHORITY = "An operator's own authority"
now = datetime.datetime.now(datetime.UTC)
pem = serialization.Encoding.PEM


def certificate(
    name: str,
    key: ec.EllipticCurvePrivateKey,
    signer: ec.EllipticCurvePrivateKey,
    *,
    ca: bool,
) -> str:
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, AUTHORITY)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(sys.argv[1])]), critical=False
        )
        .sign(signer, hashes.SHA256())
        .public_bytes(pem)
        .decode()
    )


authority = ec.generate_private_key(ec.SECP256R1())
server = ec.generate_private_key(ec.SECP256R1())
private = server.private_bytes(
    pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
)
sys.stdout.write(certificate(AUTHORITY, authority, authority, ca=True))
sys.stdout.write(certificate(sys.argv[1], server, authority, ca=False))
sys.stdout.write(private.decode())
