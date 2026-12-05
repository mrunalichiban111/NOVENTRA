"""Render model for a generated site (FR-SITE-1, FR-SITE-2, FR-SITE-8, FR-PR-4). Pure functions.

Combines validated model content with facts that only Python controls: the business name and
host (from the database), the founder's price, and operator-configured links (waitlist form
target and abuse-report address). The model's `price_inr` is always ignored: the page shows the
founder's own `price_guess`, or says pricing will be shared before launch. All arithmetic and
formatting of money happens here.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from app.deploy.visual import check_direction, check_layout
from app.llm.content_rules import text_problems
from app.llm.schemas import WebsiteContent

# Template versions. `site-1` and `site-2` are FROZEN legacy versions (their assets are
# hash-guarded in render.py): render_site() defaults to `site-1` so old releases re-render
# byte-identically. `site-2` pins only the operator links. New builds use CURRENT_TEMPLATE_VERSION
# (`site-3`), which pins everything a re-render needs besides the content: the operator links, the
# business name and the price. Pins live in the manifest's `render_config`, so neither operator
# config nor the live Business row can alter an existing site-3 release.
TEMPLATE_VERSION = "site-1"
TEMPLATE_V2 = "site-2"
TEMPLATE_V3 = "site-3"
# `site-4` (visual upgrade) additionally pins the visual direction and hero layout. It is the
# template of genuinely NEW parentless builds only: a release or draft with a declared parent
# keeps that parent's template version and pins exactly.
TEMPLATE_V4 = "site-4"
CURRENT_TEMPLATE_VERSION = TEMPLATE_V4
SUPPORTED_TEMPLATES = (TEMPLATE_VERSION, TEMPLATE_V2, TEMPLATE_V3, TEMPLATE_V4)
PINNED_TEMPLATES = (TEMPLATE_V2, TEMPLATE_V3, TEMPLATE_V4)  # same-origin form + render_config
FULLY_PINNED_TEMPLATES = (TEMPLATE_V3, TEMPLATE_V4)  # also pin business_name and price_guess
WAITLIST_PATH = "/api/public/waitlist"  # same-origin form target (Caddy proxies it to the API)
NO_PRICE_NOTE = "Pricing will be shared before launch."
PRICE_NOTE = "Planned launch price, to be confirmed before launch."

# Shape only; Block 3's hosts.validate_host enforces <label>.<BASE_DOMAIN> before publishing.
_HOST = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+$")


class SiteConfigError(ValueError):
    """Operator configuration for generated sites is invalid."""


@dataclass(frozen=True)
class SiteLinks:
    """Operator-controlled link targets. None means the element is omitted."""

    waitlist_action: str | None = None
    abuse_email: str | None = None

    @property
    def form_origin(self) -> str | None:
        if not self.waitlist_action:
            return None
        parts = urlsplit(self.waitlist_action)
        return f"{parts.scheme}://{parts.netloc}"


def site_links(waitlist_post_url: str, abuse_report_email: str) -> SiteLinks:
    """Validate operator config (WAITLIST_POST_URL, ABUSE_REPORT_EMAIL). Empty = omitted."""
    action = waitlist_post_url.strip() or None
    if action is not None:
        parts = urlsplit(action)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or any(ch in action for ch in "\"'<> \\")
        ):
            raise SiteConfigError("WAITLIST_POST_URL must be a plain https URL")
    email = abuse_report_email.strip() or None
    if email is not None and not _EMAIL.fullmatch(email):
        raise SiteConfigError("ABUSE_REPORT_EMAIL is not a valid email address")
    return SiteLinks(waitlist_action=action, abuse_email=email)


def format_inr(amount: Decimal) -> str:
    """Rupees with Indian digit grouping: 125000 -> '₹1,25,000'; 99.5 -> '₹99.50'."""
    if amount < 0:
        raise ValueError("price cannot be negative")
    whole, _, paise = f"{amount.quantize(Decimal('0.01')):f}".partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join([*groups, tail])
    return f"₹{whole}" + ("" if paise == "00" else f".{paise}")


def pricing_view(content: WebsiteContent, price_guess: Decimal | None) -> dict[str, Any]:
    """Founder-only pricing (approved M4B decision). The model's price_inr is never shown."""
    if price_guess is None:
        return {"plan": None, "note": NO_PRICE_NOTE}
    plan = content.pricing[0]
    price = "Free" if price_guess == 0 else format_inr(price_guess)
    return {
        "plan": {"name": plan.name, "price": price, "bullets": list(plan.bullets)},
        "note": PRICE_NOTE,
    }


_PRICE_PIN = re.compile(r"\d{1,12}\.\d{2}")
_SITE3_KEYS = frozenset({"waitlist", "abuse_email", "business_name", "price_guess"})
_SITE4_KEYS = _SITE3_KEYS | {"visual_direction", "hero_layout"}


def canonical_price(price_guess: Decimal | None) -> str | None:
    """The pinned form of a price: two-decimal string (e.g. '149.00') or None (not stated)."""
    if price_guess is None:
        return None
    if price_guess < 0:
        raise ValueError("price cannot be negative")
    return f"{price_guess.quantize(Decimal('0.01')):f}"


def parse_pinned_price(value: Any) -> Decimal | None:
    """Strict inverse of `canonical_price`: None or an exact '<n>.<nn>' string, else an error."""
    if value is None:
        return None
    if not isinstance(value, str) or not _PRICE_PIN.fullmatch(value):
        raise SiteConfigError("a recorded price must be null or a two-decimal string")
    return Decimal(value)


def pinned_price(config: Mapping[str, Any]) -> Decimal | None:
    """The price of a fully pinned render_config (already validated by normalize)."""
    value = config["price_guess"]
    return None if value is None else Decimal(value)


def default_render_config(
    links: SiteLinks,
    version: str = TEMPLATE_V2,
    *,
    business_name: str | None = None,
    price_guess: Decimal | None = None,
    visual_direction: str | None = None,
    hero_layout: str | None = None,
) -> dict[str, Any]:
    """Settings a brand-new pinned release records: operator toggles (and, for site-3, the
    business name and price) read once, at the moment its first build creates the pins."""
    config: dict[str, Any] = {
        "waitlist": links.waitlist_action is not None,
        "abuse_email": links.abuse_email,
    }
    if version in FULLY_PINNED_TEMPLATES:
        if business_name is None:
            raise SiteConfigError("a business name is required to create site-3 pins")
        config["business_name"] = _check_name(business_name)
        config["price_guess"] = canonical_price(price_guess)
    if version == TEMPLATE_V4:  # chosen once at generation, never derived at render time
        try:
            config["visual_direction"] = check_direction(visual_direction)
            config["hero_layout"] = check_layout(hero_layout)
        except ValueError as exc:
            raise SiteConfigError(str(exc)) from None
    return config


def normalize_render_config(
    config: Mapping[str, Any], version: str = TEMPLATE_V2
) -> dict[str, Any]:
    """Validate a pinned render_config (from a manifest).

    `site-2`: waitlist/abuse_email as before (unknown keys dropped). `site-3` is strict: exactly
    {waitlist: bool, abuse_email: str|None, business_name, price_guess: '<n>.<nn>'|None}; a
    missing key, a wrong type, an invalid value or an extra key is an error. Nothing is ever
    defaulted from live data.
    """
    abuse = config.get("abuse_email")
    if abuse is not None and (not isinstance(abuse, str) or not _EMAIL.fullmatch(abuse)):
        raise SiteConfigError("pinned abuse_email is not a valid email address")
    if version not in FULLY_PINNED_TEMPLATES:
        return {"waitlist": bool(config.get("waitlist")), "abuse_email": abuse}
    keys = _SITE4_KEYS if version == TEMPLATE_V4 else _SITE3_KEYS
    if set(config) != keys:
        raise SiteConfigError(
            f"{version} render_config must have exactly " + ", ".join(sorted(keys))
        )
    if not isinstance(config["waitlist"], bool):
        raise SiteConfigError("pinned waitlist must be a boolean")
    name = config["business_name"]
    if not isinstance(name, str):
        raise SiteConfigError("pinned business_name must be a string")
    try:
        canonical = _check_name(name)
    except ValueError as exc:
        raise SiteConfigError(f"pinned business_name is invalid: {exc}") from None
    if canonical != name:
        raise SiteConfigError("pinned business_name must not have surrounding whitespace")
    price = config["price_guess"]
    if price is not None and (not isinstance(price, str) or not _PRICE_PIN.fullmatch(price)):
        raise SiteConfigError("pinned price_guess must be null or a two-decimal string")
    pinned = {
        "waitlist": config["waitlist"],
        "abuse_email": abuse,
        "business_name": name,
        "price_guess": price,
    }
    if version == TEMPLATE_V4:
        try:
            pinned["visual_direction"] = check_direction(config["visual_direction"])
            pinned["hero_layout"] = check_layout(config["hero_layout"])
        except ValueError as exc:
            raise SiteConfigError(f"pinned {exc}") from None
    return pinned


def links_from_render_config(config: Mapping[str, Any]) -> SiteLinks:
    return SiteLinks(WAITLIST_PATH if config["waitlist"] else None, config["abuse_email"])


def content_hash(content: WebsiteContent, template_version: str | None = None) -> str:
    """sha256 of canonical content JSON plus the template version (FR-SITE-3 idempotency key)."""
    version = template_version or TEMPLATE_VERSION
    canonical = json.dumps(
        content.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(f"{version}\n{canonical}".encode()).hexdigest()


def _check_name(business_name: str) -> str:
    name = business_name.strip()
    if not name or len(name) > 63:
        raise ValueError("business name must be 1-63 characters")
    if text_problems(name, proof_claims=False, counts=False):
        raise ValueError("business name must be plain text without links or markup")
    return name


def build_site_model(
    content: WebsiteContent,
    *,
    business_name: str,
    host: str,
    price_guess: Decimal | None,
    links: SiteLinks,
    template_version: str | None = None,
    visual: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Plain dict/list/str context for the sandboxed template (no objects with methods).

    For `site-2`, `links` must already be the pinned render_config links: the form posts to the
    same origin, so CSP allows form-action 'self' (and 'none' when there is no form).
    """
    version = template_version or TEMPLATE_VERSION
    data = content.model_dump(mode="json")
    data.pop("pricing")
    if not _HOST.fullmatch(host):
        raise ValueError("host must be a lowercase DNS name")
    if version in PINNED_TEMPLATES:
        form_src = "'self'" if links.waitlist_action else "'none'"
    else:
        form_src = links.form_origin or "'none'"
    csp = (
        "default-src 'none'; style-src 'self'; img-src 'self' data:; "
        f"form-action {form_src}; base-uri 'none'"
    )
    model: dict[str, Any] = {
        "business_name": _check_name(business_name),
        "host": host,
        "lang": "en",
        "csp": csp,
        "content": data,
        "pricing": pricing_view(content, price_guess),
        "waitlist_action": links.waitlist_action,
        "abuse_email": links.abuse_email,
        "collects_interest": links.waitlist_action is not None,
        "template_version": version,
    }
    if version == TEMPLATE_V4:  # pinned ids only; the template builds its body classes from them
        if visual is None:
            raise SiteConfigError("site-4 needs its pinned visual direction and hero layout")
        model["visual_direction"] = check_direction(visual.get("visual_direction"))
        model["hero_layout"] = check_layout(visual.get("hero_layout"))
    return model
