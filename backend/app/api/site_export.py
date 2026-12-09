"""Download the live website release as a ZIP (FR-PR-12, founder workspace).

Access model: same as every other /api/businesses/{id}/... route. The unguessable business UUID
is the only capability; there is no founder login, so this is NOT authenticated founder-only
access. The files are the same ones the public site already serves.

The live release is resolved exactly like GET /site (the DEPLOYED site_version row) and
cross-checked against ReleaseStore.active_version(host); any disagreement is a 409. Nothing here
changes release resolution, activation, the current pointer or rollback.
Errors use detail={"code", "message"}.
"""

import hashlib
import re
import uuid
from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.ratelimit import RateLimiter, rate_limit
from app.database import get_session
from app.deploy import export
from app.deploy.hosts import HostError, validate_host
from app.deploy.providers import DeploySettings
from app.deploy.storage import (
    MANIFEST,
    ReleaseNotFound,
    ReleaseStore,
    StorageError,
    UnsafePath,
    integrity_problems,
)
from app.models import Business, DomainCandidate, SiteVersion, SiteVersionStatus

SessionDep = Annotated[Session, Depends(get_session)]
router = APIRouter(prefix="/api/businesses", tags=["sites"])

# Per business, in process (like the other limiters): at most 5 exports per hour.
export_limiter = RateLimiter(5, window_seconds=3600.0)


def _err(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _store() -> ReleaseStore:
    s = DeploySettings.from_config()
    if s.provider != "local" or not s.base_domain or not s.sites_root:
        raise _err(
            503,
            "export_unavailable",
            "No on-disk release store is available in this environment, so nothing can be exported.",
        )
    return ReleaseStore(s.sites_root, s.base_domain)


def _name(session: Session, business: Business, host: str) -> str:
    name = session.scalar(
        select(DomainCandidate.name).where(
            DomainCandidate.business_id == business.id, DomainCandidate.selected.is_(True)
        )
    )
    return " ".join((name or host).split())[:120] or host


def _filename(host: str, version: int) -> str:
    label = re.sub(r"[^a-z0-9-]+", "-", host.split(".", 1)[0].lower()).strip("-") or "website"
    return f"{label}-v{version}.zip"


def _chunks(archive: export.ExportArchive) -> Iterator[bytes]:
    try:
        while chunk := archive.file.read(64 * 1024):
            yield chunk
    finally:
        archive.file.close()


@router.get(
    "/{business_id}/site/export.zip",
    dependencies=[Depends(rate_limit)],
    response_class=StreamingResponse,
)
def export_site(
    business_id: uuid.UUID,
    session: SessionDep,
    version: Annotated[int | None, Query(ge=1)] = None,
) -> StreamingResponse:
    business = session.get(Business, business_id)
    if business is None:
        raise _err(404, "not_found", f"Business {business_id} not found")
    if not export_limiter.check(str(business_id)):
        raise _err(429, "export_rate_limited", "At most 5 exports per hour. Try again later.")

    live = session.scalar(  # same rule as GET /site: the deployed version
        select(SiteVersion)
        .where(
            SiteVersion.business_id == business_id,
            SiteVersion.status == SiteVersionStatus.DEPLOYED,
        )
        .order_by(SiteVersion.version.desc())
        .limit(1)
    )
    if live is None:
        raise _err(
            409, "no_release", "No website release is live yet, so there is nothing to export."
        )
    if version is not None and version != live.version:
        raise _err(
            409,
            "release_mismatch",
            f"Version {version} is not the live release (live is version {live.version}).",
        )
    try:
        host = validate_host(live.host or business.domain)
    except HostError:
        raise _err(409, "release_mismatch", "The release host is not valid.") from None

    store = _store()
    try:
        active = store.active_version(host)
        if active != live.version:
            raise _err(
                409,
                "release_mismatch",
                "The live release recorded for this site does not match the release on disk. "
                "Nothing was exported.",
            )
        files = store.read_release(host, live.version)
    except (ReleaseNotFound, UnsafePath):
        raise _err(
            409, "release_unavailable", "The live release files could not be read safely."
        ) from None
    except StorageError:
        raise _err(503, "export_unavailable", "The release store is not available.") from None

    manifest = files.get(MANIFEST, b"")
    if (
        integrity_problems(files)
        or not live.artifact_hash
        or hashlib.sha256(manifest).hexdigest() != live.artifact_hash
        or "index.html" not in files
    ):
        raise _err(
            409,
            "release_mismatch",
            "The release on disk failed its integrity check. Nothing was exported.",
        )

    try:
        archive = export.build_zip(
            files,
            business_name=_name(session, business, host),
            host=host,
            version=live.version,
            max_bytes=export.MAX_ZIP_BYTES,
        )
    except export.ExportTooLarge:
        raise _err(
            413, "export_too_large", "The website is too large to export (limit 5 MB)."
        ) from None
    return StreamingResponse(
        _chunks(archive),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{_filename(host, live.version)}"',
            "Content-Length": str(archive.size),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
