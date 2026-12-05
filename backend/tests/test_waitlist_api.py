"""Public waitlist (FR-SITE-7): Host-based site identification, limits, dedupe, concurrency, and
signups surviving promote / rollback. *_test database only; mock LLM; no network."""

import logging
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import config
from app.api import waitlist
from app.models import Business, SiteVersion, WaitlistSignup
from tests.arena.helpers import FakeArenaLLM, configure, live_business
from tests.improve import test_improve_flow as flow
from tests.test_deploy_pipeline import HOST

URL = "/api/public/waitlist"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    waitlist.ip_limiter.reset()
    monkeypatch.setattr(waitlist.ip_limiter, "limit", 1000)


@pytest.fixture
def live(session_factory):  # noqa: ANN001, ANN201
    return live_business(session_factory)


def post(client, data: dict, host: str = HOST, **headers):  # noqa: ANN001, ANN003, ANN201
    return client.post(URL, data=data, headers={"Host": host, **headers}, follow_redirects=False)


def emails(session: Session) -> list[str]:
    return sorted(session.scalars(select(WaitlistSignup.email)))


def test_valid_signup_redirects_to_constant_thanks_and_stores_lowercase_email(
    client, session, live
) -> None:
    r = post(client, {"email": "  Ada@Example.COM "})
    assert r.status_code == 303 and r.headers["location"] == waitlist.THANKS_PATH
    assert emails(session) == ["ada@example.com"]
    row = session.scalar(select(WaitlistSignup))
    assert row.business_id == live


def test_thanks_page_is_styled_self_contained_and_safe(client) -> None:
    r = client.get(waitlist.THANKS_PATH)
    assert r.status_code == 200 and "You&#x27;re on the list!" not in r.text
    assert "You're on the list!" in r.text
    assert "Back to website" in r.text and 'href="/"' in r.text
    assert "NOVENTRA" in r.text and "BetaBazaar" not in r.text
    assert "<script" not in r.text and "style=" not in r.text and "<style" not in r.text
    assert "http://" not in r.text and "https://" not in r.text and "@" not in r.text
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "style-src 'self'" in csp
    assert "unsafe-inline" not in csp and "script-src" not in csp
    css = client.get(waitlist.THANKS_PATH, params={"asset": "css"})
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    assert "prefers-reduced-motion" in css.text and ":focus-visible" in css.text
    assert "url(" not in css.text and "@import" not in css.text and "http" not in css.text


def test_thanks_ignores_query_and_never_echoes_input(client) -> None:
    r = client.get(waitlist.THANKS_PATH, params={"next": "https://evil.example", "email": "a@b.co"})
    assert "evil.example" not in r.text and "a@b.co" not in r.text and 'href="/"' in r.text


@pytest.mark.parametrize("bad", ["", "nope", "a@b", "a b@example.com", "x" * 330 + "@example.com"])
def test_bad_email_is_rejected_and_not_stored(client, session, live, bad) -> None:
    r = post(client, {"email": bad})
    assert r.status_code == 400 and emails(session) == []


def test_honeypot_looks_successful_but_stores_nothing(client, session, live, caplog) -> None:
    with caplog.at_level(logging.DEBUG):
        r = post(client, {"email": "bot@example.com", "website": "http://spam.example"})
    assert r.status_code == 303 and r.headers["location"] == waitlist.THANKS_PATH
    assert emails(session) == []
    assert "bot@example.com" not in caplog.text and "spam.example" not in caplog.text


def test_duplicate_gets_identical_response_and_one_row(client, session, live) -> None:
    first = post(client, {"email": "dup@example.com"})
    again = post(client, {"email": "DUP@example.com"})
    assert (first.status_code, first.headers["location"]) == (
        again.status_code,
        again.headers["location"],
    )
    assert first.content == again.content
    assert emails(session) == ["dup@example.com"]


@pytest.mark.parametrize(
    "host",
    [
        "unknown.example.in",
        "example.in",
        "evil.com",
        "tiffo.example.in.evil.com",
        "",
        "a.b.example.in",
    ],
)
def test_unknown_or_invalid_host_is_404(client, session, live, host) -> None:
    assert post(client, {"email": "x@example.com"}, host=host).status_code == 404
    assert emails(session) == []


@pytest.mark.parametrize("host", ["TIFFO.EXAMPLE.IN", "tiffo.example.in:443", "tiffo.example.in."])
def test_host_is_parsed_safely(client, session, live, host) -> None:
    assert post(client, {"email": "h@example.com"}, host=host).status_code == 303
    assert emails(session) == ["h@example.com"]


def test_hidden_site_field_is_never_trusted(client, session, live) -> None:
    r = post(client, {"email": "a@example.com", "site": HOST}, host="unknown.example.in")
    assert r.status_code == 404 and emails(session) == []
    r = post(client, {"email": "b@example.com", "site": "other.example.in"})
    assert r.status_code == 303 and emails(session) == ["b@example.com"]


def test_site_must_be_live(client, session, session_factory, live) -> None:
    with session_factory() as s:
        s.get(Business, live).status = "FAILED"  # any non-LIVE status
        s.commit()
    assert post(client, {"email": "x@example.com"}).status_code == 404


def test_origin_must_match_the_site_when_present(client, session, live) -> None:
    assert post(client, {"email": "a@example.com"}, Origin="https://evil.com").status_code == 403
    assert post(client, {"email": "b@example.com"}, Origin="null").status_code == 303  # no-referrer
    assert post(client, {"email": "c@example.com"}, Origin=f"https://{HOST}").status_code == 303
    assert emails(session) == ["b@example.com", "c@example.com"]


def test_content_type_and_body_size_are_enforced(client, session, live) -> None:
    r = client.post(URL, json={"email": "a@example.com"}, headers={"Host": HOST})
    assert r.status_code == 415
    r = client.post(
        URL, content=b"email=a%40example.com&x=" + b"y" * 5000, headers={"Host": HOST, **FORM}
    )
    assert r.status_code == 413 and emails(session) == []


def test_per_ip_rate_limit(client, session, live, monkeypatch) -> None:
    monkeypatch.setattr(waitlist.ip_limiter, "limit", 2)
    codes = [post(client, {"email": f"u{i}@example.com"}).status_code for i in range(4)]
    assert codes == [303, 303, 429, 429]
    assert len(emails(session)) == 2


def test_per_site_hourly_limit(client, session, live, monkeypatch) -> None:
    monkeypatch.setattr(config, "WAITLIST_SITE_PER_HOUR", 3)
    codes = [post(client, {"email": f"u{i}@example.com"}).status_code for i in range(5)]
    assert codes == [303, 303, 303, 429, 429] and len(emails(session)) == 3


def test_cap_per_site_and_full_list_does_not_reveal_registered_emails(
    client, session, live, monkeypatch
) -> None:
    monkeypatch.setattr(config, "WAITLIST_CAP_PER_SITE", 2)
    assert post(client, {"email": "a@example.com"}).status_code == 303
    assert post(client, {"email": "b@example.com"}).status_code == 303
    new = post(client, {"email": "c@example.com"})
    known = post(client, {"email": "a@example.com"})
    assert new.status_code == known.status_code == 429 and new.content == known.content
    assert emails(session) == ["a@example.com", "b@example.com"]


def test_concurrent_duplicates_store_one_row(client, session, live) -> None:
    with ThreadPoolExecutor(12) as pool:
        codes = list(
            pool.map(lambda _: post(client, {"email": "same@example.com"}).status_code, range(24))
        )
    assert set(codes) == {303} and emails(session) == ["same@example.com"]


def test_concurrent_signups_never_exceed_the_cap(client, session, live, monkeypatch) -> None:
    monkeypatch.setattr(config, "WAITLIST_CAP_PER_SITE", 5)
    with ThreadPoolExecutor(16) as pool:
        codes = list(
            pool.map(lambda i: post(client, {"email": f"c{i}@example.com"}).status_code, range(30))
        )
    assert codes.count(303) == 5 and codes.count(429) == 25
    assert session.scalar(select(func.count()).select_from(WaitlistSignup)) == 5


def test_concurrent_hourly_limit_is_exact(client, session, live, monkeypatch) -> None:
    monkeypatch.setattr(config, "WAITLIST_SITE_PER_HOUR", 4)
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda i: post(client, {"email": f"h{i}@example.com"}), range(20)))
    assert session.scalar(select(func.count()).select_from(WaitlistSignup)) == 4


def test_signups_survive_promote_and_rollback(client, session_factory) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    deps = flow._deps()
    bid = flow._evaluated_live(sf, llm)  # LIVE business with an evaluated v1
    assert post(client, {"email": "before@example.com"}).status_code == 303
    flow._to_draft(sf, bid, llm, deps)  # v2 built, not activated
    assert post(client, {"email": "during-draft@example.com"}).status_code == 303
    with sf() as s:
        flow.improve.request_promotion(s, bid)
    assert flow.improve.work_once(sf, flow.W, deps)
    assert post(client, {"email": "after-promote@example.com"}).status_code == 303
    with sf() as s:
        flow.improve.request_rollback(s, bid, 1)
    assert flow.improve.work_once(sf, flow.W, deps)
    with sf() as s:
        status = {
            v.version: v.status
            for v in s.scalars(select(SiteVersion).where(SiteVersion.business_id == bid))
        }
        assert status == {1: "deployed", 2: "rolled_back"}
        assert emails(s) == [
            "after-promote@example.com",
            "before@example.com",
            "during-draft@example.com",
        ]
        assert {r.business_id for r in s.scalars(select(WaitlistSignup))} == {bid}
