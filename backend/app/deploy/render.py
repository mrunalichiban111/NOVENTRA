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
    SUPPORTED_TEMPLATES,
    TEMPLATE_VERSION,
    SiteConfigError,
    SiteLinks,
    build_site_model,
    content_hash,
    default_render_config,
    links_from_render_config,
    normalize_render_config,
)
from app.deploy.validate import validate_artifacts
from app.llm.schemas import WebsiteContent

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
HTML_TEMPLATES = {TEMPLATE_VERSION: "site.html.j2", CURRENT_TEMPLATE_VERSION: "site-2.html.j2"}
HTML_TEMPLATE = HTML_TEMPLATES[TEMPLATE_VERSION]  # legacy name, kept for importers
CSS_FILE = "site.css"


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


def require_pinned(manifest: Any, what: str = "release") -> tuple[str, dict[str, Any] | None]:
    """Strict form of `pinned_render` for releases that MUST be well formed (a declared parent,
    or a built version). `site-1` -> (site-1, None); `site-2` needs a complete mapping
    `render_config`. Anything else raises: there is deliberately no fallback to today's settings.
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
        return CURRENT_TEMPLATE_VERSION, normalize_render_config(config)
    except SiteConfigError as exc:
        raise ReleaseConfigError(f"{what} has an invalid render_config: {exc}") from None


def inherited_render(
    parent_manifest: Mapping[str, Any] | None, links: SiteLinks, *, has_parent: bool
) -> tuple[str, dict[str, Any] | None]:
    """(template_version, render_config) for a NEW release.

    No parent (initial generation): the current template with today's operator settings.
    A declared parent: its template version and pinned settings, exactly (a `site-1` parent
    stays `site-1`; a `site-2` parent passes its own render_config). A parent whose manifest is
    missing, unreadable, unsupported or incomplete raises ReleaseConfigError: it never falls back
    to the current template or operator configuration.
    """
    if not has_parent:
        return CURRENT_TEMPLATE_VERSION, default_render_config(links)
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
    pinned: dict[str, Any] | None = None
    if version == CURRENT_TEMPLATE_VERSION:
        pinned = (
            normalize_render_config(render_config)
            if render_config is not None
            else default_render_config(links)
        )
        links = links_from_render_config(pinned)
    context = build_site_model(
        content,
        business_name=business_name,
        host=host,
        price_guess=price_guess,
        links=links,
        template_version=version,
    )
    chash = content_hash(content, version)
    files = {
        "index.html": render_html(context, version).encode("utf-8"),
        "styles.css": (TEMPLATES_DIR / CSS_FILE).read_bytes(),
    }
    manifest = build_manifest(files, chash, version, pinned)
    manifest_bytes = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode("utf-8")
    files["manifest.json"] = manifest_bytes
    validate_artifacts(files, links)
    return RenderedSite(
        files=files, manifest=manifest, content_hash=chash, artifact_hash=_sha(manifest_bytes)
    )
