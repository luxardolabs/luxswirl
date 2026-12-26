"""Re-encrypt under SECURITY__FIELD_ENCRYPTION_KEY the stored values other keys wrote.

When the server once ran under another key, both the server and
`alembic upgrade` refuse to start, naming each value the configured key cannot
read. Give this command every other key the server ever ran under, one a line,
on standard input, never as an argument, which `ps` and the shell history
would show:

    docker compose run --rm --no-deps -T luxswirl_server \\
        python -m app.scripts.reencrypt_fields < other-keys.txt

It runs without the server (the server is what refuses to start), judges every
stored encrypted value first, and writes only when each one decrypts under the
configured key or one of the others: those another key wrote are re-encrypted
under the configured key, and values still stored in plaintext are encrypted.
A value no key given reads refuses the run, with nothing changed and each such
value named. When every other key is lost, `--no-other-key` judges the
values under the configured key alone, to name them. Exit status 0 when it ran, 1 when it refused.
"""

import argparse
import asyncio
import getpass
import sys
from collections.abc import Sequence
from typing import TextIO

from app.core.exceptions import (
    UnreadableEncryptedValuesException,
    ValidationException,
)
from app.db.database import worker_session
from app.schemas.field_encryption_schema import ReencryptionReport
from app.services.core.field_encryption_core_service import FieldEncryptionCoreService


def _read_keys(stream: TextIO) -> list[str]:
    """The other keys: on a terminal, prompted for without echo until an empty
    answer; else one a line, blank lines and a byte-order mark passed over."""
    if stream.isatty():
        keys: list[str] = []
        while key := getpass.getpass(
            f"Other field-encryption key {len(keys) + 1} (empty when there are no more): "
        ).strip():
            keys.append(key)
        return keys
    lines = (line.strip() for line in stream.read().lstrip("\ufeff").splitlines())
    return [line for line in lines if line]


def _summary(report: ReencryptionReport) -> list[str]:
    lines = [
        f"Re-encrypted {len(report.reencrypted)} value(s) written under the "
        f"{report.other_keys} other key(s) given.",
        f"Encrypted {len(report.encrypted)} value(s) stored in plaintext.",
        f"Left {report.already_readable} value(s) the configured key already reads.",
    ]
    lines += [f"  re-encrypted {name}" for name in report.reencrypted]
    if report.left_too_long:
        lines.append(
            f"Left {len(report.left_too_long)} plaintext value(s) whose token "
            "would not fit the column; save each check shorter to encrypt it:"
        )
        lines += [f"  {name}" for name in report.left_too_long]
    return lines


async def reencrypt(other_keys: list[str]) -> int:
    """Run the repair with ``other_keys``: 0 when it ran, 1 when it refused."""
    try:
        async with worker_session() as db:
            report = await FieldEncryptionCoreService.reencrypt_from(db, other_keys)
    except (ValidationException, UnreadableEncryptedValuesException) as refused:
        print(f"Refused: {refused.message}", file=sys.stderr)
        return 1
    # Printed only after the transaction committed.
    print("\n".join(_summary(report)))
    return 0


def main(stdin: TextIO | None = None, argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.scripts.reencrypt_fields",
        description="Re-encrypt the stored values other field-encryption keys "
        "wrote. The other keys are read from standard input, one a line.",
    )
    parser.add_argument(
        "--no-other-key",
        action="store_true",
        help="every other key is lost: judge the values under the configured key",
    )
    asked, unknown = parser.parse_known_args(argv)
    if unknown:
        # Not repeated: it can be a key.
        print(
            "Refused: an argument is not one this command takes (keys go on "
            "standard input, one a line)",
            file=sys.stderr,
        )
        return 1
    stream = stdin if stdin is not None else sys.stdin
    if asked.no_other_key:
        if not stream.isatty() and _read_keys(stream):
            print(
                "Refused: --no-other-key is for when there is no other key to give, "
                "and standard input holds one: leave the option out",
                file=sys.stderr,
            )
            return 1
        return asyncio.run(reencrypt([]))
    other_keys = _read_keys(stream)
    if not other_keys:
        print(
            "Refused: no key on standard input (pipe in the file of other keys)",
            file=sys.stderr,
        )
        return 1
    return asyncio.run(reencrypt(other_keys))


if __name__ == "__main__":
    raise SystemExit(main(argv=sys.argv[1:]))
