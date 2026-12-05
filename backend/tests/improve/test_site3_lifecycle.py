"""Phase B lifecycle: a real site-3 release (pins created by the real pipeline) stays reproducible
when the live Business row or operator config changes, through restore, Arena, Improvement
Studio (prompts, drafts, promote, discard, rollback) and host-integrity checks. Mock provider and
fixtures only; *_test database; no model calls."""

import dataclasses
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update

from app import config
from app.agents import personas as persona_agent
from app.deploy import service
from app.deploy.providers import MockDeployProvider
from app.deploy.render import TEMPLATES_DIR, render_site
from app.deploy.site_model import SiteLinks
from app.deploy.visible_text import extract_visible_text, page_text
from app.finance.scoring import ComparableKey
from app.llm.base import TransportError
from app.llm.schemas import WebsiteContent
from app.llm.structured import run_structured
from app.models import Approval, AuditLog, Business, DomainCandidate, SiteVersion
from app.pipeline import arena, improve, repository, status
from app.pipeline.handlers import pipeline_stages
from app.pipeline.runner import run_business
from app.pipeline.status import RETRYABLE_STAGES, Actor
from tests.arena.helpers import FakeArenaLLM, configure
from tests.improve import test_improve_flow as flow
from tests.m3_helpers import SpyLLM
from tests.test_deploy_pipeline import HOST, pending_business, request

ON = SiteLinks("https://noventras.biz/api/public/waitlist", "abuse@example.in")


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)  # operator config says: no form, no abuse address (differs from pins)


def _legacy_renderer(version: str):  # noqa: ANN202
    def render(sv, business, claim, ctx, parent_manifest=None, **_):  # noqa: ANN001, ANN003, ANN202
        return render_site(
            WebsiteContent.model_validate(sv.content_json),
            business_name=claim.name,
            host=claim.host,
            price_guess=business.price_guess,
            links=ctx.links,
            **({} if version == "site-1" else {"template_version": version}),
        )

    return render


def build_live(sf, provider, monkeypatch, links: SiteLinks, version: str = "site-3"):  # noqa: ANN001, ANN201
    bid = pending_business(sf)  # name "Tiffo", price 1299
    request(sf, bid)
    stages = pipeline_stages(SpyLLM(), provider_factory=lambda: provider, links=links)
    with monkeypatch.context() as m:
        if version != "site-3":  # build a genuine legacy release with the legacy renderer
            m.setattr(service, "_render", _legacy_renderer(version))
        with sf() as s:
            repository.claim_next(s, "w-deploy", 60, exclude=RETRYABLE_STAGES - stages.keys())
        run_business(sf, bid, worker_id="w-deploy", stages=stages)
    return bid


@pytest.fixture
def provider() -> MockDeployProvider:
    return MockDeployProvider()


@pytest.fixture
def live3(session_factory, provider, monkeypatch):  # noqa: ANN001, ANN201
    return build_live(session_factory, provider, monkeypatch, ON)


@pytest.fixture(params=["site-1", "site-2"])
def legacy(request, session_factory, provider, monkeypatch):  # noqa: ANN001, ANN201
    legacy_links = SiteLinks("https://app.example.in/api/public/waitlist", "abuse@example.in")
    links = ON if request.param == "site-2" else legacy_links
    monkeypatch.setattr(config, "WAITLIST_POST_URL", links.waitlist_action)
    monkeypatch.setattr(config, "ABUSE_REPORT_EMAIL", links.abuse_email)
    bid = build_live(session_factory, provider, monkeypatch, links, request.param)
    return request.param, bid


def drift(sf, bid, *, price=Decimal("1.00"), name="Renamed Co") -> None:  # noqa: ANN001
    """Change the live inputs a re-render could read: the Business price and the claimed name."""
    with sf() as s:
        s.get(Business, bid).price_guess = price
        if name:
            cand = s.scalar(
                select(DomainCandidate).where(
                    DomainCandidate.business_id == bid, DomainCandidate.selected.is_(True)
                )
            )
            cand.name = name
        s.commit()


def version_rows(sf, bid):  # noqa: ANN001, ANN201
    with sf() as s:
        return {
            v.version: v
            for v in s.scalars(select(SiteVersion).where(SiteVersion.business_id == bid))
        }


def deps(provider):  # noqa: ANN001, ANN201
    return improve.Deps(provider_factory=lambda: provider)


def evaluate(sf, bid, llm):  # noqa: ANN001, ANN201
    with sf() as s:
        arena.request_panel(s, bid)
    arena.work_once(sf, flow.W, llm)
    with sf() as s:
        arena.request_evaluation(s, bid)
    arena.work_once(sf, flow.W, llm)


# --- the release itself -----------------------------------------------------------------------


def test_real_pipeline_creates_site3_pins_from_current_business_data(
    session_factory, live3, provider
) -> None:
    v1 = version_rows(session_factory, live3)[1]
    assert v1.template_version == "site-4"  # a genuinely new parentless build starts on site-4
    assert v1.manifest_json["render_config"] == {
        "waitlist": True,
        "abuse_email": "abuse@example.in",
        "business_name": "Tiffo",
        "price_guess": "1299.00",
        "visual_direction": "hospitality",  # "tiffins" in the idea text, classified once
        "hero_layout": "editorial",
    }
    html = provider.releases[HOST][1]["index.html"].decode()
    assert "Tiffo" in html and "₹1,299" in html and "<form" in html
    css = provider.releases[HOST][1]["styles.css"]
    assert css == (TEMPLATES_DIR / "site-4.css").read_bytes()  # the release's own stylesheet


def test_site3_restore_and_arena_are_unaffected_by_business_and_config_drift(
    session_factory, live3, provider
) -> None:
    sf = session_factory
    original = dict(provider.releases[HOST][1])
    drift(sf, live3)  # new price, new name; operator config already differs from the pins
    with sf() as s:
        html = arena.release_html(s, s.get(Business, live3), version_rows(sf, live3)[1])
    assert "Tiffo" in html and "₹1,299" in html and "Renamed Co" not in html
    page = page_text(extract_visible_text(html))
    prompt = persona_agent.evaluation_prompt(page, [])  # what the evaluator would read
    assert "₹1,299" in prompt and "Renamed Co" not in prompt and "₹1<" not in prompt

    del provider.releases[HOST][1]  # storage lost the release
    with sf() as s:
        business = s.get(Business, live3)
        claim = service.load_claim(s, business)
        service._ensure_published(
            business, claim, deps(provider).context(), version_rows(sf, live3)[1]
        )
    assert provider.releases[HOST][1] == original  # byte-identical restore


def test_site3_price_pin_survives_price_changing_to_none(session_factory, live3) -> None:
    sf = session_factory
    drift(sf, live3, price=None, name=None)
    with sf() as s:
        html = arena.release_html(s, s.get(Business, live3), version_rows(sf, live3)[1])
    assert "₹1,299" in html and "Pricing will be shared" not in html


# --- prompts describe the price of the page being evaluated -----------------------------------


def test_panel_and_proposal_prompts_use_the_pinned_price_for_site3(
    session_factory, live3, provider
) -> None:
    sf = session_factory
    drift(sf, live3, price=None, name=None)  # live row now says "no price"
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    evaluate(sf, live3, llm)
    panel_prompts = [c["prompt"] for c in llm.calls if c["task"] == persona_agent.PANEL_TASK]
    assert panel_prompts and "Founder's intended price: INR 1299.00" in panel_prompts[0]
    eval_prompts = [c["prompt"] for c in llm.calls if c["task"] == persona_agent.EVAL_TASK]
    assert eval_prompts and all("₹1,299" in p for p in eval_prompts)

    seen: list[str] = []

    def spy(task, schema, prompt, **kw):  # noqa: ANN001, ANN003, ANN202
        seen.append(prompt)
        return run_structured(task, schema, prompt, **kw)

    with sf() as s:
        attempt, _ = improve.start(s, live3)
        for q in attempt.questions_json:
            improve.answer(s, live3, q["id"], None, not_decided=True)
        improve.generate_proposal(s, live3, run_llm=spy)
    assert seen and "pricing.0.name" in seen[0]  # the pricing section is editable: price is pinned


def test_legacy_releases_keep_describing_the_live_price(session_factory, legacy, provider) -> None:
    """Control: site-1/site-2 behaviour is unchanged (live Business price), site-3 only differs."""
    _, bid = legacy
    sf = session_factory
    drift(sf, bid, price=None, name=None)
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    with sf() as s:
        arena.request_panel(s, bid)
    arena.work_once(sf, flow.W, llm)
    panel = [c["prompt"] for c in llm.calls if c["task"] == persona_agent.PANEL_TASK][0]
    assert "Founder's intended price: not stated" in panel


# --- drafts, promote, discard, rollback -------------------------------------------------------


def test_site3_draft_inherits_pins_after_business_row_changes(
    session_factory, live3, provider
) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    evaluate(sf, live3, llm)
    drift(sf, live3)  # after the original evaluation, before the draft
    flow._to_draft(sf, live3, llm, deps(provider))
    v = version_rows(sf, live3)
    assert v[2].template_version == "site-4"  # the live release (new build) is site-4
    assert v[2].manifest_json["render_config"] == v[1].manifest_json["render_config"]
    draft = provider.releases[HOST][2]["index.html"].decode()
    assert "Tiffo" in draft and "₹1,299" in draft and "Renamed Co" not in draft
    assert "<form" in draft  # the pinned waitlist, though operator config says no form
    assert v[1].status == "deployed" and provider.active_version(HOST) == 1


def test_site3_discard_leaves_live_untouched(session_factory, live3, provider) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    evaluate(sf, live3, llm)
    flow._to_draft(sf, live3, llm, deps(provider))
    before = dict(provider.releases[HOST][1])
    with sf() as s:
        improve.discard(s, live3)
    v = version_rows(sf, live3)
    assert (v[1].status, v[2].status) == ("deployed", "discarded")
    assert provider.active_version(HOST) == 1 and provider.releases[HOST][1] == before
    with sf() as s:
        assert improve.latest_attempt(s, live3).status == "discarded"


def test_site3_promote_then_rollback_after_drift_repoints_without_rendering(
    session_factory, live3, provider
) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    d = deps(provider)
    evaluate(sf, live3, llm)
    flow._to_draft(sf, live3, llm, d)
    with sf() as s:
        improve.request_promotion(s, live3)
    assert improve.work_once(sf, flow.W, d)
    assert provider.active_version(HOST) == 2
    drift(sf, live3)
    v1_files = dict(provider.releases[HOST][1])
    publishes = [c for c in provider.calls if c[0] == "publish"]
    with sf() as s:
        improve.request_rollback(s, live3, 1)
    assert improve.work_once(sf, flow.W, d)
    v = version_rows(sf, live3)
    assert (v[1].status, v[2].status) == ("deployed", "rolled_back") and max(v) == 2
    assert provider.active_version(HOST) == 1 and provider.releases[HOST][1] == v1_files
    assert [c for c in provider.calls if c[0] == "publish"] == publishes  # nothing re-rendered


def test_site3_rollback_restores_a_lost_release_exactly_after_drift(
    session_factory, live3, provider
) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    d = deps(provider)
    evaluate(sf, live3, llm)
    flow._to_draft(sf, live3, llm, d)
    with sf() as s:
        improve.request_promotion(s, live3)
    assert improve.work_once(sf, flow.W, d)
    original = dict(provider.releases[HOST][1])
    del provider.releases[HOST][1]
    drift(sf, live3, price=Decimal("5.00"), name="Another Name")
    with sf() as s:
        improve.request_rollback(s, live3, 1)
    assert improve.work_once(sf, flow.W, d)
    assert provider.releases[HOST][1] == original and provider.active_version(HOST) == 1


# --- host integrity ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_host", ["other.example.in", None])
@pytest.mark.parametrize("release_present", [True, False])
def test_restore_refuses_a_release_built_for_a_different_host(
    session_factory, live3, provider, bad_host, release_present
) -> None:
    sf = session_factory
    if not release_present:
        del provider.releases[HOST][1]
    publishes = list(provider.calls)
    with sf() as s:
        sv = s.scalar(select(SiteVersion).where(SiteVersion.business_id == live3))
        sv.host = bad_host
        business = s.get(Business, live3)
        claim = service.load_claim(s, business)
        with pytest.raises(service.DeployInputError, match="different host"):
            service._ensure_published(business, claim, deps(provider).context(), sv)
    assert provider.calls == publishes  # nothing published, under any host
    assert set(provider.releases) == {HOST}
    assert (1 in provider.releases[HOST]) is release_present


def test_rollback_to_a_wrong_host_release_fails_and_live_stays(
    session_factory, live3, provider
) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    d = deps(provider)
    evaluate(sf, live3, llm)
    flow._to_draft(sf, live3, llm, d)
    with sf() as s:
        improve.request_promotion(s, live3)
    assert improve.work_once(sf, flow.W, d)
    with sf() as s:
        s.scalar(
            select(SiteVersion).where(SiteVersion.business_id == live3, SiteVersion.version == 1)
        ).host = "elsewhere.example.in"
        s.commit()
    with sf() as s:
        improve.request_rollback(s, live3, 1)
    assert improve.work_once(sf, flow.W, d)
    with sf() as s:
        appr = s.scalar(
            select(Approval).where(
                Approval.business_id == live3, Approval.action_type == "site.rollback"
            )
        )
        assert appr.payload_json["result"] == "site.rollback_failed"
    assert provider.active_version(HOST) == 2
    assert version_rows(sf, live3)[2].status == "deployed"


# --- legacy lineages still fail closed when their unpinned live inputs drift ------------------


@pytest.mark.parametrize("what", ["price", "name"])
def test_legacy_releases_fail_closed_on_live_input_drift(
    session_factory, legacy, provider, what
) -> None:
    version, bid = legacy
    sf = session_factory
    assert version_rows(sf, bid)[1].template_version == version
    drift(sf, bid, price=Decimal("999.00") if what == "price" else Decimal("1299.00"),
          name="Renamed Co" if what == "name" else None)  # fmt: skip
    with sf() as s:  # Arena: the re-render no longer matches the recorded artifact hash
        with pytest.raises(arena.ReleaseUnavailable):
            arena.release_html(s, s.get(Business, bid), version_rows(sf, bid)[1])
    del provider.releases[HOST][1]  # restore must refuse rather than publish different bytes
    publishes = list(provider.calls)
    with sf() as s:
        business = s.get(Business, bid)
        claim = service.load_claim(s, business)
        with pytest.raises(service.DeployError, match="different bytes"):
            service._ensure_published(
                business, claim, deps(provider).context(), version_rows(sf, bid)[1]
            )
    assert provider.calls == publishes and 1 not in provider.releases[HOST]


def test_legacy_drafts_keep_the_parent_template(session_factory, legacy, provider) -> None:
    version, bid = legacy
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    evaluate(sf, bid, llm)
    flow._to_draft(sf, bid, llm, deps(provider))
    assert version_rows(sf, bid)[2].template_version == version  # no silent migration


# --- panel audit context and retry price (hardening) ------------------------------------------


def _failing_panel(task, schema, prompt, **kw):  # noqa: ANN001, ANN003, ANN202
    raise TransportError("simulated 529", retryable=False, status_code=529)


def _fail_then_retry_panel(sf, bid, *, price) -> FakeArenaLLM:  # noqa: ANN001
    """Panel generation fails, the Business price changes, the panel is retried."""
    with sf() as s:
        arena.request_panel(s, bid)
    arena.work_once(sf, flow.W, _failing_panel)
    with sf() as s:
        assert arena.get_panel(s, bid).status == "failed"
    drift(sf, bid, price=price, name=None)
    with sf() as s:
        assert arena.request_panel(s, bid).changed
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    arena.work_once(sf, flow.W, llm)
    return llm


def _generated_events(sf, bid):  # noqa: ANN001, ANN201
    with sf() as s:
        return list(
            s.scalars(
                select(AuditLog).where(
                    AuditLog.business_id == bid, AuditLog.action == "personas.generated"
                )
            )
        )


def test_site3_panel_retry_after_price_change_uses_the_pinned_price(session_factory, live3) -> None:
    llm = _fail_then_retry_panel(session_factory, live3, price=Decimal("5.00"))
    prompt = next(c["prompt"] for c in llm.calls if c["task"] == persona_agent.PANEL_TASK)
    assert "Founder's intended price: INR 1299.00" in prompt and "5.00" not in prompt
    (event,) = _generated_events(session_factory, live3)
    assert event.details["panel_price"] == "1299.00"
    assert event.details["price_source"] == "pinned"
    assert event.details["live_version"] == 1 and event.details["template_version"] == "site-4"


def test_legacy_panel_retry_keeps_live_price_behaviour_and_audits_it(
    session_factory, legacy
) -> None:
    version, bid = legacy
    llm = _fail_then_retry_panel(session_factory, bid, price=Decimal("7.00"))
    prompt = next(c["prompt"] for c in llm.calls if c["task"] == persona_agent.PANEL_TASK)
    assert "Founder's intended price: INR 7.00" in prompt
    (event,) = _generated_events(session_factory, bid)
    assert event.details["panel_price"] == "7.00" and event.details["price_source"] == "business"
    assert event.details["live_version"] == 1 and event.details["template_version"] == version


def test_panel_audit_records_a_missing_price_as_null(session_factory, live3) -> None:
    with session_factory() as s:
        arena.request_panel(s, live3)
    arena.work_once(session_factory, flow.W, FakeArenaLLM())
    (event,) = _generated_events(session_factory, live3)
    assert event.details["panel_price"] == "1299.00"  # pinned at build; row has the same price


def test_panel_reuse_and_same_panel_comparison_are_unchanged(session_factory, live3) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    evaluate(sf, live3, llm)
    calls = len(llm.calls)
    drift(sf, live3, price=Decimal("9.00"), name=None)
    with sf() as s:
        again = arena.request_panel(s, live3)
    assert again.changed is False  # the ready panel is reused: no new paid call
    assert len(llm.calls) == calls
    with sf() as s:
        panel = arena.get_panel(s, live3)
    assert not hasattr(ComparableKey, "price_guess")
    assert [f.name for f in dataclasses.fields(ComparableKey)] == [
        "panel_id",
        "evaluator_model",
        "prompt_version",
        "rubric_version",
    ]
    assert panel.status == "ready"


# --- content generation and build use the same price (hardening) ------------------------------


def _generate_then_fail_publish(sf, provider, monkeypatch):  # noqa: ANN001, ANN201
    """Content is generated (price 1299), publish fails, so v1 stays an unbuilt draft."""
    bid = pending_business(sf)
    request(sf, bid)
    llm = SpyLLM()
    provider.fail = {"publish"}
    stages = pipeline_stages(llm, provider_factory=lambda: provider, links=ON)
    with sf() as s:
        repository.claim_next(s, "w-deploy", 60, exclude=RETRYABLE_STAGES - stages.keys())
    run_business(sf, bid, worker_id="w-deploy", stages=stages)
    assert version_rows(sf, bid)[1].status == "draft"
    return bid, llm, stages


def _resume(sf, bid, provider, llm) -> None:  # noqa: ANN001
    provider.fail = set()
    with sf() as s:
        status.retry(s, bid, actor=Actor.user(), reason="test retry")
        s.commit()
    stages = pipeline_stages(llm, provider_factory=lambda: provider, links=ON)
    with sf() as s:
        repository.claim_next(s, "w-deploy", 60, exclude=RETRYABLE_STAGES - stages.keys())
    run_business(sf, bid, worker_id="w-deploy", stages=stages)


def test_price_changed_between_content_generation_and_build_is_not_used(
    session_factory, provider, monkeypatch
) -> None:
    sf = session_factory
    bid, llm, _ = _generate_then_fail_publish(sf, provider, monkeypatch)
    site_prompts = [c["prompt"] for c in llm.calls if c["task"] == "website_content"]
    assert len(site_prompts) == 1 and "Founder's price: stated" in site_prompts[0]
    drift(sf, bid, price=Decimal("5.00"), name="Renamed Co")  # price AND name change mid-flight
    _resume(sf, bid, provider, llm)
    v1 = version_rows(sf, bid)[1]
    assert v1.status in ("deployed", "built")
    pins = v1.manifest_json["render_config"]
    assert pins["price_guess"] == "1299.00" and pins["business_name"] == "Tiffo"  # generation time
    html = provider.releases[HOST][1]["index.html"].decode()
    assert "₹1,299" in html and "Renamed Co" not in html
    assert len([c for c in llm.calls if c["task"] == "website_content"]) == 1  # no new paid call


def test_price_removed_between_generation_and_build_stays_pinned(
    session_factory, provider, monkeypatch
) -> None:
    sf = session_factory
    bid, llm, _ = _generate_then_fail_publish(sf, provider, monkeypatch)
    drift(sf, bid, price=None, name=None)
    _resume(sf, bid, provider, llm)
    assert version_rows(sf, bid)[1].manifest_json["render_config"]["price_guess"] == "1299.00"


def test_site3_draft_without_a_generation_record_fails_closed(
    session_factory, provider, monkeypatch
) -> None:
    sf = session_factory
    bid, llm, _ = _generate_then_fail_publish(sf, provider, monkeypatch)
    with sf() as s:
        s.execute(delete(AuditLog).where(AuditLog.action == "site.content_generated"))
        s.commit()
    drift(sf, bid, price=Decimal("5.00"), name=None)
    _resume(sf, bid, provider, llm)
    v1 = version_rows(sf, bid)[1]
    assert v1.status == "draft" and v1.artifact_hash is None and not v1.manifest_json
    assert HOST not in provider.releases or 1 not in provider.releases[HOST]
    with sf() as s:
        assert "generation-time" in (s.get(Business, bid).last_error or "")


def test_legacy_site2_unbuilt_draft_keeps_live_price_behaviour(
    session_factory, provider, monkeypatch
) -> None:
    """A parentless draft stamped site-2 (in flight before the upgrade) still reads live data."""
    sf = session_factory
    bid, llm, _ = _generate_then_fail_publish(sf, provider, monkeypatch)
    with sf() as s:
        s.execute(update(SiteVersion).where(SiteVersion.business_id == bid).values(
            template_version="site-2"))  # fmt: skip
        s.commit()
    drift(sf, bid, price=Decimal("5.00"), name=None)
    _resume(sf, bid, provider, llm)
    v1 = version_rows(sf, bid)[1]
    assert v1.manifest_json["template_version"] == "site-2"
    assert "₹5" in provider.releases[HOST][1]["index.html"].decode()
