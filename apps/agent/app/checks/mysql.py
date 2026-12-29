"""
MySQL/MariaDB Check Module - Implements MySQL/MariaDB database health checks.

`?ssl=true` on the connection string asks for TLS: the certificate is verified
against the system's CA store and the host name, and a server whose handshake offers
no TLS is refused before the login is sent (aiomysql alone would go on in plain
text). It is the one option the check reads: any other is refused before anything is
sent (`app.shared.mysql_url`). The user name and password are used as written, with no
percent-decoding.
"""

import asyncio
import ssl
import time
from typing import Any
from urllib.parse import urlparse

from app.checks._answer_limit import AnswerTooLargeError, limited_answer
from app.checks._process_limit import NoProcessError
from app.checks._secret_login import secret_login
from app.checks._ssrf_policy import target_allowed
from app.checks._vetted_driver import on_a_vetted_address
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.check_error import CheckFailureKind, error_category
from app.shared.logger import get_logger
from app.shared.mysql_url import asks_for_tls, mysql_options_refusal
from app.shared.ssrf import SsrfBlockedError

try:
    import aiomysql
    from pymysql.constants import CR

    AIOMYSQL_AVAILABLE = True
except ImportError:
    AIOMYSQL_AVAILABLE = False


logger = get_logger("luxswirl.agent.checks.mysql")

# CLIENT_SSL: the capability flag a server's handshake sets when it speaks TLS.
_CLIENT_SSL = 0x800
# How many rows are read before the event loop's other tasks get a turn.
_ROWS_A_TURN = 500


class MySQLTlsUnavailableError(Exception):
    """The connection string asks for TLS and the server's handshake offers none."""


def tls_context(connection_string: str) -> ssl.SSLContext | None:
    """The TLS context the connection string's options ask for: a verifying one for
    `ssl=true`, none for `ssl=false` or no option.

    Raises:
        CheckConfigError: They hold anything else, which the check would not act on.
    """
    refusal = mysql_options_refusal(connection_string)
    if refusal:
        raise CheckConfigError(refusal)
    return ssl.create_default_context() if asks_for_tls(connection_string) else None


async def connect_mysql(
    *, tls: ssl.SSLContext | None, host: str, connect_timeout: float, **params: Any
) -> Any:
    """Open a MySQL connection on an address of `host` the SSRF policy allows, over TLS
    when `tls` is given. The addresses share `connect_timeout`.

    Raises:
        CheckConfigError, SsrfBlockedError, NoProcessError: As a lookup raises them.
        MySQLTlsUnavailableError: TLS was asked for and the server offers none.
        aiomysql.Error: The driver's own, for all else.
    """
    ends = time.monotonic() + connect_timeout

    async def dial(address: str, left: int) -> Any:
        share = max(0.0, ends - time.monotonic()) / left
        try:
            return await _connect_to(
                address, host, tls=tls, connect_timeout=share, **params
            )
        except aiomysql.OperationalError as e:
            # The driver's word for a connection that failed; any other error is the
            # server's own, which another address would only repeat.
            failed = e.__cause__
            if e.args[:1] != (CR.CR_CONN_HOST_ERROR,) or not isinstance(
                failed, OSError
            ):
                raise
        # Out here, or the two errors would each be the other's cause.
        raise failed

    try:
        return await on_a_vetted_address(host, dial)
    except OSError as e:
        raise aiomysql.OperationalError(
            CR.CR_CONN_HOST_ERROR, "Can't connect to MySQL server"
        ) from e


async def _connect_to(
    address: str, name: str, *, tls: ssl.SSLContext | None, **params: Any
) -> Any:
    """A connection to one address, whose certificate is checked against `name`.

    With TLS, the server's handshake must offer it before anything is sent back:
    aiomysql itself would go on in plain text, login included.
    """
    if tls is None:
        return await aiomysql.connect(host=address, **params)
    conn = aiomysql.Connection(host=address, ssl=tls, **params)
    authenticate = conn._request_authentication

    async def tls_first() -> None:
        if not conn.server_capabilities & _CLIENT_SSL:
            raise MySQLTlsUnavailableError
        # The driver has dialled its host, and next checks the certificate against it.
        conn._host = name
        await authenticate()

    conn._request_authentication = tls_first
    try:
        await conn._connect()
    except asyncio.CancelledError:
        # aiomysql closes it after any other failure.
        conn.close()
        raise
    return conn


def _tls_failure(error: BaseException) -> str | None:
    """What a connection that failed in its TLS handshake says, or None."""
    cause: BaseException | None = error
    while cause is not None and not isinstance(cause, ssl.SSLError):
        cause = cause.__cause__ or cause.__context__
    if isinstance(cause, ssl.SSLCertVerificationError):
        return f"TLS certificate not trusted: {cause.verify_message}"
    if cause is not None:
        return "TLS handshake failed"
    return None


class MySQLCheck(BaseCheck):
    """Check for MySQL/MariaDB database connectivity and query execution."""

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate MySQL-specific configuration.

        Args:
            config: The check configuration to validate

        Raises:
            CheckConfigError: If required configuration fields are missing or invalid
        """
        super().validate_config(config)

        if not AIOMYSQL_AVAILABLE:
            raise CheckConfigError(
                "MySQL check requires aiomysql library. Install with: pip install aiomysql"
            )

        if "connection_string" not in config and "target" not in config:
            raise CheckConfigError(
                f"MySQL check {config.get('name', 'unnamed')} must have a 'connection_string' or 'target'"
            )

        # Validate connection string format
        connection_string = config.get("connection_string") or config.get("target")
        if not isinstance(connection_string, str):
            raise CheckConfigError(
                f"MySQL connection string must be text, not "
                f"{type(connection_string).__name__}. "
                "Expected format: mysql://username:password@host:port/database"
            )
        # Neither message quotes the string, nor the parser's error, which does.
        try:
            scheme = urlparse(connection_string).scheme
        except ValueError:
            raise CheckConfigError(
                "MySQL connection string cannot be parsed. "
                "Expected format: mysql://username:password@host:port/database"
            ) from None
        if scheme not in ["mysql", "mariadb"]:
            raise CheckConfigError(
                "Invalid MySQL connection string scheme: it must be mysql:// or mariadb://. "
                "Expected format: mysql://username:password@host:port/database"
            )

    def _parse_connection_string(self, connection_string: str) -> dict[str, str | int]:
        """Parse MySQL connection string into components.

        Args:
            connection_string: Connection string in format mysql://user:pass@host:port/db

        Returns:
            Dictionary with host, port, user, password, database keys

        Raises:
            CheckConfigError: The port is not a number in range.
        """
        parsed = urlparse(connection_string)

        try:
            port = parsed.port or 3306
        # The parser's message quotes what it read as a port: a password holding a `/`.
        except ValueError:
            raise CheckConfigError("Invalid port") from None

        return {
            "host": parsed.hostname or "localhost",
            "port": port,
            "user": parsed.username or "",
            "password": parsed.password or "",
            "database": parsed.path.lstrip("/") if parsed.path else "",
        }

    async def run(self) -> dict[str, Any]:
        """Execute the MySQL check.

        Returns:
            A dictionary containing the check result
        """
        # Get connection string from either 'connection_string' or 'target'
        connection_string = self.config.get("connection_string") or self.config.get(
            "target"
        )
        query = self.config.get("query", "SELECT 1")  # Default health check query
        timeout = self.config.get("timeout", 5)
        retries = self.config.get("retries", 1)

        # Parse connection string
        if not isinstance(connection_string, str):
            raise ValueError("Connection string must be provided")
        by_secret = secret_login(connection_string, self.config)
        if by_secret is None:
            tls = tls_context(connection_string)
            conn_params = self._parse_connection_string(connection_string)
        else:
            tls = by_secret.tls
            conn_params = {
                "host": by_secret.login.origin.host,
                "port": by_secret.login.origin.port,
                "user": by_secret.login.user,
                "password": by_secret.password,
                "database": by_secret.login.database,
            }
            connection_string = by_secret.address
        host = conn_params["host"]
        port = conn_params["port"]
        database = conn_params["database"]

        # SSRF: block a connection host that resolves into a blocked range.
        await target_allowed(connection_string, database=True)

        success = False
        connection_latency_ms = None
        query_latency_ms = None
        total_latency_ms = None
        error = None
        error_type: CheckFailureKind | None = None
        additional_data = {
            "host": host,
            "port": port,
            "database": database,
            "query": query,
        }

        # Try check with retries
        for _attempt in range(retries):
            conn = None
            try:
                # Measure connection time
                start_time = self.start_timer()

                # Establish connection
                conn = await connect_mysql(
                    tls=tls,
                    host=str(host),
                    port=conn_params["port"],
                    user=conn_params["user"],
                    password=conn_params["password"],
                    db=conn_params["database"],
                    connect_timeout=timeout,
                )

                connection_latency_ms = self.stop_timer(start_time)
                additional_data["connection_latency_ms"] = connection_latency_ms

                # Measure query time
                query_start_time = self.start_timer()

                # Execute query. The rows are counted as they come, never held.
                with limited_answer(conn._writer.transport) as limited:
                    # Never closed: its close reads the rest of the answer, however
                    # long that takes, and fails where a cancel already dropped the
                    # connection, which would hide the cancel. The connection is
                    # dropped below instead.
                    cursor = await conn.cursor(aiomysql.SSCursor)
                    await cursor.execute(query)
                    columns = [desc[0] for desc in cursor.description or ()]
                    row_count = 0
                    while await cursor.fetchone() is not None:
                        row_count += 1
                        limited.count_rows(1)
                        if row_count % _ROWS_A_TURN == 0:
                            # Rows already received are read with no wait, so
                            # the agent's other tasks get their turn here.
                            await asyncio.sleep(0)

                query_latency_ms = self.stop_timer(query_start_time)
                additional_data["query_latency_ms"] = query_latency_ms

                # Calculate total latency
                total_latency_ms = self.stop_timer(start_time)

                # Store query result info (row count, not actual data for security)
                additional_data["row_count"] = row_count
                if columns:
                    additional_data["columns"] = columns

                # If we get here, the check succeeded
                success = True
                break

            except CheckConfigError, SsrfBlockedError, NoProcessError:
                # The executor's to report, as from the check above.
                raise

            except AnswerTooLargeError as e:
                # Not retried: a retry would read as much again.
                error = str(e)
                error_type = CheckFailureKind.INVALID_RESPONSE
                break

            except MySQLTlsUnavailableError:
                error = (
                    "The server offers no TLS and the connection string asks for it "
                    "(ssl=true): the login was not sent"
                )
                error_type = CheckFailureKind.CONNECTION_ERROR
                continue

            except aiomysql.OperationalError as e:
                # Connection or operational errors
                error_code = e.args[0] if e.args else None
                tls_failure = _tls_failure(e)

                if tls_failure is not None:
                    error = tls_failure
                    error_type = CheckFailureKind.CONNECTION_ERROR
                elif error_code == 1045:
                    error = "Authentication failed - invalid username or password"
                    error_type = CheckFailureKind.AUTHENTICATION_ERROR
                elif error_code == 1049:
                    error = f"Database does not exist: {database}"
                    error_type = CheckFailureKind.CONNECTION_ERROR
                elif error_code == 2003:
                    error = f"Cannot connect to {host}:{port} - connection refused"
                    error_type = CheckFailureKind.CONNECTION_ERROR
                elif error_code == 2005:
                    error = f"Unknown MySQL server host: {host}"
                    error_type = CheckFailureKind.CONNECTION_ERROR
                elif error_code == 2006:
                    error = "MySQL server has gone away"
                    error_type = CheckFailureKind.CONNECTION_ERROR
                elif error_code == 2013:
                    error = "Lost connection to MySQL server during query"
                    error_type = CheckFailureKind.CONNECTION_ERROR
                else:
                    error = f"MySQL operational error: {str(e)}"
                    error_type = CheckFailureKind.CONNECTION_ERROR
                continue

            except aiomysql.ProgrammingError as e:
                # SQL syntax or programming errors
                error = f"SQL syntax error in query: {str(e)}"
                error_type = CheckFailureKind.QUERY_ERROR
                # Record connection time even if query failed
                if connection_latency_ms:
                    additional_data["connection_latency_ms"] = connection_latency_ms
                continue

            except aiomysql.IntegrityError as e:
                # Integrity constraint violations
                error = f"Database integrity error: {str(e)}"
                error_type = CheckFailureKind.QUERY_ERROR
                # Record connection time even if query failed
                if connection_latency_ms:
                    additional_data["connection_latency_ms"] = connection_latency_ms
                continue

            except aiomysql.DatabaseError as e:
                # Generic database errors
                error = f"MySQL database error: {str(e)}"
                error_type = CheckFailureKind.DATABASE_ERROR
                # Record connection time even if query failed
                if connection_latency_ms:
                    additional_data["connection_latency_ms"] = connection_latency_ms
                continue

            except TimeoutError:
                error = f"Connection/query timed out after {timeout}s"
                error_type = CheckFailureKind.TIMEOUT_ERROR
                continue

            except UnicodeEncodeError:
                # Not quoted: the error names a character of the password.
                error = "The user name or password has a character MySQL's login cannot encode"
                error_type = CheckFailureKind.AUTHENTICATION_ERROR
                continue

            # swallowed-exceptions: the failure is the check's result, sent to the
            # server; its traceback goes to DEBUG so a failure that recurs every
            # interval cannot flood the log.
            except Exception as e:
                logger.debug(
                    "MySQL check hit an unexpected error",
                    exc_info=True,
                    extra={"check_name": self.name},
                )
                error = f"Unexpected error: {str(e)}"
                error_type = CheckFailureKind.UNKNOWN_ERROR
                continue

            finally:
                # Always close the connection
                if conn:
                    try:
                        conn.close()
                    # swallowed-exceptions: best-effort close after the result is already decided
                    except Exception as close_error:
                        # Best-effort close: a failure here must not mask the
                        # check result, but a connection we cannot close is a
                        # leak worth seeing in the log.
                        logger.warning(
                            "Failed to close MySQL connection after check",
                            exc_info=True,
                            extra={"error_type": type(close_error).__name__},
                        )

        # Create the result with MySQL data in metrics
        return self.create_result(
            success=success,
            latency_ms=total_latency_ms,  # Total latency for overall metric
            error=error,
            error_type=error_type,
            metrics={
                "mysql": {
                    "host": host,
                    "port": port,
                    "database": database,
                    "query": query,
                    "connection_latency_ms": connection_latency_ms,
                    "query_latency_ms": query_latency_ms,
                    "row_count": additional_data.get("row_count"),
                    "columns": additional_data.get("columns"),
                    # The category, as every release reads it; none on a success.
                    "error_type": (None if success else error_category(error_type)),
                }
            },
        )
