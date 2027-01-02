"""
Check API core service - checks in their JSON API shape.

One builder makes every CheckResponse, so a single check and the same check in
an agent's list carry the same fields (the check-type config included). Every
operation addressed by /agents/{agent_id}/checks/{check_id} is bound to that
agent: a check under another agent is not found here.
"""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import CheckNotFoundException
from app.core.telemetry import spanned
from app.crud.shared_script_crud import SharedScriptCRUD
from app.models.check_model import Check
from app.schemas.check_schema import (
    AgentCheck,
    AgentCheckList,
    CheckListResponse,
    CheckResponse,
    CheckView,
)
from app.services.core._agent_features import judged_by
from app.services.core._secret_use import given_secrets
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_dependency_core_service import (
    CheckDependencyCoreService,
)
from app.services.core.settings_core_service import SettingsCoreService


class CheckApiCoreService:
    """Checks for the JSON API: built once, bound to the agent in the path."""

    @staticmethod
    def to_response(check: Check, agent_label: str) -> CheckResponse:
        """`check` in its API shape; `agent_label` prefixes the qualified name.

        Every stored field is spelled out (assignment, dependency, retry and the
        check-type config), so the agent's wire contract is visible here and none
        falls back to a schema default.
        """
        return CheckResponse(
            id=check.id,
            agent_id=check.agent_id,
            display_name=check.display_name,
            check_type=check.check_type,
            target=check.target,
            description=check.description,
            interval_seconds=check.interval_seconds,
            timeout_seconds=check.timeout_seconds,
            enabled=check.enabled,
            expected_status=check.expected_status,
            accepted_statuses=check.accepted_statuses,
            assertions=check.assertions,
            keep_failed_answer=check.keep_failed_answer,
            headers=check.headers,
            body=check.body,
            connect_to=check.connect_to,
            tls=check.tls,
            http_method=check.http_method,
            verify_ssl=check.verify_ssl,
            json_path=check.json_path,
            expected_value=check.expected_value,
            record_type=check.record_type,
            nameserver=check.nameserver,
            port=check.port,
            expect_value=check.expect_value,
            connection_string=check.connection_string,
            query=check.query,
            retry_attempts=check.retry_attempts,
            retry_interval_seconds=check.retry_interval_seconds,
            resend_notification_after=check.resend_notification_after,
            latency_warn_ms=check.latency_warn_ms,
            latency_fail_ms=check.latency_fail_ms,
            tags=check.tags,
            script_code=check.script_code,
            script_ref=check.script_ref,
            script_params=check.script_params,
            script_secrets=check.script_secrets,
            depends_on_check_id=check.depends_on_check_id,
            assignment_mode=check.assignment_mode,
            agent_selector=check.agent_selector,
            created_at=check.created_at,
            updated_at=check.updated_at,
            fully_qualified_name=f"{agent_label}:{check.display_name}",
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_check_view(
        db: AsyncSession, check_id: UUID, *, include_script_code: bool = False
    ) -> CheckView:
        """One check as the web panels read it.

        Raises:
            CheckNotFoundException: If there is no such check
        """
        check = await CheckCoreService.get_check_by_id(
            db, check_id, include_script_code=include_script_code
        )
        if check is None:
            raise CheckNotFoundException("unknown", str(check_id))
        return CheckView.model_validate(check)

    @staticmethod
    @spanned()
    async def list_potential_dependent_views(
        db: AsyncSession, parent_check_id: UUID
    ) -> list[CheckView]:
        """The checks that could depend on `parent_check_id`, for its panel."""
        return [
            CheckView.model_validate(check)
            for check in await CheckDependencyCoreService.list_potential_dependents(
                db, parent_check_id
            )
        ]

    @staticmethod
    @spanned()
    async def list_all_check_views(db: AsyncSession) -> list[CheckView]:
        """Every check, for pickers that list them with their agent."""
        return [
            CheckView.model_validate(check)
            for check in await CheckCoreService.list_all_checks(db)
        ]

    @staticmethod
    def build_check_list_response(
        checks: list[Check], agent_name: str | None = None
    ) -> CheckListResponse:
        """An agent's checks as its check-list response, with counts."""
        responses = [
            CheckApiCoreService.to_response(check, agent_name or str(check.agent_id))
            for check in checks
        ]
        enabled = sum(1 for check in checks if check.enabled)
        return CheckListResponse(
            checks=responses,
            total=len(responses),
            enabled_count=enabled,
            disabled_count=len(responses) - enabled,
        )

    @staticmethod
    @spanned(ids=("agent_id",))
    async def check_list_for_agent(
        db: AsyncSession,
        agent_id: UUID,
        *,
        verified_key_hash: str | None,
        features: Collection[str] = (),
    ) -> AgentCheckList:
        """The checks `agent_id` should run and, by the `features` it names, can
        judge, as the agent's check-list response, each with the stored secrets it
        refers to (`given_secrets`).

        The list carries the checks' decrypted configs, so once it is built the
        agent is judged again against `verified_key_hash`, the key hash its key
        was checked against (`AgentCoreService.require_still_admitted`).

        Raises:
            AgentNotFoundException: If the agent does not exist
            AuthenticationException: If the agent's key changed meanwhile
            AuthorizationException: If the agent left active meanwhile
        """
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        placed = await AgentAssignmentCoreService.get_checks_for_agent(db, agent)
        version = await AgentAssignmentCoreService.config_version(db, agent, placed)
        checks = judged_by(placed, agent_id, features)
        protection = await SettingsCoreService.get_network_protection(db)
        listed = CheckApiCoreService.build_check_list_response(checks, agent.agent_name)
        given = await given_secrets(db, agent, checks)
        shared = {check.id: check.script_id for check in checks if check.script_id}
        codes = await SharedScriptCRUD.codes(db, set(shared.values())) if shared else {}
        response = AgentCheckList(
            checks=[
                AgentCheck(
                    **{
                        **dict(check),
                        # An agent runs a shared script as it does a check's own.
                        "script_code": (
                            codes.get(shared[check.id])
                            if check.id in shared
                            else check.script_code
                        ),
                    },
                    secrets=given.get(check.id, []),
                )
                for check in listed.checks
            ],
            total=listed.total,
            enabled_count=listed.enabled_count,
            disabled_count=listed.disabled_count,
            block_private_networks=protection.block_private_networks,
            config_version=version,
        )
        await AgentCoreService.require_still_admitted(db, agent_id, verified_key_hash)
        return response
