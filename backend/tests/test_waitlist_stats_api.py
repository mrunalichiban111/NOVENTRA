"""Waitlist analytics endpoint: aggregate counts only, scoped per business. *_test DB only."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.api import ratelimit
from app.models import Business, WaitlistSignup
from tests.test_deploy_pipeline import pending_business


@pytest.fixture(autouse=True)
def _reset_limit() -> None:
    ratelimit.limiter.reset()


def url(bid) -> str:  # noqa: ANN001
    return f"/api/businesses/{bid}/waitlist/stats"


def add(sf, bid, email: str, age: timedelta) -> None:  # noqa: ANN001
    with sf() as s:
        s.add(WaitlistSignup(business_id=bid, email=email, created_at=datetime.now(UTC) - age))
        s.commit()


def second_business(sf) -> uuid.UUID:  # noqa: ANN001
    with sf() as s:
        b = Business(idea_text="Another idea.", status="DOMAIN_PENDING", domain="other.example.in")
        s.add(b)
        s.commit()
        return b.id


def test_empty_returns_zeros(client, session_factory) -> None:  # noqa: ANN001
    bid = pending_business(session_factory)
    r = client.get(url(bid))
    assert r.status_code == 200
    assert r.json() == {
        "business_id": str(bid),
        "total_signups": 0,
        "signups_last_7_days": 0,
        "signups_last_30_days": 0,
    }


def test_counts_and_windows(client, session_factory) -> None:  # noqa: ANN001
    bid = pending_business(session_factory)
    add(session_factory, bid, "a@example.com", timedelta(hours=1))
    add(session_factory, bid, "b@example.com", timedelta(days=7) - timedelta(minutes=1))
    add(session_factory, bid, "c@example.com", timedelta(days=7) + timedelta(minutes=1))
    add(session_factory, bid, "d@example.com", timedelta(days=30) - timedelta(minutes=1))
    add(session_factory, bid, "e@example.com", timedelta(days=30) + timedelta(minutes=1))
    j = client.get(url(bid)).json()
    assert (j["total_signups"], j["signups_last_7_days"], j["signups_last_30_days"]) == (5, 2, 4)


def test_scoped_to_business(client, session_factory) -> None:  # noqa: ANN001
    a = pending_business(session_factory)
    b = second_business(session_factory)
    add(session_factory, a, "x@example.com", timedelta(days=1))
    add(session_factory, a, "y@example.com", timedelta(days=2))
    add(session_factory, b, "x@example.com", timedelta(days=1))  # same email, other business
    assert client.get(url(a)).json()["total_signups"] == 2
    assert client.get(url(b)).json()["total_signups"] == 1


def test_unknown_business_is_404(client) -> None:  # noqa: ANN001
    r = client.get(url(uuid.uuid4()))
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"


def test_response_has_no_personal_information(client, session_factory) -> None:  # noqa: ANN001
    bid = pending_business(session_factory)
    add(session_factory, bid, "secret.person@example.com", timedelta(hours=1))
    r = client.get(url(bid))
    assert set(r.json()) == {
        "business_id",
        "total_signups",
        "signups_last_7_days",
        "signups_last_30_days",
    }
    assert "secret.person" not in r.text and "@" not in r.text


def test_rate_limited(client, session_factory, monkeypatch) -> None:  # noqa: ANN001
    bid = pending_business(session_factory)
    monkeypatch.setattr(ratelimit.limiter, "limit", 2)
    codes = [client.get(url(bid)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
