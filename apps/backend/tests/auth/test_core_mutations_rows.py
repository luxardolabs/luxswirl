"""What a refused user left in the tables: nothing. The cases of test_core_mutations.py,
read back by another session once the caller's has committed.
"""

from __future__ import annotations

import inspect

import pytest
from app.core.exceptions import LuxSwirlException
from app.db.database import AsyncSessionLocal
from fixtures.core_mutations import Case
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

# Every table the methods write to.
TABLES = ("users", "sessions", "api_tokens", "maintenance_jobs", "audit_api_calls")


async def _stored() -> dict[str, list[str]]:
    async with AsyncSessionLocal() as other:
        return {
            table: list(
                await other.scalars(
                    text(f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY t.id")
                )
            )
            for table in TABLES
        }


async def test_a_refused_user_changes_no_row_and_the_permitted_one_does(
    db: AsyncSession, core_mutation_cases: dict[str, list[Case]]
) -> None:
    for method, cases in core_mutation_cases.items():
        name = method.rpartition(".")[2]
        for make in cases:
            case = await make()
            call = getattr(case["service"], name)
            await db.commit()
            before = await _stored()

            for user in case.get("denied", ()):
                with pytest.raises(LuxSwirlException):
                    await call(**case["arguments"], **{case["actor"]: user})
                await db.commit()
                assert await _stored() == before, f"{method}: {make.__name__}"

            done = call(**case["arguments"], **{case["actor"]: case["allowed"]})
            assert inspect.isawaitable(done)
            await done
            await db.commit()
            assert await _stored() != before, f"{method}: {make.__name__}"
