"""The pages a browser shows while an app asks for access: templates, language, headers.

Shared by the routes of ``api/routes/oauth.py`` and by the middleware that answers
before them, which must not import the routes (#3427).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from auth.host_profile import request_profile_id
from auth.profile_display import profile_display_name
from config.host_profiles import DEFAULT_PROFILE_ID
from models.auth import User
from utils.exceptions import QuotaExceededError, RateLimitError
from utils.oauth_messages import get_oauth_messages, get_profile_oauth_messages

TEMPLATES_DIR = Path(__file__).parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

#: The address a browser shows while an app asks for access.
_CONSENT_PATH: Final = "/api/v1/oauth/authorize"

# #2199: the consent page carries the session's CSRF token, so it is neither
# stored by a cache nor framed by another page (framing would let a page click
# Approve with a valid token).
# #3207: there is no ``form-action`` here on purpose. Browsers apply it to the
# redirect after a form POST (see #2909), so adding one must allow every
# registered callback, the ``cursor://`` native callback included, or the
# approve 303 is blocked without an error the user can see.
CONSENT_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
}


def resolve_page_locale(request: Request, db_session, user_email: str | None) -> str:
    """Resolve the locale for OAuth authorize/error pages.

    Priority: ``?locale=`` query param > ``User.locale`` > ``Accept-Language``
    header > ``"en"``. ``db_session`` is the sync OAuth session and may be
    queried for the user's stored preference.

    Args:
        request: FastAPI request whose query params and headers are inspected.
        db_session: Synchronous SQLAlchemy session used for the optional
            ``User.locale`` lookup. May be ``None`` to skip the DB lookup.
        user_email: Email of the authenticated user, or ``None`` if not
            available. Used as the lookup key for ``User.locale``.

    Returns:
        Locale code such as ``"en"`` or ``"ja"``. Always returns a non-empty
        string.
    """
    locale = request.query_params.get("locale")
    if not locale and db_session is not None and user_email:
        db_user = db_session.query(User).filter_by(email=user_email).first()
        if db_user and db_user.locale:
            locale = db_user.locale
    if not locale:
        accept_lang = request.headers.get("Accept-Language", "")
        if accept_lang.startswith("ja"):
            locale = "ja"
    if not locale:
        locale = "en"
    return locale


# #3412: the page of an additional host profile for each page of the default one.
_PROFILE_TEMPLATES = {
    "oauth_authorize.html": "oauth_profile_authorize.html",
    "oauth_authorize_error.html": "oauth_profile_error.html",
    "oauth_authorize_loopback.html": "oauth_profile_loopback.html",
}


def page_and_texts(request: Request, template: str, locale: str) -> tuple[str, dict[str, Any]]:
    """The template of a page and its texts, for the host profile of the request (#3412).

    Settings only, so it may run on the event loop.

    Args:
        request: The ``/authorize`` request.
        template: The page of the default host profile.
        locale: Resolved locale code (``"en"``/``"ja"``).

    Returns:
        The template name and the context keys ``messages`` and, on an additional
        profile, ``service_name``.
    """
    service = profile_display_name(request_profile_id(request))
    if service is None:
        return template, {"messages": get_oauth_messages(locale)}
    return _PROFILE_TEMPLATES[template], {
        "messages": get_profile_oauth_messages(locale, service),
        "service_name": service,
    }


def request_limit_page(
    request: Request, refusal: RateLimitError | QuotaExceededError
) -> HTMLResponse | None:
    """The 429 of the consent page on an additional host profile (#3427).

    A person sees this answer, so it is a page there, whatever ``Accept`` says. It names
    neither the client nor the account. Settings only: no statement, no Redis command,
    so the language the account stored is not read.

    Args:
        request: The refused request.
        refusal: The limit that refused it, with the headers of the answer.

    Returns:
        The page, or None on the default profile and on every other path.
    """
    if request.scope["path"] != _CONSENT_PATH or request_profile_id(request) == DEFAULT_PROFILE_ID:
        return None
    locale = resolve_page_locale(request, None, None)
    template, texts = page_and_texts(request, "oauth_authorize_error.html", locale)
    return templates.TemplateResponse(
        request,
        template,
        {**texts, "locale": locale, "access": "busy"},
        status_code=refusal.status_code,
        headers={**CONSENT_PAGE_HEADERS, **(refusal.response_headers or {})},
    )
