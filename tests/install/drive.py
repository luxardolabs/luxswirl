"""What the README tells a new user to do in the browser, done over HTTP.

Run by install_test.sh inside the server image (standard library only), against the published
address: `admin <setup token>` prints a registration key; `check` approves the agent, creates a
check and waits for a successful result; `survives` waits for a result newer than the call, on
the check already there; `target <host:port>` points that check elsewhere; `agent` prints the one
agent's id and status. `links` makes a status page over MCP and opens the address it is
answered with; `nameless` sends a request with no Host. `asks <path>` sends one request claiming to come from another address.
"""

import datetime
import http.client
import http.cookies
import json
import os
import re
import ssl
import sys
import time
import urllib.parse

BASE = urllib.parse.urlsplit(os.environ["BASE"])
USER, PASSWORD = "installer", "Install-Test-9-Quiet-Harbour"
CHECK = "The server itself"
WAIT_SECONDS = 60
# Behind a proxy, this is the proxy: it says which client it speaks for.
PROXY_HEADERS = {"X-Forwarded-For": "203.0.113.7"} if os.environ.get("AS_PROXY") else {}
cookies: dict[str, str] = {}


class Local(http.client.HTTPSConnection):
    """The README's name, reached on this machine: the test has no DNS record for it."""

    def connect(self) -> None:
        name, self.host = self.host, os.environ["CONNECT"]
        try:
            http.client.HTTPConnection.connect(self)
        finally:
            self.host = name
        # The certificate setup makes is self-signed, as the README says.
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        self.sock = context.wrap_socket(self.sock, server_hostname=name)


def say(line: str) -> None:
    """One line for install_test.sh, on standard output."""
    sys.stdout.write(f"{line}\n")


def call(
    method: str, path: str, body: str | None = None, **headers: str
) -> tuple[int, str]:
    connection = Local(str(BASE.hostname), BASE.port, timeout=30)
    origin = f"https://{BASE.netloc}"
    sent = {"Host": BASE.netloc, "Origin": origin, **PROXY_HEADERS, **headers}
    if cookies:
        sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    connection.request(method, path, body, sent)
    response = connection.getresponse()
    text = response.read().decode()
    for line in response.headers.get_all("Set-Cookie") or []:
        for name, morsel in http.cookies.SimpleCookie(line).items():
            cookies[name] = morsel.value
    return response.status, text


def form(path: str, **fields: str) -> str:
    status, text = call(
        "POST",
        path,
        urllib.parse.urlencode(fields),
        **{"Content-Type": "application/x-www-form-urlencoded"},
    )
    if status >= 400:
        sys.exit(f"FAIL  POST {path} answered {status}: {text[:600]}")
    return text


def sign_in() -> str:
    """Sign in through the login page and make an API token, as My Account does."""
    form("/login", username=USER, password=PASSWORD)
    text = form("/profile/api-tokens", name=f"install-{time.time_ns()}", access="full")
    found = re.search(r"lsw_[A-Za-z0-9_-]+", text)
    if not found:
        sys.exit("FAIL  signed in, but My Account made no API token")
    return found.group(0)


def api(token: str, method: str, path: str, body: object = None) -> object:
    status, text = call(
        method,
        f"/api/v1/admin{path}",
        None if body is None else json.dumps(body),
        **{"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    if status >= 400:
        sys.exit(f"FAIL  {method} {path} answered {status}: {text[:600]}")
    return json.loads(text)["data"] if text else None


def wait(what: str, look):
    end = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < end:
        if found := look():
            return found
        time.sleep(3)
    sys.exit(f"FAIL  no {what} within {WAIT_SECONDS} seconds")


def admin(setup_token: str) -> None:
    form(
        "/setup",
        token=setup_token,
        login=USER,
        password=PASSWORD,
        password_confirm=PASSWORD,
    )
    key = api(sign_in(), "POST", "/registration-keys", {"name": "install"})
    say(key["key"])


def newer_result(token: str, check_id: str, since: str) -> None:
    def look():
        page = api(
            token,
            "GET",
            f"/checks/{check_id}/results?since={urllib.parse.quote(since)}",
        )
        return next((r for r in page["items"] if r["success"]), None)

    result = wait("successful result", look)
    say(f"result: up in {result['latency_ms']:.0f} ms")


def now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def check() -> None:
    token = sign_in()
    agent = wait(
        "agent", lambda: next(iter(api(token, "GET", "/agents")["items"]), None)
    )
    say(f"agent registered: {agent['approval_status']}")
    api(token, "POST", f"/agents/{agent['id']}/approve", {})
    since = now()
    made = api(
        token,
        "POST",
        "/checks",
        {
            "agent_id": agent["id"],
            "display_name": CHECK,
            "check_type": "tcp",
            "target": "timescaledb:5432",
            "interval_seconds": 10,
        },
    )
    newer_result(token, made["id"], since)


def survives() -> None:
    token = sign_in()
    items = api(token, "GET", "/checks")["items"]
    found = next((c for c in items if c["display_name"] == CHECK), None)
    if not found:
        sys.exit("FAIL  the check is gone")
    newer_result(token, found["id"], now())


def target(where: str) -> None:
    token = sign_in()
    items = api(token, "GET", "/checks")["items"]
    found = next(c for c in items if c["display_name"] == CHECK)
    api(token, "PATCH", f"/checks/{found['id']}", {"target": where})


def agent() -> None:
    items = api(sign_in(), "GET", "/agents")["items"]
    say(" ".join(f"{a['id']} {a['approval_status']}" for a in items))


def asks(path: str) -> None:
    """One request. In front of nginx, its X-Forwarded-For is a client's own claim; behind a
    proxy, it is that proxy's word for the client."""
    status, text = call("GET", path, **{"X-Forwarded-For": "203.0.113.7"})
    if status != 200:
        sys.exit(f"FAIL  GET {path} answered {status}: {text[:600]}")


def links() -> None:
    """The address an assistant is given is the one people open, its port included, and
    opens the page."""
    token = sign_in()
    slug = f"links-{time.time_ns()}"
    page = {"name": "create_status_page", "arguments": {"name": slug, "slug": slug}}
    status, text = call(
        "POST",
        "/mcp",
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": page}),
        **{
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    if status != 200:
        sys.exit(f"FAIL  POST /mcp answered {status}: {text[:600]}")
    url = json.loads(json.loads(text)["result"]["content"][0]["text"])["url"]
    site = f"https://{BASE.netloc}".removesuffix(":443")
    if url != f"{site}/status/{slug}":
        sys.exit(f"FAIL  the site is {site}, and an assistant was given {url}")
    status, text = call("GET", urllib.parse.urlsplit(url).path)
    if status != 200 or slug not in text:
        sys.exit(f"FAIL  the address given answered {status}")


def nameless() -> None:
    """A request that names no host is refused, as one that names another is."""
    connection = Local(str(BASE.hostname), BASE.port, timeout=30)
    connection.connect()
    connection.sock.sendall(b"GET /login HTTP/1.0\r\n\r\n")
    answer = connection.sock.makefile("rb").readline().decode()
    if " 400 " not in answer:
        sys.exit(f"FAIL  a request that names no host was answered {answer}")


def refused() -> None:
    """A peer that is not the proxy gets no answer at all."""
    try:
        status, _ = call("GET", "/health")
    except http.client.HTTPException, OSError:
        return
    sys.exit(f"FAIL  a peer that is not the proxy was answered {status}")


if __name__ == "__main__":
    {
        "admin": admin,
        "check": check,
        "survives": survives,
        "refused": refused,
        "asks": asks,
        "target": target,
        "links": links,
        "nameless": nameless,
        "agent": agent,
    }[sys.argv[1]](*sys.argv[2:])
