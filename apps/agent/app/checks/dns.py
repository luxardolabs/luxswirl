"""
DNS Check Module - Implements DNS query health checks.
"""

from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from app.checks._ssrf_policy import target_allowed
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.check_error import CheckFailureKind
from app.shared.logger import get_logger

try:
    import dns.asyncresolver
    import dns.exception
    import dns.rdatatype
    import dns.resolver

    DNS_AVAILABLE = True
except ImportError:
    DNS_AVAILABLE = False

logger = get_logger("luxswirl.agent.checks.dns")


def _nameserver_host(nameserver: str) -> str:
    """`nameserver` without what follows its host: a URL's scheme and host, or
    `"the nameserver"` when it has none."""
    try:
        parts = urlsplit(nameserver if "//" in nameserver else f"//{nameserver}")
        host = parts.hostname
    except ValueError:
        return "the nameserver"
    if not host:
        return "the nameserver"
    return f"{parts.scheme}://{host}" if parts.scheme else host


class DNSCheck(BaseCheck):
    """Check for DNS resolution and record validation."""

    VALID_RECORD_TYPES = [
        "A",
        "AAAA",
        "CNAME",
        "MX",
        "TXT",
        "NS",
        "PTR",
        "SOA",
        "SRV",
        "CAA",
    ]

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate DNS-specific configuration.

        Args:
            config: The check configuration to validate

        Raises:
            CheckConfigError: If required configuration fields are missing
        """
        super().validate_config(config)

        if not DNS_AVAILABLE:
            raise CheckConfigError(
                "DNS check requires dnspython library. Install with: pip install dnspython"
            )

        if "record_type" not in config:
            raise CheckConfigError(
                f"DNS check {config.get('name', 'unnamed')} must have a 'record_type'"
            )

        record_type = config["record_type"].upper()
        if record_type not in self.VALID_RECORD_TYPES:
            raise CheckConfigError(
                f"Invalid DNS record type '{record_type}'. Must be one of: {', '.join(self.VALID_RECORD_TYPES)}"
            )

    async def run(self) -> dict[str, Any]:
        """Execute the DNS query check.

        Returns:
            A dictionary containing the check result
        """
        domain = self.config["target"]
        record_type = self.config["record_type"].upper()
        timeout = self.config.get("timeout", 5)
        retries = self.config.get("retries", 1)

        # Optional config parameters
        nameserver = self.config.get("nameserver", "1.1.1.1")  # Default to Cloudflare
        port = self.config.get("port", 53)  # Default DNS port
        expect_value = self.config.get("expect_value")  # Expected record value
        expect_count = self.config.get("expect_count")  # Expected number of records

        success = False
        latency_ms = None
        error = None
        error_type: CheckFailureKind | None = None
        records = []
        additional_data = {
            "nameserver": nameserver,
            "port": port,
        }

        # SSRF: the nameserver is the host the agent actually connects to — block
        # one that resolves into a blocked range.
        await target_allowed(nameserver)

        # Try query with retries
        for _attempt in range(retries):
            try:
                # Create resolver
                resolver = dns.asyncresolver.Resolver()
                resolver.timeout = timeout
                resolver.lifetime = timeout

                # Configure nameserver with port
                try:
                    resolver.nameservers = [nameserver]
                except ValueError:
                    # A nameserver given as a name rather than an address. The
                    # resolver's message quotes the nameserver whole, and a
                    # DNS-over-HTTPS one's path can be its access token.
                    error = "Invalid nameserver: not an IP address or an https URL"
                    error_type = CheckFailureKind.INVALID_CONFIG
                    continue
                resolver.port = port

                # Perform DNS query
                rdtype = dns.rdatatype.from_text(record_type)
                start_time = self.start_timer()
                answers = await resolver.resolve(domain, rdtype)

                # Calculate latency
                latency_ms = self.stop_timer(start_time)

                # Extract records based on type
                records = self._extract_records(answers, record_type)
                additional_data["record_count"] = len(records)
                additional_data["records"] = records

                # Add DNS-specific performance and metadata
                if answers.response:
                    resp = answers.response
                    additional_data["ttl"] = (
                        int(answers.rrset.ttl) if answers.rrset else None
                    )
                    additional_data["authoritative"] = bool(resp.flags & dns.flags.AA)
                    additional_data["truncated"] = bool(resp.flags & dns.flags.TC)
                    additional_data["recursion_desired"] = bool(
                        resp.flags & dns.flags.RD
                    )
                    additional_data["recursion_available"] = bool(
                        resp.flags & dns.flags.RA
                    )

                # Add canonical name if CNAME chain exists
                if answers.canonical_name != answers.qname:
                    additional_data["canonical_name"] = str(answers.canonical_name)

                # Validate expected value if specified
                if expect_value and not self._validate_expect_value(
                    records, expect_value
                ):
                    error = (
                        f"DNS record does not contain expected value: {expect_value}"
                    )
                    error_type = CheckFailureKind.CONTENT_MISMATCH
                    continue

                # Validate expected count if specified
                if expect_count is not None and len(records) != expect_count:
                    error = f"Expected {expect_count} records but got {len(records)}"
                    error_type = CheckFailureKind.CONTENT_MISMATCH
                    continue

                # If we get here, the check succeeded
                success = True
                break

            except dns.resolver.NXDOMAIN:
                error = f"Domain does not exist: {domain}"
                error_type = CheckFailureKind.DNS_NXDOMAIN
                continue
            except dns.resolver.NoAnswer:
                error = f"No {record_type} records found for {domain}"
                error_type = CheckFailureKind.DNS_NO_ANSWER
                continue
            except dns.resolver.NoNameservers:
                error = "No nameservers available to answer the query"
                error_type = CheckFailureKind.DNS_NO_NAMESERVERS
                continue
            except dns.exception.Timeout:
                error = f"DNS query timed out after {timeout}s"
                error_type = CheckFailureKind.TIMEOUT_ERROR
                continue
            except dns.exception.DNSException as e:
                error = f"DNS error: {str(e)}"
                error_type = CheckFailureKind.DNS_ERROR
                continue
            # swallowed-exceptions: the failure is the check's result, sent to the
            # server; its traceback goes to DEBUG so a failure that recurs every
            # interval cannot flood the log.
            except Exception as e:
                logger.debug(
                    "DNS check hit an unexpected error",
                    exc_info=True,
                    extra={"check_name": self.name},
                )
                error = f"Unexpected error: {str(e)}"
                error_type = CheckFailureKind.UNKNOWN_ERROR
                continue

        # The server shows a result's error to every signed-in user, and a
        # DNS-over-HTTPS nameserver's path can be its access token: an error
        # that quotes the nameserver names it without the path. A bare address
        # (an IPv6 one has colons, never a slash or an @) is quoted as it is.
        if (
            error
            and isinstance(nameserver, str)
            and ("/" in nameserver or "@" in nameserver)
            and nameserver in error
        ):
            error = error.replace(nameserver, _nameserver_host(nameserver))

        # Create the result with DNS data in metrics
        return self.create_result(
            success=success,
            latency_ms=latency_ms,
            error=error,
            error_type=error_type,
            metrics={
                "dns": {
                    "target_domain": domain,
                    "record_type": record_type,
                    **additional_data,  # nameserver, port, record_count, records
                }
            },
        )

    def _extract_records(
        self, answers: dns.resolver.Answer, record_type: str
    ) -> list[str]:
        """Extract DNS records from answer based on record type.

        Args:
            answers: DNS answer object
            record_type: The type of record (A, AAAA, CNAME, etc.)

        Returns:
            List of record values as strings
        """
        records = []

        for rdata in answers:
            if record_type == "A" or record_type == "AAAA":
                records.append(str(rdata.address))
            elif record_type == "CNAME":
                records.append(str(rdata.target))
            elif record_type == "MX":
                records.append(f"{rdata.preference} {rdata.exchange}")
            elif record_type == "TXT":
                records.append(self._txt_value(rdata.strings))
            elif record_type == "NS" or record_type == "PTR":
                records.append(str(rdata.target))
            elif record_type == "SOA":
                records.append(
                    f"{rdata.mname} {rdata.rname} {rdata.serial} {rdata.refresh} {rdata.retry} {rdata.expire} {rdata.minimum}"
                )
            elif record_type == "SRV":
                records.append(
                    f"{rdata.priority} {rdata.weight} {rdata.port} {rdata.target}"
                )
            elif record_type == "CAA":
                records.append(f'{rdata.flags} {rdata.tag} "{rdata.value}"')
            else:
                # Fallback for other types
                records.append(str(rdata))

        return records

    @staticmethod
    def _txt_value(strings: Iterable[bytes]) -> str:
        """Read one TXT record's character-strings as the text they carry.

        A record over 255 bytes is sent as several strings, split wherever the
        255th byte falls, even inside a multi-byte character, so the strings
        are joined as bytes, with nothing between them (as SPF and DKIM read
        them), before decoding. A byte that is not UTF-8 is shown as its
        escape (``\\xff``), so a record the nameserver returned is always read.
        """
        return b"".join(strings).decode("utf-8", errors="backslashreplace")

    def _validate_expect_value(self, records: list[str], expect_value: str) -> bool:
        """Check if any record contains the expected value.

        Args:
            records: List of DNS record values
            expect_value: The expected value to find

        Returns:
            True if expected value found in any record, False otherwise
        """
        expect_value_lower = expect_value.lower()

        return any(expect_value_lower in record.lower() for record in records)
