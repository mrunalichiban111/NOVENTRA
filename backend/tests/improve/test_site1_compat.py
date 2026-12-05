"""A stored legacy `site-1` release through M5 re-render, restoration, M6 drafts, promote and
rollback (Phase A.1). The release is built by the REAL pipeline with the real legacy renderer
(only `service._render` is swapped for one that never passes a template version, which is
exactly what pre-Phase-A code did), so it has no `render_config`. Mock provider and fixtures
only; *_test database; no model calls."""

import pytest
from sqlalchemy import select

from app import config
from app.deploy import service
from app.deploy.providers import MockDeployProvider
from app.deploy.render import render_site
from app.deploy.site_model import SiteLinks
from app.llm.schemas import WebsiteContent
from app.models import AuditLog, Business, SiteVersion
from app.pipeline import arena, improve, repository
from app.pipeline.handlers import pipeline_stages
from app.pipeline.runner import run_business
from app.pipeline.status import RETRYABLE_STAGES
from tests.arena.helpers import FakeArenaLLM, configure, live_business
from tests.improve import test_improve_flow as flow
from tests.m3_helpers import SpyLLM
from tests.test_deploy_pipeline import HOST, pending_business, request

ON = SiteLinks("https://app.example.in/api/public/waitlist", "abuse@example.in")


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    monkeypatch.setattr(config, "WAITLIST_POST_URL", ON.waitlist_action)
    monkeypatch.setattr(config, "ABUSE_REPORT_EMAIL", ON.abuse_email)


def _legacy_render(sv, business, claim, ctx, parent_manifest=None, **_):  # noqa: ANN001, ANN003, ANN202
    return render_site(
        WebsiteContent.model_validate(sv.content_json),
        business_name=claim.name,
        host=claim.host,
        price_guess=business.price_guess,
        links=ctx.links,
    )


@pytest.fixture
def provider() -> MockDeployProvider:
    return MockDeployProvider()


@pytest.fixture
def legacy_live(session_factory, provider, monkeypatch):  # noqa: ANN001, ANN201
    """LIVE business whose v1 is a genuine site-1 release (form on, no render_config)."""
    bid = pending_business(session_factory)
    request(session_factory, bid)
    stages = pipeline_stages(SpyLLM(), provider_factory=lambda: provider, links=ON)
    with monkeypatch.context() as m:
        m.setattr(service, "_render", _legacy_render)
        with session_factory() as s:
            repository.claim_next(s, "w-deploy", 60, exclude=RETRYABLE_STAGES - stages.keys())
        run_business(session_factory, bid, worker_id="w-deploy", stages=stages)
    return bid


def versions(sf, bid):  # noqa: ANN001, ANN201
    with sf() as s:
        return {
            v.version: v
            for v in s.scalars(select(SiteVersion).where(SiteVersion.business_id == bid))
        }


def deps(provider):  # noqa: ANN001, ANN201
    return improve.Deps(provider_factory=lambda: provider)


def evaluate(sf, bid, llm):  # noqa: ANN001, ANN202
    with sf() as s:
        arena.request_panel(s, bid)
    arena.work_once(sf, flow.W, llm)
    with sf() as s:
        arena.request_evaluation(s, bid)
    arena.work_once(sf, flow.W, llm)


def test_fixture_is_a_real_site1_release(session_factory, legacy_live, provider) -> None:
    v1 = versions(session_factory, legacy_live)[1]
    assert v1.status == "deployed" and v1.template_version == "site-1"
    assert v1.manifest_json["template_version"] == "site-1"
    assert "render_config" not in v1.manifest_json
    html = provider.releases[HOST][1]["index.html"].decode()
    assert 'name="site"' in html and "This page collects early interest." in html  # legacy form
    assert provider.active_version(HOST) == 1


def test_m5_rerender_of_a_site1_release_matches_its_artifact_hash(
    session_factory, legacy_live
) -> None:
    with session_factory() as s:
        sv = versions(session_factory, legacy_live)[1]
        html = arena.release_html(s, s.get(Business, legacy_live), sv)
    assert 'name="site"' in html and "This page collects early interest." in html


def test_site1_rerender_refuses_if_operator_config_changed(
    session_factory, legacy_live, monkeypatch
) -> None:
    """Documented legacy limit: site-1 has no pinned settings, so drift is detected, not hidden."""
    monkeypatch.setattr(config, "ABUSE_REPORT_EMAIL", "")
    with session_factory() as s:
        sv = versions(session_factory, legacy_live)[1]
        with pytest.raises(arena.ReleaseUnavailable):
            arena.release_html(s, s.get(Business, legacy_live), sv)


def test_lost_site1_release_is_restored_byte_identically(
    session_factory, legacy_live, provider
) -> None:
    original = dict(provider.releases[HOST][1])
    del provider.releases[HOST][1]  # storage lost the release directory
    sf = session_factory
    with sf() as s:
        business = s.get(Business, legacy_live)
        sv = versions(sf, legacy_live)[1]
        claim = service.load_claim(s, business)
        service._ensure_published(business, claim, deps(provider).context(), sv)
    assert provider.releases[HOST][1] == original  # same files, same manifest, same hash


def test_site1_draft_stays_site1_then_promote_and_rollback_work(
    session_factory, legacy_live, provider
) -> None:
    sf, bid = session_factory, legacy_live
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    d = deps(provider)
    evaluate(sf, bid, llm)
    flow._to_draft(sf, bid, llm, d)  # builds v2, same-panel evaluation, draft_evaluated
    v = versions(sf, bid)
    assert v[2].status == "built" and v[1].status == "deployed"  # live untouched by the draft
    assert v[2].template_version == "site-1" and "render_config" not in v[2].manifest_json
    assert 'name="site"' in provider.releases[HOST][2]["index.html"].decode()

    with sf() as s:
        improve.request_promotion(s, bid)
    assert improve.work_once(sf, flow.W, d)
    v = versions(sf, bid)
    assert (v[1].status, v[2].status) == ("superseded", "deployed")
    assert provider.active_version(HOST) == 2

    v1_files = dict(provider.releases[HOST][1])
    with sf() as s:
        improve.request_rollback(s, bid, 1)
    assert improve.work_once(sf, flow.W, d)
    v = versions(sf, bid)
    assert (v[1].status, v[2].status) == ("deployed", "rolled_back")
    assert provider.active_version(HOST) == 1
    assert provider.releases[HOST][1] == v1_files  # repointed, not regenerated
    assert max(v) == 2  # no new version was created by the rollback


def test_rollback_restores_a_lost_site1_release_exactly(
    session_factory, legacy_live, provider
) -> None:
    sf, bid = session_factory, legacy_live
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    d = deps(provider)
    evaluate(sf, bid, llm)
    flow._to_draft(sf, bid, llm, d)
    with sf() as s:
        improve.request_promotion(s, bid)
    assert improve.work_once(sf, flow.W, d)
    original = dict(provider.releases[HOST][1])
    del provider.releases[HOST][1]
    with sf() as s:
        improve.request_rollback(s, bid, 1)
    assert improve.work_once(sf, flow.W, d)
    assert provider.releases[HOST][1] == original and provider.active_version(HOST) == 1
    assert versions(sf, bid)[1].status == "deployed"


# --- fail-closed: damaged / missing release data must never fall back to today's settings ---

DAMAGED = {
    "empty": {},
    "unsupported_version": {"template_version": "site-9"},
    "site2_without_config": {"template_version": "site-2"},
}


def start_to_approved(sf, bid, llm):  # noqa: ANN001, ANN202
    evaluate(sf, bid, llm)
    with sf() as s:
        attempt, _ = improve.start(s, bid)
        for q in attempt.questions_json:
            improve.answer(s, bid, q["id"], None, not_decided=True)
        attempt = improve.generate_proposal(s, bid)
        ids = [i["id"] for i in attempt.proposal_json["items"]]
        improve.approve(s, bid, ids, approve_consequential=False)


@pytest.mark.parametrize("damage", DAMAGED.values(), ids=DAMAGED.keys())
def test_draft_from_a_live_release_with_damaged_manifest_fails_and_live_is_untouched(
    session_factory, legacy_live, provider, damage
) -> None:
    sf, bid = session_factory, legacy_live
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    start_to_approved(sf, bid, llm)
    files_before = dict(provider.releases[HOST][1])
    publishes = [c for c in provider.calls if c[0] == "publish"]
    with sf() as s:
        v1 = s.scalar(select(SiteVersion).where(SiteVersion.business_id == bid))
        v1.manifest_json = damage
        s.commit()
    assert improve.work_once(sf, flow.W, deps(provider))  # the build is attempted and fails
    with sf() as s:
        a = improve.latest_attempt(s, bid)
        assert a.status == "not_promoted" and a.outcome == "not_promoted"
        assert a.reason.startswith("draft_build_failed")
        audits = [e.action for e in s.scalars(select(AuditLog).where(AuditLog.business_id == bid))]
        assert "improve.draft_failed" in audits
        rows = s.scalars(select(SiteVersion).where(SiteVersion.business_id == bid)).all()
        assert [(r.version, r.status) for r in rows] == [(1, "deployed")]  # no draft stored
        assert rows[0].manifest_json == damage  # not rewritten
        assert s.get(Business, bid).status == "LIVE"
    assert provider.active_version(HOST) == 1 and set(provider.releases[HOST]) == {1}
    assert provider.releases[HOST][1] == files_before
    assert [c for c in provider.calls if c[0] == "publish"] == publishes  # nothing published


def test_build_rejects_a_declared_parent_that_does_not_exist(
    session_factory, legacy_live, provider
) -> None:
    sf = session_factory
    with sf() as s:
        business = s.get(Business, legacy_live)
        v1 = s.scalar(select(SiteVersion).where(SiteVersion.business_id == legacy_live))
        draft = SiteVersion(
            business_id=legacy_live,
            version=2,
            content_json=v1.content_json,
            content_hash=v1.content_hash,
            status="draft",
            host=v1.host,
            parent_version=99,  # declared, but there is no such row
        )
        s.add(draft)
        s.flush()
        claim = service.load_claim(s, business)
        with pytest.raises(service.DeployInputError, match="parent v99"):
            service._build(s, business, claim, deps(provider).context(), draft)
    assert 2 not in provider.releases[HOST]


def test_build_with_damaged_parent_manifest_fails_without_publishing(
    session_factory, legacy_live, provider
) -> None:
    sf = session_factory
    with sf() as s:
        business = s.get(Business, legacy_live)
        v1 = s.scalar(select(SiteVersion).where(SiteVersion.business_id == legacy_live))
        v1.manifest_json = {}
        draft = SiteVersion(
            business_id=legacy_live,
            version=2,
            content_json=v1.content_json,
            content_hash=v1.content_hash,
            status="draft",
            host=v1.host,
            parent_version=1,
        )
        s.add(draft)
        s.flush()
        claim = service.load_claim(s, business)
        with pytest.raises(service.DeployInputError):
            service._build(s, business, claim, deps(provider).context(), draft)
    assert 2 not in provider.releases[HOST]


def test_restore_of_a_built_release_with_damaged_manifest_fails_closed(
    session_factory, legacy_live, provider
) -> None:
    sf = session_factory
    del provider.releases[HOST][1]  # release lost, so a re-render would be needed
    publishes = [c for c in provider.calls if c[0] == "publish"]
    with sf() as s:
        business = s.get(Business, legacy_live)
        sv = s.scalar(select(SiteVersion).where(SiteVersion.business_id == legacy_live))
        assert sv.artifact_hash  # it is built
        sv.manifest_json = {}
        claim = service.load_claim(s, business)
        with pytest.raises(service.DeployInputError):
            service._ensure_published(business, claim, deps(provider).context(), sv)
    assert 1 not in provider.releases[HOST]
    assert [c for c in provider.calls if c[0] == "publish"] == publishes


def test_arena_rerender_of_a_damaged_site1_release_is_still_hash_verified(
    session_factory, legacy_live
) -> None:
    """Arena behaviour is unchanged: it re-renders and compares with the stored artifact_hash.
    For site-1 the legacy fallback reproduces the exact bytes, which the hash proves."""
    with session_factory() as s:
        sv = s.scalar(select(SiteVersion).where(SiteVersion.business_id == legacy_live))
        sv.manifest_json = {}
        html = arena.release_html(s, s.get(Business, legacy_live), sv)
    assert 'name="site"' in html


def test_arena_rerender_of_a_damaged_pinned_release_is_refused_by_the_hash(
    session_factory,
) -> None:
    bid = live_business(session_factory)  # a genuine (new, parentless) site-4 release
    with session_factory() as s:
        sv = s.scalar(select(SiteVersion).where(SiteVersion.business_id == bid))
        assert sv.template_version == "site-4"
        sv.manifest_json = {}  # damaged: arena falls back to legacy, whose bytes differ
        with pytest.raises(arena.ReleaseUnavailable):
            arena.release_html(s, s.get(Business, bid), sv)
