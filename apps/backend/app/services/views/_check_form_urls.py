"""The check form panel's links, resolved by route name.

Every mode of the panel (create, edit, clone) and the dependents panel render
from these, so each route's name is read in one place.
"""

from uuid import UUID

from fastapi import Request

from app.schemas.check_schema import CheckCreateUrls, CheckFormUrls


def build_alerts_page_url(request: Request) -> str:
    """Where the check form sends someone with no alerts configured yet.

    A page, not a check action — so it is NOT in CheckFormUrls: that bundle is
    keyed on a check_id, and the CREATE form has no check yet. Putting it there
    made /checks/create-form raise UndefinedError on `form_urls`.
    """
    return str(request.url_for("settings.alerts").path)


def build_check_create_urls(request: Request) -> CheckCreateUrls:
    """The check form panel's check-independent actions, resolved by route name.

    Every mode of the panel (create, edit, clone) renders the assignment-mode
    selector and the bulk-import preview, so every mode's context carries these.
    """

    def u(name: str) -> str:
        return str(request.app.url_path_for(name))

    return CheckCreateUrls(
        create=u("checks.create"),
        assignment_mode_selector=u("checks.assignment_mode_selector"),
        retry_room=u("checks.retry_room"),
        bulk_preview=u("checks.bulk_preview"),
        test=u("checks.test"),
    )


def build_check_form_urls(request: Request, check_id: UUID) -> CheckFormUrls:
    """Resolve the check form / dependents panel hrefs by route name."""

    def u(name: str) -> str:
        return str(request.url_for(name, check_id=check_id).path)

    return CheckFormUrls(
        clone=u("checks.clone"),
        update=u("checks.update"),
        test=u("checks.test_edit"),
        dependents=u("check_dependents.index"),
        update_dependents=u("check_dependents.update"),
    )
