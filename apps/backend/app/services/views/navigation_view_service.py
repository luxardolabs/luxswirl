# luxarch:navigation-registry asset v1 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit navigation-registry`.
"""The app's navigation: the one list of the links its pages share.

`luxarch --emit navigation-registry`. Drop in at app/services/views/navigation_view_service.py. The
templates' context processor hands every template `navigation`, once, where the app builds its
templates:

    from app.services.views.navigation_view_service import navigation_context

    templates = Jinja2Templates(
        directory="app/templates/web", context_processors=[navigation_context]
    )

and a layout draws a group of it with the macros of `luxarch --emit navigation-macros`:

    {% call nav_bar(navigation, navigation.groups.main) %}LuxExample{% endcall %}

A link is a label and a route name, so a renamed path follows and an unknown name fails the first
render. The current page's item is `active`: the one whose path is the page's, or else the nearest one
above it. The standard is `luxarch --playbook component-macros`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from fastapi import Request


@dataclass(frozen=True)
class NavEntry:
    """One link as the registry states it. With no `route` it is a heading over its `children`."""

    label: str
    route: str = ""
    icon: str = ""
    children: tuple[NavEntry, ...] = ()
    params: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NavItem:
    """One link as a template draws it."""

    label: str
    url: str = ""
    active: bool = False
    icon: str = ""
    children: tuple[NavItem, ...] = ()


@dataclass(frozen=True)
class Navigation:
    """What every template gets as `navigation`."""

    home: str
    groups: Mapping[str, tuple[NavItem, ...]]
    sign_out: NavItem | None


# --- EDIT THIS: the route the brand links to.
HOME = "dashboard.index"

# --- EDIT THIS: the route that ends the session (a POST), or None in an app with no sign-in.
SIGN_OUT: NavEntry | None = NavEntry(
    "Logout", "auth.logout", icon="arrow-right-on-rectangle"
)

# --- EDIT THIS: every link the app's pages share, by where it is drawn.
NAVIGATION: dict[str, tuple[NavEntry, ...]] = {
    # The sidebar, down to the reader's account. A heading is drawn as a line.
    "main": (
        NavEntry("Dashboard", "dashboard.index", icon="squares-2x2"),
        NavEntry("Outages", "outages.index", icon="exclamation-triangle"),
        NavEntry(
            "Operations",
            children=(
                NavEntry("Jobs", "jobs.index", icon="briefcase"),
                NavEntry("Status Pages", "status_pages.index", icon="globe-alt"),
                NavEntry("Alerting", "alerting.index", icon="bell-alert"),
                NavEntry(
                    "Notification Logs",
                    "notification_logs.index",
                    icon="document-text",
                ),
                NavEntry(
                    "Maintenance",
                    "maintenance_windows.index",
                    icon="wrench-screwdriver",
                ),
                NavEntry("Reports", "summary_reports.index", icon="envelope"),
            ),
        ),
        NavEntry(
            "Infrastructure",
            children=(NavEntry("Agents", "agents.index", icon="server-stack"),),
        ),
    ),
    # The sidebar, above and below My Account, which is a panel and no page.
    "configuration": (NavEntry("Settings", "settings.index", icon="cog-6-tooth"),),
    "system": (
        NavEntry("Scheduler", "scheduler.index", icon="clock"),
        NavEntry("Database Health", "database_health.index", icon="circle-stack"),
    ),
    # The tabs of the settings pages.
    "settings": (
        NavEntry("Notifications", "settings.notifications"),
        NavEntry("Alerts", "settings.alerts"),
        NavEntry("Registration Keys", "settings.registration_keys"),
        NavEntry("Secrets", "secrets.index"),
        NavEntry("Scripts", "scripts.index"),
        NavEntry("Defaults", "settings.defaults"),
        NavEntry("Users", "users.index"),
        NavEntry("API Activity", "api_activity.index"),
        NavEntry("Components", "settings.components"),
        NavEntry("Logo Demo", "settings.logo_demo"),
    ),
}

# The groups whose every page is an administrator's.
ADMIN_LINKS = {
    entry.route
    for group in ("configuration", "system", "settings")
    for entry in NAVIGATION[group]
}


# --- EDIT THIS: whether this request's viewer is offered the link. The route still refuses them.
def is_shown(entry: NavEntry, request: Request) -> bool:
    """Everyone is offered every link but an administrator's. The web's sign-in says who
    the reader is (`get_current_user_web`). A page drawn with nobody signed in yet, such
    as the one for an address no route serves, keeps them all: an administrator would
    lose theirs there."""
    return entry.route not in ADMIN_LINKS or getattr(
        request.state, "reader_is_admin", True
    )


# -----------------------------------------------------------------------------------------------


def _covers(url: str, current: str) -> bool:
    """The page at `current` is the one at `url`, or beneath it. A root covers only itself."""
    base = url.rstrip("/")
    return current == url or (bool(base) and current.startswith(f"{base}/"))


class NavigationViewService:
    def __init__(self, request: Request) -> None:
        self.request = request

    def get_navigation(self) -> Navigation:
        """Every group's links for this request, each resolved from its route name."""
        return Navigation(
            home=self._url(NavEntry("Home", HOME)),
            groups={name: self._group(rows) for name, rows in NAVIGATION.items()},
            sign_out=self._sign_out(),
        )

    def _url(self, entry: NavEntry) -> str:
        if not entry.route:
            return ""
        return str(self.request.app.url_path_for(entry.route, **entry.params))

    def _sign_out(self) -> NavItem | None:
        if SIGN_OUT is None or not is_shown(SIGN_OUT, self.request):
            return None
        return NavItem(
            label=SIGN_OUT.label, url=self._url(SIGN_OUT), icon=SIGN_OUT.icon
        )

    def _group(self, entries: tuple[NavEntry, ...]) -> tuple[NavItem, ...]:
        current = self.request.url.path
        covering = [u for u in self._urls(entries) if _covers(u, current)]
        return self._items(entries, max(covering, key=len, default=""))

    def _urls(self, entries: tuple[NavEntry, ...]) -> list[str]:
        out: list[str] = []
        for entry in entries:
            if is_shown(entry, self.request):
                out += [self._url(entry), *self._urls(entry.children)]
        return [u for u in out if u]

    def _items(self, entries: tuple[NavEntry, ...], active: str) -> tuple[NavItem, ...]:
        """The items a viewer is offered. A heading whose links are all hidden is hidden too."""
        out: list[NavItem] = []
        for entry in entries:
            if not is_shown(entry, self.request):
                continue
            url, children = self._url(entry), self._items(entry.children, active)
            if url or children:
                out.append(
                    NavItem(
                        label=entry.label,
                        url=url,
                        active=bool(url) and url == active,
                        icon=entry.icon,
                        children=children,
                    )
                )
        return tuple(out)


def navigation_context(request: Request) -> dict[str, Navigation]:
    """The templates' context processor: `navigation`, for every render."""
    return {"navigation": NavigationViewService(request).get_navigation()}
