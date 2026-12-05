"""Site-4 service-level regressions: old site-3 drafts and children stay site-3, site-4 pins
(visual direction, hero layout) are chosen once and reused by retry, resume, Arena, improvement
drafts, failed promotion, rollback and restore. Mock LLM only; no external services."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.deploy import service
from app.deploy.providers import MockDeployProvider
from app.deploy.render import render_site
from app.deploy.site_model import SiteLinks
from app.deploy.visual import classify_direction
from app.llm.schemas import WebsiteContent
from app.models import AuditLog, Business, DomainCandidate, SiteVersion
from app.pipeline import arena, improve, repository, status
from app.pipeline.handlers import pipeline_stages
from app.pipeline.runner import run_business
from app.pipeline.status import RETRYABLE_STAGES, Actor
from tests.arena.helpers import FakeArenaLLM, configure
from tests.improve import test_improve_flow as flow
from tests.m3_helpers import SpyLLM
from tests.test_deploy_pipeline import HOST, pending_business, request

ON = SiteLinks("https://noventras.biz/api/public/waitlist", "abuse@example.in")
NEW_IDEA = "An AI software platform and mobile app for analytics dashboards."


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)  # operator config differs from the pins on purpose


@pytest.fixture
def provider() -> MockDeployProvider:
    return MockDeployProvider()


def rows(sf, bid):  # noqa: ANN001, ANN201
    with sf() as s:
        return {
            v.version: v
            for v in s.scalars(select(SiteVersion).where(SiteVersion.business_id == bid))
        }


def deps(provider):  # noqa: ANN001, ANN201
    return improve.Deps(provider_factory=lambda: provider)


def drift_all(sf, bid) -> None:  # noqa: ANN001
    """Change every live input a careless re-render could read: idea, price and claimed name."""
    with sf() as s:
        b = s.get(Business, bid)
        b.idea_text, b.price_guess = NEW_IDEA, Decimal("5.00")
        cand = s.scalar(select(DomainCandidate).where(DomainCandidate.business_id == bid))
        cand.name = "Renamed Co"
        s.commit()


def evaluate(sf, bid, llm) -> None:  # noqa: ANN001
    with sf() as s:
        arena.request_panel(s, bid)
    arena.work_once(sf, flow.W, llm)
    with sf() as s:
        arena.request_evaluation(s, bid)
    arena.work_once(sf, flow.W, llm)


def run_pipeline(sf, bid, provider, llm) -> None:  # noqa: ANN001
    stages = pipeline_stages(llm, provider_factory=lambda: provider, links=ON)
    with sf() as s:
        repository.claim_next(s, "w-deploy", 60, exclude=RETRYABLE_STAGES - stages.keys())
    run_business(sf, bid, worker_id="w-deploy", stages=stages)


def generate_then_fail_publish(sf, provider, monkeypatch, *, stamp=None):  # noqa: ANN001, ANN201
    """Content is generated, publish fails: v1 stays an unbuilt draft. `stamp="site-3"` makes the
    worker behave like the pre-site-4 code (stamps and pins site-3)."""
    bid = pending_business(sf)
    request(sf, bid)
    llm = SpyLLM()
    provider.fail = {"publish"}
    with monkeypatch.context() as m:
        if stamp:
            m.setattr(service, "CURRENT_TEMPLATE_VERSION", stamp)
        run_pipeline(sf, bid, provider, llm)
    assert rows(sf, bid)[1].status == "draft"
    return bid, llm


def resume(sf, bid, provider, llm) -> None:  # noqa: ANN001
    provider.fail = set()
    with sf() as s:
        status.retry(s, bid, actor=Actor.user(), reason="test retry")
        s.commit()
    run_pipeline(sf, bid, provider, llm)


def content_pins(sf, bid):  # noqa: ANN001, ANN201
    with sf() as s:
        ev = s.scalar(select(AuditLog).where(AuditLog.action == "site.content_generated"))
        return ev.details["render_pins"]


@pytest.fixture
def live_new(session_factory, provider, monkeypatch):  # noqa: ANN001, ANN201
    """A real site-4 live release from the real pipeline."""
    bid = pending_business(session_factory)
    request(session_factory, bid)
    run_pipeline(session_factory, bid, provider, SpyLLM())
    return bid


@pytest.fixture
def live_old3(session_factory, provider, monkeypatch):  # noqa: ANN001, ANN201
    """A real site-3 live release built by 'pre-site-4' code."""
    bid = pending_business(session_factory)
    request(session_factory, bid)
    with monkeypatch.context() as m:
        m.setattr(service, "CURRENT_TEMPLATE_VERSION", "site-3")
        run_pipeline(session_factory, bid, provider, SpyLLM())
    return bid


SITE3_PINS = {
    "waitlist": True,
    "abuse_email": "abuse@example.in",
    "business_name": "Tiffo",
    "price_guess": "1299.00",
}


# --- old site-3 draft: retry and resume ------------------------------------------------------


def test_old_site3_draft_retry_and_resume_stays_site3(
    session_factory, provider, monkeypatch
) -> None:
    sf = session_factory
    bid, llm = generate_then_fail_publish(sf, provider, monkeypatch, stamp="site-3")
    assert rows(sf, bid)[1].template_version == "site-3"
    assert content_pins(sf, bid) == {"business_name": "Tiffo", "price_guess": "1299.00"}
    drift_all(sf, bid)
    resume(sf, bid, provider, llm)  # resumed by CURRENT (site-4) code
    v1 = rows(sf, bid)[1]
    assert v1.status in ("built", "deployed")
    assert v1.template_version == "site-3" and v1.manifest_json["template_version"] == "site-3"
    assert v1.manifest_json["render_config"] == SITE3_PINS
    html = provider.releases[HOST][1]["index.html"].decode()
    assert "dir-" not in html and "Renamed Co" not in html and "₹1,299" in html
    expected = render_site(
        WebsiteContent.model_validate(v1.content_json), business_name="Tiffo", host=HOST,
        price_guess=Decimal("1299"), links=ON, template_version="site-3",
        render_config=SITE3_PINS,
    )  # fmt: skip
    assert expected.artifact_hash == v1.artifact_hash
    assert len([c for c in llm.calls if c["task"] == "website_content"]) == 1


# --- site-4 draft: retry and resume keep the pinned classification ---------------------------


def test_site4_retry_and_resume_keep_direction_and_layout(
    session_factory, provider, monkeypatch
) -> None:
    sf = session_factory
    bid, llm = generate_then_fail_publish(sf, provider, monkeypatch)
    pins = content_pins(sf, bid)
    assert pins == {
        "business_name": "Tiffo", "price_guess": "1299.00",
        "visual_direction": "hospitality", "hero_layout": "editorial",
    }  # fmt: skip
    drift_all(sf, bid)
    assert classify_direction(NEW_IDEA) == "tech"  # a re-classification WOULD have changed it
    resume(sf, bid, provider, llm)
    v1 = rows(sf, bid)[1]
    assert v1.template_version == "site-4" and v1.status in ("built", "deployed")
    assert v1.manifest_json["render_config"] == SITE3_PINS | {
        "visual_direction": "hospitality", "hero_layout": "editorial",
    }  # fmt: skip
    assert content_pins(sf, bid) == pins  # never rewritten
    assert (
        'class="dir-hospitality hero-editorial"'
        in provider.releases[HOST][1]["index.html"].decode()
    )


# --- Arena and improvement drafts use the pins -----------------------------------------------


def test_arena_and_draft_rerender_use_the_pinned_site4_config(
    session_factory, live_new, provider
) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    drift_all(sf, live_new)
    with sf() as s:  # hash-verified re-render of the live release after drift
        live = rows(sf, live_new)[1]
        html = arena.release_html(s, s.get(Business, live_new), live)
    assert 'class="dir-hospitality hero-editorial"' in html and "Renamed Co" not in html
    evaluate(sf, live_new, llm)
    flow._to_draft(sf, live_new, llm, deps(provider))
    v = rows(sf, live_new)
    assert v[2].template_version == "site-4"
    assert v[2].manifest_json["render_config"] == v[1].manifest_json["render_config"]
    draft = provider.releases[HOST][2]["index.html"].decode()
    assert 'class="dir-hospitality hero-editorial"' in draft and "Renamed Co" not in draft
    assert "₹1,299" in draft and "<form" in draft
    assert provider.active_version(HOST) == 1


# --- site-3 child releases keep the parent's template and pins -------------------------------


def test_site3_child_draft_keeps_parent_template_and_pins(
    session_factory, live_old3, provider
) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    assert rows(sf, live_old3)[1].manifest_json["render_config"] == SITE3_PINS
    evaluate(sf, live_old3, llm)
    drift_all(sf, live_old3)
    flow._to_draft(sf, live_old3, llm, deps(provider))
    v = rows(sf, live_old3)
    assert v[2].template_version == "site-3" and v[2].manifest_json["template_version"] == "site-3"
    assert v[2].manifest_json["render_config"] == SITE3_PINS
    draft = provider.releases[HOST][2]["index.html"].decode()
    assert "dir-" not in draft and "Renamed Co" not in draft and "₹1,299" in draft


def test_new_version_opened_over_a_site3_parent_is_stamped_with_the_parents_template(
    session_factory, live_old3
) -> None:
    sf = session_factory
    with sf() as s:
        business = s.get(Business, live_old3)
        business.status = "DEPLOYING"  # the state the deploy worker holds while generating
        s.flush()
        claim = service.load_claim(s, business)
        _, version_id, version = service._start_generation(s, business, claim, "run-x")
        s.commit()
    row = rows(sf, live_old3)[version]
    assert version == 2 and row.parent_version == 1 and row.template_version == "site-3"


# --- failed promotion, rollback and restore --------------------------------------------------


def test_failed_promotion_preserves_the_original_site4_release(
    session_factory, live_new, provider
) -> None:
    sf = session_factory
    llm = FakeArenaLLM()  # no reward: the draft does not improve
    evaluate(sf, live_new, llm)
    before_files = dict(provider.releases[HOST][1])
    before = rows(sf, live_new)[1]
    flow._to_draft(sf, live_new, llm, deps(provider))
    with sf() as s, pytest.raises(improve.DraftNotImproved):
        improve.request_promotion(s, live_new)
    v = rows(sf, live_new)
    assert (v[1].status, v[2].status) == ("deployed", "discarded")
    assert provider.active_version(HOST) == 1 and provider.releases[HOST][1] == before_files
    assert v[1].manifest_json == before.manifest_json and v[1].artifact_hash == before.artifact_hash


@pytest.mark.parametrize("which", ["site-3", "site-4"])
def test_rollback_and_restore_keep_each_releases_template_and_pins(
    session_factory, provider, monkeypatch, which
) -> None:
    sf = session_factory
    bid = pending_business(sf)
    request(sf, bid)
    with monkeypatch.context() as m:
        if which == "site-3":
            m.setattr(service, "CURRENT_TEMPLATE_VERSION", "site-3")
        run_pipeline(sf, bid, provider, SpyLLM())
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    d = deps(provider)
    evaluate(sf, bid, llm)
    flow._to_draft(sf, bid, llm, d)
    with sf() as s:
        improve.request_promotion(s, bid)
    assert improve.work_once(sf, flow.W, d) and provider.active_version(HOST) == 2
    original = dict(provider.releases[HOST][1])
    manifest = rows(sf, bid)[1].manifest_json
    del provider.releases[HOST][1]  # the old release was lost from storage
    drift_all(sf, bid)
    with sf() as s:
        improve.request_rollback(s, bid, 1)
    assert improve.work_once(sf, flow.W, d)
    v = rows(sf, bid)
    assert provider.active_version(HOST) == 1 and provider.releases[HOST][1] == original
    assert v[1].manifest_json == manifest and v[1].manifest_json["template_version"] == which
    assert v[2].manifest_json["template_version"] == which
    assert v[2].manifest_json["render_config"] == manifest["render_config"]
    assert ("visual_direction" in manifest["render_config"]) is (which == "site-4")


# --- missing or malformed generation pins fail closed ----------------------------------------


def _set_pins(sf, pins) -> None:  # noqa: ANN001
    with sf() as s:
        ev = s.scalar(select(AuditLog).where(AuditLog.action == "site.content_generated"))
        ev.details = {**ev.details, "render_pins": pins}
        s.commit()


GOOD = {
    "business_name": "Tiffo", "price_guess": "1299.00",
    "visual_direction": "hospitality", "hero_layout": "editorial",
}  # fmt: skip


@pytest.mark.parametrize(
    "bad",
    [
        {k: v for k, v in GOOD.items() if k != "hero_layout"},
        {k: v for k, v in GOOD.items() if k != "visual_direction"},
        {"business_name": "Tiffo", "price_guess": "1299.00"},  # site-3 shape on a site-4 draft
        GOOD | {"visual_direction": "bogus"},
        GOOD | {"hero_layout": "wide"},
        GOOD | {"extra": "x"},
        GOOD | {"price_guess": "12"},
        None,
    ],
    ids=["no-layout", "no-direction", "site3-shape", "bad-direction", "bad-layout", "extra",
         "bad-price", "none"],
)  # fmt: skip
def test_site4_draft_with_missing_or_malformed_pins_fails_closed(
    session_factory, provider, monkeypatch, bad
) -> None:
    sf = session_factory
    bid, llm = generate_then_fail_publish(sf, provider, monkeypatch)
    _set_pins(sf, bad)
    drift_all(sf, bid)  # nothing may be re-derived from the live Business row
    resume(sf, bid, provider, llm)
    v1 = rows(sf, bid)[1]
    assert v1.status == "draft" and v1.artifact_hash is None and not v1.manifest_json
    assert HOST not in provider.releases or 1 not in provider.releases[HOST]
    with sf() as s:
        assert s.get(Business, bid).last_error  # visible failure, not a silent fallback
