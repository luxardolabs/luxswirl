"""Which check-type fields live in `check_config`, and the packing both ways.

A pure domain contract — no session, no I/O — so it sits in `app/core/`
alongside `synthetic_security` and `check_target_validator`. It is PUBLIC, not a
`_`-helper of the core service: the mapping IS the check-config contract, and it
has focused tests of its own, which is the signal that it is a capability rather
than one service's implementation detail.

It exists because
`create_check` and `update_check` each carried their own verbatim copy of the
type→fields map, and `update_check` carried a THIRD, hand-flattened copy as its
`all_config_fields` list. Add a field to the `http` check type and you had to
remember all three: miss the create copy and the UI silently drops the value;
miss the update copy and an edit silently drops it; miss the flattened list and
a non-column field reaches `setattr` and raises.

There is one map now, and the flat set is derived from it rather than written
out again.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.core.exceptions import ValidationException
from app.schemas.check_schema import CheckCreate, CheckUpdate, CheckView
from app.shared.check_assertion import require_assertions_of
from app.shared.request_settings import require_request_of

if TYPE_CHECKING:
    from app.models.check_model import Check

# The check-type-specific fields that are packed into the `check_config` JSONB
# rather than stored as columns. A check type absent from this map has no
# type-specific config.
TYPE_FIELDS: dict[str, tuple[str, ...]] = {
    "http": (
        "http_method",
        "verify_ssl",
        "expected_status",
        "accepted_statuses",
        "assertions",
        "keep_failed_answer",
        "headers",
        "body",
        "connect_to",
    ),
    "json": (
        "http_method",
        "verify_ssl",
        "expected_status",
        "accepted_statuses",
        "assertions",
        "keep_failed_answer",
        "headers",
        "body",
        "connect_to",
        "json_path",
        "expected_value",
    ),
    "tcp": ("tls",),
    "dns": ("record_type", "nameserver", "port", "expect_value"),
    "mysql": ("connection_string", "query"),
    "postgres": ("connection_string", "query"),
    "synthetic": ("script_ref", "script_params", "script_secrets"),
}

# DERIVED, never hand-written: every name that belongs in check_config for any
# check type. update_check uses it to strip config keys out of the update dict
# before the remainder reaches setattr — a name missing from here would be set
# as a model attribute that does not exist.
ALL_CONFIG_FIELDS: frozenset[str] = frozenset(
    field for fields in TYPE_FIELDS.values() for field in fields
)


# What an agent uses for a setting a check has none of (`_transform_check_config` and the
# checks in apps/agent). The edit and clone forms show it. A dns check's record type is
# not here: every write of a check with none gives it one.
UNSET_RUNS_AS: dict[str, str | int | bool] = {
    "interval_seconds": 60,
    "timeout_seconds": 5,
    "retry_attempts": 0,
    "http_method": "GET",
    "verify_ssl": True,
    "expected_status": 200,
    "nameserver": "1.1.1.1",
    "port": 53,
}


def left_unset(changes: CheckUpdate, check: CheckView) -> CheckUpdate:
    """`changes` without each setting `check` has none of that they give the value it
    runs as already: a form saved as it opened stores nothing."""
    unset = {
        field
        for field, runs_as in UNSET_RUNS_AS.items()
        if getattr(check, field) is None and getattr(changes, field) == runs_as
    }
    if check.accepted_statuses:
        # It is judged by those: 200 is a change.
        unset.discard("expected_status")
    return CheckUpdate(**changes.model_dump(exclude_unset=True, exclude=unset))


def _is_set(value: object) -> bool:
    """Whether a value is worth storing. An empty string is the form's "unset", and
    no headers, or no secrets, are none.

    `object`, not `Any`: this compares and never dereferences, so it genuinely
    takes any config scalar — while `Any` would blind mypy at a boundary that
    has a real type.
    """
    return value is not None and value not in ("", {}, [])


_OFF_UNLESS_ON = frozenset({"keep_failed_answer", "tls"})


def _stored(config: Mapping[str, Any]) -> dict[str, Any]:
    """The settings of `config` that are stored: those set to something. One
    that is off unless it is on says nothing when it is off."""
    return {
        field: value
        for field, value in config.items()
        if _is_set(value) and not (field in _OFF_UNLESS_ON and value is False)
    }


def pack_config(data: CheckCreate, check_type: str) -> dict[str, Any]:
    """The `check_config` for a NEW check, from a create schema.

    Reads only the fields that belong to `check_type`, so a value left over
    from another type's form cannot be persisted against this one.
    """
    fields = TYPE_FIELDS.get(check_type, ())
    return _stored({field: getattr(data, field, None) for field in fields})


def keep_type_fields(config: dict[str, Any], check_type: str) -> dict[str, Any]:
    """`config` without the fields of other check types.

    For a check whose type changes: a database check turned into an http
    check must not keep its connection string. Keys outside every type's
    fields are kept.
    """
    own = set(TYPE_FIELDS.get(check_type, ()))
    return {
        key: value
        for key, value in config.items()
        if key not in ALL_CONFIG_FIELDS or key in own
    }


# What every check holds: a clone sent one as null keeps its source's.
_NEVER_NULL = frozenset(
    {
        "display_name",
        "check_type",
        "target",
        "enabled",
        "timeout_seconds",
        "retry_interval_seconds",
        "assignment_mode",
    }
)


def _replaced_status(changes: Mapping[str, Any]) -> dict[str, None]:
    """The status rule that `changes` puts another in place of: one status
    replaces a list of them, and a list the one."""
    if _is_set(changes.get("accepted_statuses")):
        return {"expected_status": None}
    if _is_set(changes.get("expected_status")):
        return {"accepted_statuses": None}
    return {}


def cloned_statuses(source: Check, overrides: Mapping[str, Any]) -> dict[str, Any]:
    """The status rule a clone of `source` is made with: its source's, unless
    `overrides` names one or clears it."""
    kept = {
        "expected_status": source.expected_status,
        "accepted_statuses": source.accepted_statuses,
    }
    named = {field: overrides[field] for field in kept if field in overrides}
    return kept | named | _replaced_status(named)


def merged_config(
    current: Mapping[str, Any] | None, updates: Mapping[str, Any], check_type: str
) -> dict[str, Any]:
    """The `check_config` after `updates` (`take_config_updates`): a field set to
    None leaves it, a status rule takes the place of the other one, and no other
    check type's field stays in it."""
    merged = keep_type_fields(
        {**(current or {}), **updates, **_replaced_status(updates)}, check_type
    )
    return _stored(merged)


def require_judgeable(config: Mapping[str, Any], check_type: str) -> None:
    """Refuse a `check_config` whose assertions a check of `check_type` cannot judge, or
    whose request it cannot send, once a change is merged into it.

    Raises:
        ValidationException: It says what the type takes.
    """
    try:
        require_assertions_of(
            check_type, config.get("assertions"), config.get("http_method")
        )
        require_request_of(
            check_type,
            headers=config.get("headers"),
            body=config.get("body"),
            connect_to=config.get("connect_to"),
            method=config.get("http_method"),
        )
    except ValueError as e:
        raise ValidationException(str(e)) from e


def cloned_assertions(
    source: Check, overrides: Mapping[str, Any]
) -> list[dict[str, Any]] | None:
    """What a clone of `source` asserts: what its source does, unless `overrides`
    says, or makes it a check of another type."""
    if "assertions" in overrides:
        named: list[dict[str, Any]] | None = overrides["assertions"]
        return named
    if overrides.get("check_type", source.check_type) != source.check_type:
        return None
    return source.assertions


def cloned_request(source: Check, overrides: Mapping[str, Any]) -> dict[str, Any]:
    """What a clone of `source` sends and where it connects: as its source does, unless
    `overrides` says, or makes it a check of a type that sends no request."""
    sends = overrides.get("check_type", source.check_type) in ("http", "json")
    return {
        field: overrides.get(field, getattr(source, field) if sends else None)
        for field in ("headers", "body", "connect_to")
    }


def cloned_script(source: Check, overrides: Mapping[str, Any]) -> dict[str, Any]:
    """The script a clone of `source` runs, and what it is given: its source's, unless
    `overrides` says. A script of its own takes a shared one's place, and the reverse."""
    fields = ("script_code", "script_ref", "script_params", "script_secrets")
    if overrides.get("check_type", source.check_type) != "synthetic":
        return {field: overrides.get(field) for field in fields}
    kept = {field: getattr(source, field) for field in fields}
    if overrides.get("script_ref"):
        kept["script_code"] = None
    elif overrides.get("script_code"):
        kept["script_ref"] = None
    return kept | {field: overrides[field] for field in fields if field in overrides}


def clone_overrides(overrides: CheckCreate | CheckUpdate | None) -> dict[str, Any]:
    """The fields a clone changes from its source: those the caller sent, a null
    clearing the setting. A schema default nobody sent replaces nothing."""
    if overrides is None:
        return {}
    return {
        field: value
        for field, value in overrides.model_dump(exclude_unset=True).items()
        if value is not None or field not in _NEVER_NULL
    }


def take_config_updates(update_data: dict[str, Any], check_type: str) -> dict[str, Any]:
    """POP this check type's config fields out of an update dict and return them,
    one sent empty or null as None: the check no longer sets it.

    Mutates `update_data`: every config name is removed — the ones for this
    check type into the returned dict, the rest dropped — so what remains is
    only direct model fields and is safe to `setattr`.
    """
    updates = {
        field: value if _is_set(value := update_data.pop(field)) else None
        for field in TYPE_FIELDS.get(check_type, ())
        if field in update_data
    }
    for field in ALL_CONFIG_FIELDS:
        update_data.pop(field, None)
    return updates
