"""Static site renderer (FR-SITE-2, FR-SITE-3, FR-SITE-6). Pure: returns bytes, writes nothing.

The template and stylesheet are repository files. Jinja runs sandboxed with autoescaping and
StrictUndefined, and the context is plain JSON-like data (see site_model.build_site_model), so
model text can only ever appear as escaped text. Output is deterministic: the same content,
facts and template version always produce byte-identical files, which keeps deploys idempotent.
Every rendered set passes validate.validate_artifacts before it is returned.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import FileSystemLoader, StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from app.deploy.site_model import (
    CURRENT_TEMPLATE_VERSION,
    FULLY_PINNED_TEMPLATES,
    PINNED_TEMPLATES,
    SUPPORTED_TEMPLATES,
    TEMPLATE_V2,
    TEMPLATE_V3,
    TEMPLATE_V4,
    TEMPLATE_VERSION,
    SiteConfigError,
    SiteLinks,
    build_site_model,
    content_hash,
    default_render_config,
    links_from_render_config,
    normalize_render_config,
    pinned_price,
)
from app.deploy.validate import validate_artifacts
from app.llm.schemas import WebsiteContent

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
# Each template version names its OWN html template and stylesheet; nothing is shared implicitly,
# so a new version can change either without touching any older release's bytes.
TEMPLATE_ASSETS: dict[str, tuple[str, str]] = {
    TEMPLATE_VERSION: ("site.html.j2", "site.css"),
    TEMPLATE_V2: ("site-2.html.j2", "site.css"),
    TEMPLATE_V3: ("site-3.html.j2", "site-3.css"),
    TEMPLATE_V4: ("site-4.html.j2", "site-4.css"),
}
HTML_TEMPLATES = {version: assets[0] for version, assets in TEMPLATE_ASSETS.items()}
HTML_TEMPLATE = HTML_TEMPLATES[TEMPLATE_VERSION]  # legacy name, kept for importers
CSS_FILE = "site.css"  # legacy name (site-1 / site-2 stylesheet)

# sha256 of the assets of the FROZEN versions (site-1, site-2), taken from the committed files.
# A release's bytes depend on these files, so they must never change: render_site() verifies them
# before rendering (and so before any build, restore or Arena re-render of a frozen version).
# To change how sites look, add a NEW template version with its own assets and leave these alone.
FROZEN_SHA256: dict[str, str] = {
    "site.html.j2": "cd2d6008dd081321bf27acb8379196c8f035aaa5a347cb12545adff1fb747d8f",
    "site-2.html.j2": "5fe2cd46dde6d5bf3f66102ffd0adae807088012128662c60a363ffd983d45f4",
    "site.css": "7401d7c1fd8d0be591442525f666099098f2a00be2209445f6ce24f1c822a598",
    "site-3.html.j2": "5fe2cd46dde6d5bf3f66102ffd0adae807088012128662c60a363ffd983d45f4",
    "site-3.css": "7401d7c1fd8d0be591442525f666099098f2a00be2209445f6ce24f1c822a598",
    "site-4.html.j2": "24caa013c007caa0f9259afb4aed3ce408b8a188b178d39a97002d047f97fa93",
    "site-4.css": "51e817ff2bdf5d7e444e3e125778d1a6cfaa8d3b83b7580cb3913b46a275bda3",
}


@dataclass(frozen=True)
class RenderedSite:
    files: dict[str, bytes]  # name -> bytes, including manifest.json
    manifest: dict[str, Any]
    content_hash: str
    artifact_hash: str  # sha256 of manifest.json bytes


@lru_cache(maxsize=1)
def _env() -> SandboxedEnvironment:
    return SandboxedEnvironment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        auto_reload=False,
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def render_html(context: dict[str, Any], template_version: str | None = None) -> str:
    return (
        _env().get_template(HTML_TEMPLATES[template_version or TEMPLATE_VERSION]).render(**context)
    )


def build_manifest(
    files: dict[str, bytes],
    chash: str,
    template_version: str | None = None,
    render_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "template_version": template_version or TEMPLATE_VERSION,
        "content_hash": chash,
        "files": {
            name: {"sha256": _sha(data), "bytes": len(data)} for name, data in sorted(files.items())
        },
    }
    if render_config is not None:  # site-2+: the settings this release was rendered with
        manifest["render_config"] = render_config
    return manifest


def pinned_render(manifest: Mapping[str, Any] | None) -> tuple[str | None, dict[str, Any] | None]:
    """(template_version, render_config) a built release recorded; (None, None) if unbuilt."""
    if not manifest or manifest.get("template_version") not in SUPPORTED_TEMPLATES:
        return None, None
    config = manifest.get("render_config")
    return manifest["template_version"], dict(config) if isinstance(config, Mapping) else None


class ReleaseConfigError(SiteConfigError):
    """A release's recorded template/render settings are missing, damaged or unsupported."""


def load_assets(version: str) -> tuple[str, bytes]:
    """(html template name, stylesheet bytes) of a template version, hash-verified if frozen.

    Raises ReleaseConfigError if a frozen asset was modified: rendering would silently produce
    different bytes for every existing release of that version.
    """
    html_name, css_name = TEMPLATE_ASSETS[version]
    css = (TEMPLATES_DIR / css_name).read_bytes()
    for name, data in ((html_name, (TEMPLATES_DIR / html_name).read_bytes()), (css_name, css)):
        expected = FROZEN_SHA256.get(name)
        if expected is not None and _sha(data) != expected:
            raise ReleaseConfigError(
                f"frozen template asset {name!r} was modified (template {version}); frozen "
                "assets must never change: add a new template version instead"
            )
    return html_name, css


def require_pinned(manifest: Any, what: str = "release") -> tuple[str, dict[str, Any] | None]:
    """Strict form of `pinned_render` for releases that MUST be well formed (a declared parent,
    or a built version). `site-1` -> (site-1, None); `site-2` needs the operator-link pins and
    `site-3` the full set (links, business_name, price_guess, nothing else). Anything else
    raises: there is deliberately no fallback to today's settings or to live Business data.
    """
    if not isinstance(manifest, Mapping):
        raise ReleaseConfigError(f"{what} has no readable manifest")
    version = manifest.get("template_version")
    if version not in SUPPORTED_TEMPLATES:
        raise ReleaseConfigError(f"{what} has an unsupported template version")
    if version == TEMPLATE_VERSION:
        return TEMPLATE_VERSION, None
    config = manifest.get("render_config")
    if (
        not isinstance(config, Mapping)
        or not isinstance(config.get("waitlist"), bool)
        or "abuse_email" not in config
    ):
        raise ReleaseConfigError(f"{what} has a missing or incomplete render_config")
    try:
        return version, normalize_render_config(config, version)
    except SiteConfigError as exc:
        raise ReleaseConfigError(f"{what} has an invalid render_config: {exc}") from None


def release_price(manifest: Any, fallback: Decimal | None) -> Decimal | None:
    """The price a release shows, for prompts that describe the page being evaluated or edited.

    A site-3 release shows its PINNED price (an invalid pin raises ReleaseConfigError); older
    releases keep their existing behaviour and use `fallback` (the live Business price)."""
    if isinstance(manifest, Mapping) and manifest.get("template_version") in FULLY_PINNED_TEMPLATES:
        _, config = require_pinned(manifest, "release")
        assert config is not None
        return pinned_price(config)
    return fallback


def price_source(manifest: Any) -> str:
    """'pinned' if the release shows a pinned price (site-3), else 'business' (legacy releases
    show the live Business price). Same rule as `release_price`."""
    if isinstance(manifest, Mapping) and manifest.get("template_version") in FULLY_PINNED_TEMPLATES:
        return "pinned"
    return "business"


def inherited_render(
    parent_manifest: Mapping[str, Any] | None,
    links: SiteLinks,
    *,
    has_parent: bool,
    business_name: str | None = None,
    price_guess: Decimal | None = None,
    template_version: str = CURRENT_TEMPLATE_VERSION,
    visual_direction: str | None = None,
    hero_layout: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """(template_version, render_config) for a NEW release.

    No parent (initial generation): `template_version` (default: the current template); its pins
    are created now from today's operator settings, the given business name and price and, for
    site-4, the visual direction and hero layout recorded at generation. A declared parent: its template
    version and pins, exactly (`site-1` stays `site-1`, `site-2` and `site-3` pass their own
    render_config; a site-3 child never reads the Business row). A parent whose manifest is
    missing, unreadable, unsupported or incomplete raises ReleaseConfigError.
    """
    if not has_parent:
        return template_version, default_render_config(
            links,
            template_version,
            business_name=business_name,
            price_guess=price_guess,
            visual_direction=visual_direction,
            hero_layout=hero_layout,
        )
    return require_pinned(parent_manifest, "parent release")


def render_site(
    content: WebsiteContent,
    *,
    business_name: str,
    host: str,
    price_guess: Decimal | None,
    links: SiteLinks,
    template_version: str | None = None,
    render_config: Mapping[str, Any] | None = None,
) -> RenderedSite:
    """Render, hash and validate a site. Raises ArtifactError if the output is unsafe.

    Without `template_version` this renders the frozen legacy `site-1` exactly as before. For
    `site-2`, `render_config` (default: today's operator settings) fully determines the output
    besides content, and is written into the manifest so the release can be re-rendered exactly.
    """
    version = template_version or TEMPLATE_VERSION
    if version not in SUPPORTED_TEMPLATES:
        raise ValueError(f"unknown template version {version!r}")
    html_name, css_bytes = load_assets(version)
    pinned: dict[str, Any] | None = None
    if version in FULLY_PINNED_TEMPLATES and render_config is None:
        # Pins are created explicitly (inherited_render) and never defaulted from live data here.
        raise ReleaseConfigError(f"template {version} requires an explicit render_config")
    if version in PINNED_TEMPLATES:
        pinned = (
            normalize_render_config(render_config, version)
            if render_config is not None
            else default_render_config(
                links, version, business_name=business_name, price_guess=price_guess
            )
        )
        links = links_from_render_config(pinned)
        if version in FULLY_PINNED_TEMPLATES:  # the pins win; live values are never used
            business_name, price_guess = pinned["business_name"], pinned_price(pinned)
    context = build_site_model(
        content,
        business_name=business_name,
        host=host,
        price_guess=price_guess,
        links=links,
        template_version=version,
        visual=pinned if version == TEMPLATE_V4 else None,
    )
    chash = content_hash(content, version)
    files = {
        "index.html": render_html(context, version).encode("utf-8"),
        "styles.css": css_bytes,
    }
    manifest = build_manifest(files, chash, version, pinned)
    manifest_bytes = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode("utf-8")
    files["manifest.json"] = manifest_bytes
    validate_artifacts(files, links)
    return RenderedSite(
        files=files, manifest=manifest, content_hash=chash, artifact_hash=_sha(manifest_bytes)
    )
