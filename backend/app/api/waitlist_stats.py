"""Aggregate waitlist analytics for the founder workspace (FR-PR-6: counts only, no CSV; see also FR-SITE-7).

Access model: same as every other /api/businesses/{id}/... route. The unguessable business UUID
is the capability; there is no founder login, so this is NOT authenticated founder-only access.
Only counts are returned, never emails or any other personal data.

Windows are measured in UTC against waitlist_signups.created_at. The lower boundary is
INCLUSIVE: a signup created exactly 7 (or 30) days before the request time is counted. Signups
are unique per (business_id, email) in the database, so counts are of unique signups.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.ratelimit import rate_limit
from app.api.schemas import WaitlistStats
from app.database import get_session
from app.models import Business, WaitlistSignup

SessionDep = Annotated[Session, Depends(get_session)]
router = APIRouter(prefix="/api/businesses", tags=["waitlist"])


@router.get(
    "/{business_id}/waitlist/stats",
    response_model=WaitlistStats,
    dependencies=[Depends(rate_limit)],
)
def waitlist_stats(business_id: uuid.UUID, session: SessionDep) -> WaitlistStats:
    if session.get(Business, business_id) is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": f"Business {business_id} not found"},
        )
    now = datetime.now(UTC)
    since7, since30 = now - timedelta(days=7), now - timedelta(days=30)
    created = WaitlistSignup.created_at
    total, last7, last30 = session.execute(
        select(
            func.count(),
            func.count().filter(created >= since7),
            func.count().filter(created >= since30),
        ).where(WaitlistSignup.business_id == business_id)
    ).one()
    return WaitlistStats(
        business_id=business_id,
        total_signups=total,
        signups_last_7_days=last7,
        signups_last_30_days=last30,
    )
