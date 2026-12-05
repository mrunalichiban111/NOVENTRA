"""Site-4 (visual upgrade): pins, classifier, determinism, validator fit, back-compat.
Pure: no DB, no network, no model calls."""

import copy
import hashlib
from decimal import Decimal

import pytest

from app.deploy import render as render_mod
from app.deploy.render import (
    FROZEN_SHA256,
    TEMPLATES_DIR,
    ReleaseConfigError,
    inherited_render,
    load_assets,
    release_price,
    render_site,
    require_pinned,
)
from app.deploy.site_model import (
    CURRENT_TEMPLATE_VERSION,
    SiteConfigError,
    SiteLinks,
    default_render_config,
    normalize_render_config,
)
from app.deploy.validate import ArtifactError, validate_artifacts
from app.deploy.visible_text import extract_visible_text
from app.deploy.visual import (
    DIRECTIONS,
    HERO_LAYOUTS,
    classify_direction,
    layout_for,
)
from tests.deploy.helpers import content, fixture_content, max_content

ON = SiteLinks("https://noventras.biz/api/public/waitlist", "abuse@example.in")
OFF = SiteLinks()
PINNED_ON = SiteLinks("/api/public/waitlist", "abuse@example.in")  # what a pinned release uses
HOST = "demo.example.in"


def cfg(direction="tech", layout="split", links=ON, price=Decimal("999")):
    return default_render_config(
        links,
        "site-4",
        business_name="Demo Co",
        price_guess=price,
        visual_direction=direction,
        hero_layout=layout,
    )


def build(c, links=ON, body=None, price=Decimal("999"), name="Demo Co"):
    return render_site(
        body or fixture_content(),
        business_name=name,
        host=HOST,
        price_guess=price,
        links=links,
        template_version="site-4",
        render_config=c,
    )


# --- selection and pins ----------------------------------------------------------------------


def test_current_template_is_site4_and_new_build_pins_everything() -> None:
    assert CURRENT_TEMPLATE_VERSION == "site-4"
    v, c = inherited_render(
        None, ON, has_parent=False, business_name="Demo Co", price_guess=Decimal("5"),
        visual_direction="services", hero_layout="centered",
    )  # fmt: skip
    assert v == "site-4" and set(c) == {
        "waitlist", "abuse_email", "business_name", "price_guess", "visual_direction", "hero_layout",
    }  # fmt: skip


def test_new_site4_build_requires_valid_visual_pins() -> None:
    for kw in (
        {},
        {"visual_direction": "tech"},
        {"visual_direction": "bogus", "hero_layout": "split"},
        {"visual_direction": "tech", "hero_layout": "bogus"},
    ):
        with pytest.raises(SiteConfigError):
            inherited_render(None, ON, has_parent=False, business_name="X", **kw)


def test_site4_config_is_strict() -> None:
    good = cfg()
    assert normalize_render_config(good, "site-4") == good
    for bad in (
        {k: v for k, v in good.items() if k != "hero_layout"},
        {**good, "extra": 1},
        {**good, "visual_direction": "Tech"},
        {**good, "visual_direction": None},
        {**good, "hero_layout": "wide"},
    ):
        with pytest.raises(SiteConfigError):
            normalize_render_config(bad, "site-4")
    with pytest.raises(SiteConfigError):  # a site-3 config is not a site-4 config
        normalize_render_config({k: v for k, v in good.items() if k[0] not in "vh"}, "site-4")


def test_site3_config_rejects_site4_keys() -> None:
    c3 = default_render_config(ON, "site-3", business_name="X", price_guess=None)
    with pytest.raises(SiteConfigError):
        normalize_render_config(
            {**c3, "visual_direction": "tech", "hero_layout": "split"}, "site-3"
        )


def test_parented_release_keeps_parent_template_and_pins() -> None:
    c3 = default_render_config(ON, "site-3", business_name="Old", price_guess=Decimal("7"))
    m3 = {"template_version": "site-3", "render_config": c3}
    assert inherited_render(m3, OFF, has_parent=True) == ("site-3", c3)
    m4 = {"template_version": "site-4", "render_config": cfg("hospitality", "editorial")}
    assert inherited_render(m4, OFF, has_parent=True) == ("site-4", m4["render_config"])
    with pytest.raises(ReleaseConfigError):  # a damaged site-4 manifest fails closed
        require_pinned({"template_version": "site-4", "render_config": {"waitlist": True,
                        "abuse_email": None}}, "release")  # fmt: skip


def test_pins_win_over_live_name_and_price() -> None:
    c = cfg(price=Decimal("1299"))
    a = build(c)
    b = build(c, links=OFF, price=Decimal("1"), name="Live Name")
    assert a.artifact_hash == b.artifact_hash
    html = a.files["index.html"].decode()
    assert "Demo Co" in html and "₹1,299" in html and "Live Name" not in html
    assert release_price(
        {"template_version": "site-4", "render_config": c}, Decimal("1")
    ) == Decimal("1299")


def test_render_without_config_is_refused() -> None:
    with pytest.raises(ReleaseConfigError):
        render_site(
            fixture_content(), business_name="X", host=HOST, price_guess=None, links=ON,
            template_version="site-4",
        )  # fmt: skip


# --- classifier ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("idea", "expected"),
    [
        ("Homemade tiffin meals for office workers", "hospitality"),
        ("AI bookkeeping SOFTWARE platform for sellers", "tech"),
        ("Brand design consultancy and photography studio", "services"),
        ("A thing for people", "neutral"),
        ("", "neutral"),
        (None, "neutral"),
        ("bakery, kitchen and an app", "hospitality"),  # 2 hits vs 1
        ("bakery and software", "neutral"),  # 1-1 tie
        ("Ｓａａｓ ＳＯＦＴＷＡＲＥ  tool", "tech"),  # NFKC + casefold
        ("restaurants and cakes", "hospitality"),  # plural suffix
        ("webapp-like barcode", "neutral"),  # word boundaries: no partial matches
    ],
)
def test_classifier(idea, expected) -> None:  # noqa: ANN001
    assert classify_direction(idea) == expected


def test_classifier_is_deterministic_and_uses_target_customer() -> None:
    assert classify_direction("a thing", "software teams") == "tech"
    assert classify_direction("a platform", "analytics dashboard teams") == "tech"
    assert len({classify_direction("Tiffin Catering Kitchen") for _ in range(5)}) == 1


def test_layout_table_is_fixed_and_valid() -> None:
    assert {layout_for(d) for d in DIRECTIONS} <= set(HERO_LAYOUTS)
    assert [layout_for(d) for d in DIRECTIONS] == ["editorial", "split", "centered", "centered"]
    with pytest.raises(ValueError):
        layout_for("unknown")


# --- rendering, validator fit, integrity -----------------------------------------------------


@pytest.mark.parametrize("direction", DIRECTIONS)
@pytest.mark.parametrize("layout", HERO_LAYOUTS)
@pytest.mark.parametrize("links", [ON, OFF], ids=["waitlist", "no-waitlist"])
def test_every_combination_renders_validates_and_is_deterministic(direction, layout, links) -> None:  # noqa: ANN001
    c = cfg(direction, layout, links)
    a, b = build(c, links), build(c, links)
    assert a.artifact_hash == b.artifact_hash and a.files == b.files
    assert a.manifest["render_config"] == c
    assert f'class="dir-{direction} hero-{layout}"' in a.files["index.html"].decode()
    assert set(a.manifest["files"]) == {"index.html", "styles.css"}  # manifest.json hashes these
    html = a.files["index.html"].decode()
    assert ("<form" in html) is (links.waitlist_action is not None)
    validate_artifacts(a.files, PINNED_ON if links.waitlist_action else OFF)


def test_max_length_content_passes_the_validator() -> None:
    site = build(cfg("hospitality", "editorial"), body=content(max_content()))
    validate_artifacts(site.files, PINNED_ON)


def test_different_pins_change_the_artifact_only_via_pins() -> None:
    hashes = {build(cfg(d, layout_for(d))).artifact_hash for d in DIRECTIONS}
    assert len(hashes) == len(DIRECTIONS)


def test_site4_css_uses_the_constructs_the_validator_allows() -> None:
    css = (TEMPLATES_DIR / "site-4.css").read_text()
    for needed in (
        "var(--",
        "linear-gradient(",
        "clamp(",
        "::before",
        "::after",
        "@media",
        "prefers-reduced-motion",
    ):
        assert needed in css
    for banned in ("@import", "url(", "expression(", "\\", "behavior:", "http:", "https:"):
        assert banned not in css


def test_image_free_fallback_has_no_images_scripts_or_remote_assets() -> None:
    html = build(cfg()).files["index.html"].decode().lower()
    for banned in ("<img", "<svg", "<script", "src=", "http://", "https://noventras.biz/x"):
        assert banned not in html
    assert 'aria-hidden="true"' in html  # decorative art is hidden from assistive tech


def test_anchor_navigation_targets_exist() -> None:
    html = build(cfg()).files["index.html"].decode()
    for target in ("offer", "how", "faq", "join", "main"):
        assert f'href="#{target}"' in html and f'id="{target}"' in html


def test_arena_sees_the_real_sections_and_not_decorative_art() -> None:
    sections = dict(extract_visible_text(build(cfg()).files["index.html"].decode()))
    for name in ("hero", "problem", "offer", "how_it_works", "proof", "pricing", "faq", "cta"):
        assert name in sections
    assert "Leave this field empty" not in " ".join(sections.values())  # honeypot hidden


def test_waitlist_form_is_unchanged_same_origin_with_honeypot() -> None:
    html = build(cfg()).files["index.html"].decode()
    assert 'action="/api/public/waitlist" method="post"' in html  # same-origin, pinned
    assert 'name="website"' in html and 'tabindex="-1"' in html and 'name="email"' in html
    assert (
        "The waitlist opens soon" in build(cfg(links=OFF), links=OFF).files["index.html"].decode()
    )


def test_site4_assets_are_frozen_and_tampering_fails(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    for name in ("site-4.html.j2", "site-4.css"):
        data = (TEMPLATES_DIR / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == FROZEN_SHA256[name]
    load_assets("site-4")
    for name in ("site-4.html.j2", "site-4.css"):
        (tmp_path / name).write_bytes((TEMPLATES_DIR / name).read_bytes() + b"\n")
    for name in ("site.html.j2", "site-2.html.j2", "site-3.html.j2", "site.css", "site-3.css"):
        (tmp_path / name).write_bytes((TEMPLATES_DIR / name).read_bytes())
    monkeypatch.setattr(render_mod, "TEMPLATES_DIR", tmp_path)
    with pytest.raises(ReleaseConfigError):
        load_assets("site-4")
    with pytest.raises(ReleaseConfigError):
        build(cfg())


def test_manifest_hashes_match_files_and_tamper_is_detected() -> None:
    site = build(cfg())
    for name, meta in site.manifest["files"].items():
        assert hashlib.sha256(site.files[name]).hexdigest() == meta["sha256"]
    bad = dict(site.files)
    bad["styles.css"] = bad["styles.css"] + b"@import 'x';"
    with pytest.raises(ArtifactError):
        validate_artifacts(bad, PINNED_ON)


def test_site3_is_still_site3() -> None:
    """The default for new builds moved to site-4; an explicit site-3 build is byte-identical to
    its pre-site-4 form (golden hashes live in test_site3_pinning)."""
    c3 = default_render_config(ON, "site-3", business_name="Demo Co", price_guess=Decimal("1"))
    s3 = render_site(
        fixture_content(), business_name="Demo Co", host=HOST, price_guess=Decimal("1"), links=ON,
        template_version="site-3", render_config=copy.deepcopy(c3),
    )  # fmt: skip
    assert (
        s3.manifest["template_version"] == "site-3"
        and "dir-" not in s3.files["index.html"].decode()
    )


def test_header_navigation_chrome_is_excluded_from_evaluated_text() -> None:
    c = fixture_content()
    text = dict(extract_visible_text(build(cfg()).files["index.html"].decode()))
    assert text["header"] == "Demo Co"  # brand only: no nav labels, no duplicate header CTA
    assert c.hero.button_label not in text["header"]  # the duplicate header CTA is chrome
    for label in ("What you get", "How it works", "Questions"):
        assert label not in text["header"]
    # real content is untouched: section headings and bodies still reach the evaluator
    assert "What you get" in text["offer"] and "How it works" in text["how_it_works"]
    assert c.offer[0].title in text["offer"] and c.faq[0].question in text["faq"]
    assert c.hero.headline in text["hero"] and c.cta.headline in text["cta"]


def test_nav_chrome_marker_only_affects_marked_elements() -> None:
    html = (
        '<html><body><header><p>Brand</p><ul class="links nav-chrome"><li>Skip me</li></ul>'
        "<ul><li>Keep me</li></ul></header></body></html>"
    )
    assert dict(extract_visible_text(html))["header"] == "Brand\nKeep me"
