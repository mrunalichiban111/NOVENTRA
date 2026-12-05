"""Template `site-2` and per-release pinning (FR-SITE-3, FR-SITE-7): the frozen `site-1` output,
same-origin form, footer wording, and re-rendering from the manifest's own render_config so
later operator config can never change an existing release. No network, no model calls."""

from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import config
from app.deploy import service
from app.deploy.providers import MockDeployProvider
from app.deploy.render import (
    ReleaseConfigError,
    inherited_render,
    pinned_render,
    render_site,
    require_pinned,
)
from app.deploy.site_model import (
    WAITLIST_PATH,
    SiteConfigError,
    SiteLinks,
    normalize_render_config,
)
from app.deploy.visible_text import extract_visible_text
from app.models import SiteVersion
from app.pipeline import repository
from app.pipeline.handlers import pipeline_stages
from app.pipeline.runner import run_business
from app.pipeline.status import RETRYABLE_STAGES
from tests.arena.helpers import FakeArenaLLM, configure
from tests.deploy.helpers import fixture_content
from tests.improve import test_improve_flow as flow
from tests.m3_helpers import SpyLLM
from tests.test_deploy_pipeline import pending_business, request

ON = SiteLinks("https://noventras.biz/api/public/waitlist", "abuse@example.in")
OFF = SiteLinks(None, None)

# sha256 of manifest.json for the legacy template, captured BEFORE site-2 existed (Phase A).
GOLDEN_SITE1 = {
    "on": "423052c1570fda1e32952557b94aac9d8182eab82feac974c2b71f50f8e277ed",
    "off": "92b50f04e911dc43e455d7a1a99619e6baa676615bd4d592d2e5579090555d08",
}


def build(links: SiteLinks, **kw):  # noqa: ANN003, ANN201
    return render_site(
        fixture_content(),
        business_name="LocalLoop",
        host="localloop.example.in",
        price_guess=Decimal("1299"),
        links=links,
        **kw,
    )


def page(site) -> str:  # noqa: ANN001
    return site.files["index.html"].decode("utf-8")


def test_site1_output_is_byte_identical_to_before_phase_a() -> None:
    golden_links = SiteLinks("https://app.example.in/api/public/waitlist", "abuse@example.in")
    assert build(golden_links).artifact_hash == GOLDEN_SITE1["on"]
    assert build(OFF).artifact_hash == GOLDEN_SITE1["off"]
    assert build(ON).manifest["template_version"] == "site-1"
    assert "render_config" not in build(ON).manifest


def test_site2_posts_same_origin_and_allows_only_self() -> None:
    site = build(ON, template_version="site-2")
    html = page(site)
    assert f'action="{WAITLIST_PATH}"' in html and 'method="post"' in html
    assert "form-action &#39;self&#39;" in html and "noventras.biz" not in html
    assert 'name="site"' not in html  # the site is identified from Host, never a field
    assert 'name="name"' not in html  # only the email is stored, so only the email is asked
    assert 'name="website"' in html and 'tabindex="-1"' in html  # honeypot kept
    assert "This page collects early interest." in html
    assert site.manifest["render_config"] == {"waitlist": True, "abuse_email": "abuse@example.in"}
    assert site.manifest["template_version"] == "site-2"


def test_site2_without_form_has_no_form_and_no_interest_wording() -> None:
    html = page(build(OFF, template_version="site-2"))
    assert "<form" not in html and "waitlist opens soon" in html
    assert "collects early interest" not in html
    assert "form-action &#39;none&#39;" in html and "mailto:" not in html


def test_site2_render_config_beats_current_operator_links() -> None:
    first = build(ON, template_version="site-2")
    cfg = first.manifest["render_config"]
    # Operator later turns the form and abuse address off: the pinned release is unchanged.
    again = build(OFF, template_version="site-2", render_config=cfg)
    assert again.artifact_hash == first.artifact_hash and again.files == first.files
    # ...while a new release without a pin follows the new settings.
    assert build(OFF, template_version="site-2").artifact_hash != first.artifact_hash


def test_unknown_template_and_bad_pinned_config_are_refused() -> None:
    with pytest.raises(ValueError):
        build(ON, template_version="site-9")
    with pytest.raises(SiteConfigError):
        normalize_render_config({"waitlist": True, "abuse_email": "not an email"})


def test_inheritance_keeps_the_parent_template_and_never_migrates() -> None:
    parent = build(ON, template_version="site-2").manifest
    assert inherited_render(parent, OFF, has_parent=True) == (
        "site-2",
        {"waitlist": True, "abuse_email": "abuse@example.in"},
    )
    legacy = build(ON).manifest
    assert pinned_render(legacy) == ("site-1", None)
    assert inherited_render(legacy, OFF, has_parent=True) == ("site-1", None)  # stays legacy
    assert pinned_render({}) == (None, None)


def test_parentless_initial_generation_creates_site4_pins_from_current_data() -> None:
    """A genuinely new parentless build now starts on the current template (site-4)."""
    assert inherited_render(
        None,
        ON,
        has_parent=False,
        business_name="LocalLoop",
        price_guess=Decimal("149"),
        visual_direction="neutral",
        hero_layout="centered",
    ) == (
        "site-4",
        {
            "waitlist": True,
            "abuse_email": "abuse@example.in",
            "business_name": "LocalLoop",
            "price_guess": "149.00",
            "visual_direction": "neutral",
            "hero_layout": "centered",
        },
    )


def test_parentless_site3_pins_are_unchanged_when_site3_is_requested() -> None:
    assert inherited_render(
        None,
        ON,
        has_parent=False,
        business_name="LocalLoop",
        price_guess=Decimal("149"),
        template_version="site-3",
    ) == (
        "site-3",
        {
            "waitlist": True,
            "abuse_email": "abuse@example.in",
            "business_name": "LocalLoop",
            "price_guess": "149.00",
        },
    )
    version, cfg = inherited_render(
        None, OFF, has_parent=False, business_name="X Co", template_version="site-3"
    )
    assert version == "site-3" and cfg["waitlist"] is False and cfg["price_guess"] is None


GOOD_CFG = {"waitlist": True, "abuse_email": None}
BAD_MANIFESTS = {
    "none": None,
    "empty": {},
    "list": [],
    "string": "site-2",
    "no_template_version": {"files": {}},
    "unsupported_version": {"template_version": "site-9"},
    "site2_without_config": {"template_version": "site-2"},
    "site2_config_not_mapping": {"template_version": "site-2", "render_config": "on"},
    "site2_config_list": {"template_version": "site-2", "render_config": [True]},
    "site2_config_missing_waitlist": {
        "template_version": "site-2",
        "render_config": {"abuse_email": None},
    },
    "site2_config_missing_abuse": {
        "template_version": "site-2",
        "render_config": {"waitlist": True},
    },
    "site2_waitlist_not_bool": {
        "template_version": "site-2",
        "render_config": {"waitlist": "yes", "abuse_email": None},
    },
    "site2_bad_abuse_email": {
        "template_version": "site-2",
        "render_config": {"waitlist": True, "abuse_email": "not an email"},
    },
}


@pytest.mark.parametrize("manifest", BAD_MANIFESTS.values(), ids=BAD_MANIFESTS.keys())
def test_declared_parent_with_bad_manifest_fails_closed(manifest) -> None:  # noqa: ANN001
    with pytest.raises(ReleaseConfigError):
        inherited_render(manifest, ON, has_parent=True)  # never today's operator config
    with pytest.raises(ReleaseConfigError):
        require_pinned(manifest)


def test_require_pinned_accepts_valid_manifests() -> None:
    assert require_pinned(build(ON).manifest) == ("site-1", None)
    assert require_pinned({"template_version": "site-2", "render_config": GOOD_CFG}) == (
        "site-2",
        GOOD_CFG,
    )


def _sv(status: str, manifest, **kw):  # noqa: ANN001, ANN003, ANN202
    return SimpleNamespace(
        version=2,
        status=status,
        content_json=fixture_content().model_dump(mode="json"),
        manifest_json=manifest,
        artifact_hash=kw.get("artifact_hash"),
        parent_version=kw.get("parent_version"),
        template_version=kw.get("template_version"),
    )


CLAIM = service.Claim(host="localloop.example.in", name="LocalLoop", slug="localloop")
BIZ = SimpleNamespace(price_guess=Decimal("1299"))


def test_unbuilt_draft_uses_declared_parent_or_defaults() -> None:
    ctx = SimpleNamespace(links=ON)
    s2_parent = build(OFF, template_version="site-2").manifest  # waitlist pinned OFF
    site = service._render(_sv("draft", {}), BIZ, CLAIM, ctx, s2_parent, has_parent=True)
    assert site.manifest["render_config"]["waitlist"] is False  # parent beats operator ON
    legacy = service._render(_sv("draft", {}), BIZ, CLAIM, ctx, build(ON).manifest, has_parent=True)
    assert legacy.manifest["template_version"] == "site-1"
    # parentless draft stamped site-2 (or unstamped): today's operator defaults
    first = service._render(_sv("draft", {}, template_version="site-2"), BIZ, CLAIM, ctx)
    assert first.manifest["render_config"]["waitlist"] is True


@pytest.mark.parametrize("manifest", BAD_MANIFESTS.values(), ids=BAD_MANIFESTS.keys())
def test_declared_parent_bad_manifest_fails_in_service_render(manifest) -> None:  # noqa: ANN001
    with pytest.raises(service.DeployInputError):
        service._render(
            _sv("draft", {}),
            BIZ,
            CLAIM,
            SimpleNamespace(links=ON),
            manifest,
            has_parent=True,
        )


@pytest.mark.parametrize("manifest", BAD_MANIFESTS.values(), ids=BAD_MANIFESTS.keys())
@pytest.mark.parametrize("status", ["built", "failed", "deployed", "superseded", "rolled_back"])
def test_built_version_with_damaged_manifest_fails_closed(manifest, status) -> None:  # noqa: ANN001
    sv = _sv(status, manifest, artifact_hash="a" * 64)
    with pytest.raises(service.DeployInputError):  # never re-rendered as if it were unbuilt
        service._render(sv, BIZ, CLAIM, SimpleNamespace(links=ON))


def test_draft_that_already_records_build_artifacts_is_refused() -> None:
    with pytest.raises(service.DeployInputError):
        service._render(
            _sv("draft", {"template_version": "site-1"}, artifact_hash="a" * 64),
            BIZ,
            CLAIM,
            SimpleNamespace(links=ON),
        )


def test_service_rerender_uses_pinned_settings_even_if_config_changed() -> None:
    built = build(ON, template_version="site-2")
    sv = _sv("built", built.manifest, artifact_hash=built.artifact_hash)
    ctx = SimpleNamespace(links=OFF)  # operator config today differs from build time
    claim = service.Claim(host="localloop.example.in", name="LocalLoop", slug="localloop")
    biz = SimpleNamespace(price_guess=Decimal("1299"))
    assert service._render(sv, biz, claim, ctx).artifact_hash == built.artifact_hash


def test_m5_text_extraction_reads_site2_and_form_labels_are_visible() -> None:
    sections = dict(extract_visible_text(page(build(ON, template_version="site-2"))))
    assert "Email" in sections["cta"] and "collects early interest" in sections["footer"]
    assert "Leave this field empty" not in sections["cta"]  # honeypot stays hidden


# --- integration: real pipeline + M6 draft + rollback --------------------------------------


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)


def live_with_links(sf, links: SiteLinks):  # noqa: ANN001, ANN201
    bid = pending_business(sf)
    request(sf, bid)
    provider = MockDeployProvider()
    stages = pipeline_stages(SpyLLM(), provider_factory=lambda: provider, links=links)
    with sf() as s:
        repository.claim_next(s, "w-deploy", 60, exclude=RETRYABLE_STAGES - stages.keys())
    run_business(sf, bid, worker_id="w-deploy", stages=stages)
    return bid


def manifests(sf, bid):  # noqa: ANN001, ANN201
    with sf() as s:
        return {
            v.version: v
            for v in s.scalars(select(SiteVersion).where(SiteVersion.business_id == bid))
        }


def test_new_release_is_site3_with_its_pins_recorded(session_factory) -> None:
    bid = live_with_links(session_factory, ON)
    v1 = manifests(session_factory, bid)[1]
    assert v1.template_version == "site-4" and v1.manifest_json["template_version"] == "site-4"
    assert v1.manifest_json["render_config"] == {
        "waitlist": True,
        "abuse_email": "abuse@example.in",
        "business_name": "Tiffo",
        "price_guess": "1299.00",
        "visual_direction": "hospitality",
        "hero_layout": "editorial",
    }
    assert v1.content_hash == v1.manifest_json["content_hash"]


@pytest.mark.parametrize("built_with_form", [True, False])
def test_m6_draft_inherits_parent_config_and_rollback_still_works(
    session_factory, monkeypatch, built_with_form
) -> None:
    sf = session_factory
    llm = FakeArenaLLM(reward_marker=flow.MARKER)
    deps = flow._deps()
    bid = live_with_links(sf, ON if built_with_form else OFF)
    with sf() as s:
        flow.arena.request_panel(s, bid)
    flow.arena.work_once(sf, flow.W, llm)  # M5 re-renders v1 from its pinned config
    with sf() as s:
        flow.arena.request_evaluation(s, bid)
    flow.arena.work_once(sf, flow.W, llm)
    # Operator config now says the opposite of what v1 was built with.
    monkeypatch.setattr(config, "WAITLIST_POST_URL", "" if built_with_form else ON.waitlist_action)
    flow._to_draft(sf, bid, llm, deps)
    v = manifests(sf, bid)
    assert v[2].manifest_json["render_config"] == v[1].manifest_json["render_config"]
    assert v[2].manifest_json["render_config"]["waitlist"] is built_with_form
    assert v[1].status == "deployed" and v[2].status == "built"  # live untouched by the draft
    with sf() as s:
        flow.improve.discard(s, bid)
    assert manifests(sf, bid)[1].status == "deployed"
