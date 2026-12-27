"""
Alert form service - handles web form data parsing for alerts.

This service handles the parsing of web form data for alert creation/updates,
including checkbox collection and threshold extraction.
"""

import math
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from app.schemas.alert_schema import AlertFormData
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.alert_form")


class AlertFormViewService:
    """Service for parsing alert form data."""

    @staticmethod
    def parse_threshold(typed: object) -> float:
        """A typed threshold, in milliseconds: a whole one is stored as typed, with
        no decimals.

        Raises:
            ValueError: It is no number.
        """
        try:
            value = float(str(typed))
        except ValueError:
            value = math.nan
        if not math.isfinite(value):
            raise ValueError("The threshold must be a number of milliseconds")
        return int(value) if value.is_integer() else value

    @staticmethod
    def parse_threshold_config(form: Mapping[str, object]) -> dict[str, Any]:
        """The trigger config of a latency alert as its form asks for it: over each
        check's own limit, or past the number typed.

        Raises:
            ValueError: What was typed is no number.
        """
        metric = form.get("trigger_threshold_metric", "latency_ms")
        if form.get("trigger_threshold_limit") == "check":
            return {"metric": metric, "operator": ">", "check_limit": True}
        return {
            "metric": metric,
            "operator": form.get("trigger_threshold_operator", ">"),
            "value": AlertFormViewService.parse_threshold(
                form.get("trigger_threshold_value", "1000")
            ),
        }

    @staticmethod
    def parse_days(form: Mapping[str, object]) -> list[int]:
        """The days before expiry ticked, lowest first.

        Raises:
            ValueError: None is, so the alert would never fire.
        """
        days = sorted(
            int(str(value))
            for key, value in form.items()
            if key.startswith("trigger_days_threshold_")
        )
        if not days:
            raise ValueError("Choose at least one number of days before expiry")
        return days

    @staticmethod
    def parse_alert_form(form: dict[str, Any]) -> AlertFormData:
        """
        Parse alert form data for providers and checks.

        Extracts:
        - Provider IDs from checkboxes (prefix: "provider_")
        - Check IDs from checkboxes (prefix: "check_")

        Args:
            form: Form data dictionary

        Returns:
            AlertFormData with parsed values
        """
        # Collect provider IDs from checkboxes (parsed to UUID at the boundary)
        provider_ids: list[UUID] = []
        for key in form:
            if key.startswith("provider_"):
                provider_ids.append(UUID(form[key]))

        # Collect check IDs from checkboxes (parsed to UUID at the boundary)
        check_ids: list[UUID] = []
        for key in form:
            if key.startswith("check_"):
                check_ids.append(UUID(form[key]))

        return AlertFormData(
            provider_ids=provider_ids,
            check_ids=check_ids,
        )
