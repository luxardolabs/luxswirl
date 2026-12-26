"""What a check reports of the certificate a server presents."""

import warnings
from typing import Any

from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.utils import CryptographyDeprecationWarning


def certificate_details(der_cert: bytes, hostname: str) -> dict[str, Any]:
    """The certificate's dates, issuer and subject; `hostname` is the subject of one
    that names none.

    Raises:
        ValueError: `der_cert` is no certificate that can be read.
    """
    # Parse the DER certificate using cryptography library
    # Suppress warning about NULL parameters in signature (common with IPMI/BMC certs)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=CryptographyDeprecationWarning)
        try:
            cert = x509.load_der_x509_certificate(der_cert, default_backend())
        except x509.InvalidVersion as e:
            # No ValueError, though what is not a certificate at all is one.
            raise ValueError(str(e)) from e

    # Extract expiration dates (use UTC versions)
    not_after = cert.not_valid_after_utc
    not_before = cert.not_valid_before_utc

    # OpenSSL's notAfter format (e.g. "Nov 10 22:56:57 2025 GMT"), the one
    # the server's app/core/ssl_expiry.py reads first (it also reads ISO 8601)
    expiration_date = not_after.strftime("%b %d %H:%M:%S %Y GMT")
    valid_from = not_before.strftime("%b %d %H:%M:%S %Y GMT")

    # Extract subject Common Name
    subject_cn = hostname
    try:
        cn_value = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[
            0
        ].value
        subject_cn = str(cn_value) if cn_value is not None else hostname
    except IndexError, AttributeError:
        pass

    # Extract issuer Organization or Common Name
    issuer_name = "Unknown"
    try:
        # Try Organization first
        org_value = cert.issuer.get_attributes_for_oid(x509.NameOID.ORGANIZATION_NAME)[
            0
        ].value
        issuer_name = str(org_value) if org_value is not None else "Unknown"
    except IndexError, AttributeError:
        try:
            # Fall back to Common Name
            cn_value = cert.issuer.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[
                0
            ].value
            issuer_name = str(cn_value) if cn_value is not None else "Unknown"
        except IndexError, AttributeError:
            pass

    return {
        "expiration_date": expiration_date,
        "valid_from": valid_from,
        "issuer": issuer_name,
        "subject": subject_cn,
    }
