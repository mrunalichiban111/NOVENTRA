"""Public waitlist signup for generated sites (FR-SITE-7, FR-PR-6).

The site's form posts to its OWN origin (`/api/public/waitlist`); Caddy routes that exact path
to this API and keeps the Host header. The business is identified only from the validated Host
header: the form's fields (including any `site` value) are never used to pick the business.

Signups belong to the business (waitlist_signups.business_id), not to a site version, so
promote, discard and rollback never move or lose them. Only the email is stored (SRS 5).

Safety:
- Host: lowercased, port and one trailing dot removed, then strict `<label>.<BASE_DOMAIN>`.
- Origin, if the browser sent one, must be this site (sites send no Referer; browsers then send
  `Origin: null`, which is accepted because the Host header already identified the site).
- The redirect target is a constant: nothing from the request ever reaches `Location`.
- A filled honeypot and a duplicate email get the same thank-you response as a new signup, and
  the cap/limit checks run before the duplicate check, so responses never reveal whether an
  email is already registered.
- Concurrency: one advisory lock per business serialises count, duplicate check and insert
  across API processes; the unique (business_id, email) constraint is the final backstop.
- The per-IP limit is an in-process sliding window: best-effort, per process, reset on restart.
- Emails, request bodies and honeypot values are never logged.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import config
from app.api.contact import _client_ip
from app.api.ratelimit import RateLimiter
from app.database import get_session
from app.deploy.hosts import HostError, validate_host
from app.models import Business, BusinessStatus, WaitlistSignup

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["public"])
SessionDep = Annotated[Session, Depends(get_session)]

THANKS_PATH = "/api/public/waitlist/thanks"  # constant redirect target (no open redirect)
MAX_BODY_BYTES = 4096
_EMAIL = TypeAdapter(EmailStr)
_PORT = re.compile(r":\d{1,5}$")

ip_limiter = RateLimiter(config.WAITLIST_IP_PER_HOUR, window_seconds=3600.0)

# No scripts, no inline styles, no external resources. The stylesheet is served from this same
# path (`?asset=css`) because Caddy's CSP (`style-src 'self'`) blocks inline <style> and only
# routes the two waitlist paths. Its own CSP (below) is no looser than the generated sites'.
_PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; base-uri 'none'; form-action 'none'"
    ),
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def _page(title: str, message: str, status_code: int = 200) -> HTMLResponse:
    html = (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{title}</title>\n</head>\n<body>\n<main>\n<h1>{title}</h1>\n"
        f'<p>{message}</p>\n<p><a href="/">Back to the site</a></p>\n</main>\n</body>\n</html>\n'
    )
    return HTMLResponse(html, status_code=status_code, headers=_PAGE_HEADERS)


_CSS_URL = THANKS_PATH + "?asset=css"

_THANKS_CSS = """\
:root{color-scheme:light dark;--bg:#f4f6fb;--card:#fff;--ink:#14213d;--muted:#475569;
--accent:#0f766e;--accent-ink:#fff;--ring:#1d4ed8;--line:#e2e8f0}
@media (prefers-color-scheme:dark){:root{--bg:#0b1220;--card:#131c2e;--ink:#f1f5f9;
--muted:#b6c2d4;--accent:#2dd4bf;--accent-ink:#06201d;--ring:#93c5fd;--line:#24314a}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:1.5rem;background:var(--bg);
color:var(--ink);font-family:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
line-height:1.6}
main{width:100%;max-width:30rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:1.25rem;
padding:2.5rem 2rem;text-align:center;box-shadow:0 10px 30px rgba(15,23,42,.08);
animation:rise .5s ease-out both}
.check{width:4rem;height:4rem;margin:0 auto 1.25rem;border-radius:50%;background:var(--accent);
color:var(--accent-ink);display:grid;place-items:center}
.check svg{width:2rem;height:2rem}
h1{margin:0 0 .75rem;font-size:clamp(1.6rem,5vw,2rem);line-height:1.2}
p{margin:0 0 1rem;color:var(--muted)}
.next{margin:1.5rem 0;padding:1rem 1.25rem;border-radius:.75rem;border:1px solid var(--line);
text-align:left}
.next h2{margin:0 0 .35rem;font-size:1rem;color:var(--ink)}
.next p{margin:0;font-size:.95rem}
.back{display:inline-block;padding:.8rem 1.6rem;border-radius:.75rem;background:var(--accent);
color:var(--accent-ink);font-weight:600;text-decoration:none}
.back:hover{filter:brightness(1.08)}
a:focus-visible{outline:3px solid var(--ring);outline-offset:3px}
footer{margin-top:1.25rem;text-align:center;font-size:.8rem;color:var(--muted)}
@keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
@media (prefers-reduced-motion:reduce){.card{animation:none}.back{transition:none}}
@media (max-width:30rem){.card{padding:2rem 1.25rem}}
"""

_THANKS_HTML = (
    '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    "<title>You're on the list!</title>\n"
    f'<link rel="stylesheet" href="{_CSS_URL}">\n</head>\n<body>\n<main>\n'
    '<section class="card" aria-labelledby="t">\n'
    '<div class="check" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M5 12.5l4.5 4.5L19 7.5"/></svg></div>\n'
    '<h1 id="t">You\'re on the list!</h1>\n'
    "<p>Thanks for signing up. Your spot on the waitlist is confirmed.</p>\n"
    '<div class="next"><h2>What happens next</h2>'
    "<p>The team behind this site will get in touch if there is news to share.</p></div>\n"
    '<a class="back" href="/">Back to website</a>\n</section>\n'
    "<footer>Site built with NOVENTRA</footer>\n</main>\n</body>\n</html>\n"
)


def site_host(request: Request) -> str | None:
    """The validated generated-site host from the Host header, or None."""
    raw = request.headers.get("host", "").strip().lower()
    raw = _PORT.sub("", raw)
    if raw.endswith("."):
        raw = raw[:-1]
    try:
        return validate_host(raw)
    except HostError:
        return None


def _origin_ok(request: Request, host: str) -> bool:
    origin = request.headers.get("origin")
    return origin is None or origin == "null" or origin in {f"https://{host}", f"http://{host}"}


def _redirect() -> Response:
    return Response(status_code=303, headers={"Location": THANKS_PATH, "Cache-Control": "no-store"})


def _clean_email(value: str) -> str | None:
    value = value.strip()
    if not value or len(value) > 320:
        return None
    try:
        return str(_EMAIL.validate_python(value)).lower()
    except ValidationError:
        return None


@router.post("/public/waitlist")
async def join_waitlist(request: Request, session: SessionDep) -> Response:
    host = site_host(request)
    if host is None:
        return _page("Not found", "This page does not exist.", 404)
    if not _origin_ok(request, host):
        return _page("Not allowed", "This request cannot be accepted.", 403)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != (
        "application/x-www-form-urlencoded"
    ):
        return _page("Not accepted", "This request cannot be accepted.", 415)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return _page("Not accepted", "This request is too large.", 413)
    if not ip_limiter.check(_client_ip(request)):
        return _page("Too many requests", "Please try again later.", 429)

    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items() if v}
    return await run_in_threadpool(_signup, session, host, form)


def _signup(session: Session, host: str, form: dict[str, str]) -> Response:
    business_id = session.scalar(
        select(Business.id).where(Business.domain == host, Business.status == BusinessStatus.LIVE)
    )
    if business_id is None:
        session.rollback()
        return _page("Not found", "This page does not exist.", 404)
    if form.get("website"):  # honeypot: look successful, store nothing, log nothing
        session.rollback()
        return _redirect()
    email = _clean_email(form.get("email", ""))
    if email is None:
        session.rollback()
        return _page("Check your email", "Please enter a valid email address.", 400)

    since = datetime.now(UTC) - timedelta(hours=1)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"waitlist:{business_id}"}
    )
    total = session.scalar(
        select(func.count())
        .select_from(WaitlistSignup)
        .where(WaitlistSignup.business_id == business_id)
    )
    recent = session.scalar(
        select(func.count())
        .select_from(WaitlistSignup)
        .where(WaitlistSignup.business_id == business_id, WaitlistSignup.created_at >= since)
    )
    # Limits first, for everyone: a full or busy list answers the same whether or not the
    # address is already registered.
    if total >= config.WAITLIST_CAP_PER_SITE:
        session.rollback()
        return _page("List is full", "This list is not accepting more signups.", 429)
    if recent >= config.WAITLIST_SITE_PER_HOUR:
        session.rollback()
        return _page("Too many requests", "Please try again later.", 429)
    exists = session.scalar(
        select(WaitlistSignup.id).where(
            WaitlistSignup.business_id == business_id, WaitlistSignup.email == email
        )
    )
    if exists is None:
        session.execute(
            pg_insert(WaitlistSignup)
            .values(business_id=business_id, email=email)
            .on_conflict_do_nothing(constraint="uq_waitlist_business_email")
        )
    session.commit()
    return _redirect()


@router.get("/public/waitlist/thanks")
def thanks(asset: Annotated[str | None, Query(max_length=8)] = None) -> Response:
    if asset == "css":
        return Response(_THANKS_CSS, media_type="text/css", headers=_PAGE_HEADERS)
    return HTMLResponse(_THANKS_HTML, headers=_PAGE_HEADERS)
