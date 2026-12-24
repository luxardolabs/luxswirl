"""A DNS check's nameserver: an IP address, the one form an agent can ask.

The server refuses any other when a check is written (`_check_endpoints`), and the
agent says so in the run of a check stored with a DNS-over-HTTPS one. dnspython takes an
`https` URL too, but needs an HTTP client the agent's image does not carry, and without
it every query ends as a timeout. It takes no other form: a name, a `tls://`, `h3://`
or `quic://` URL and an `address:port` are refused as the query is made.
"""

import ipaddress
from urllib.parse import urlsplit

# Neither quotes the nameserver: a DNS-over-HTTPS one's path can be its access token.
DOH_NOT_SUPPORTED = (
    "Invalid nameserver: DNS over HTTPS is not supported, "
    "give the IP address of a DNS server"
)
NOT_AN_ADDRESS = "Invalid nameserver: it must be the IP address of a DNS server"


def is_dns_over_https(nameserver: str) -> bool:
    """Whether `nameserver` is one dnspython reads as DNS over HTTPS: an `https`
    URL, its scheme in any case."""
    try:
        return urlsplit(nameserver).scheme == "https"
    except ValueError:
        return False


def nameserver_refusal(nameserver: str) -> str | None:
    """Why no agent can ask `nameserver`, or None when it is an IP address."""
    if is_dns_over_https(nameserver):
        return DOH_NOT_SUPPORTED
    try:
        ipaddress.ip_address(nameserver)
    except ValueError:
        return NOT_AN_ADDRESS
    return None
