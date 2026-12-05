"""Phase B: frozen assets, per-version templates/CSS, strict site-3 pins, golden hashes.
Pure: no DB, no network, no model calls."""

import copy
import hashlib
import json
import shutil
from decimal import Decimal

import pytest

from app.deploy import render as render_mod
from app.deploy.render import (
    FROZEN_SHA256,
    TEMPLATE_ASSETS,
    TEMPLATES_DIR,
    ReleaseConfigError,
    inherited_render,
    release_price,
    render_site,
    require_pinned,
)
from app.deploy.site_model import (
    SiteConfigError,
    SiteLinks,
    canonical_price,
    content_hash,
    default_render_config,
    normalize_render_config,
)
from app.llm.schemas import WebsiteContent
from tests.deploy.helpers import content, fixture_content, max_content

ON = SiteLinks("https://noventras.biz/api/public/waitlist", "abuse@example.in")
OFF = SiteLinks()
LEGACY_ON = SiteLinks("https://app.example.in/api/public/waitlist", "abuse@example.in")
HOST = "localloop.example.in"

# Captured from the committed Phase A code (HEAD b04fff8) BEFORE Phase B; they must never change.
GOLDEN_ARTIFACT = {
    ("site-1", "on"): "423052c1570fda1e32952557b94aac9d8182eab82feac974c2b71f50f8e277ed",
    ("site-1", "off"): "92b50f04e911dc43e455d7a1a99619e6baa676615bd4d592d2e5579090555d08",
    ("site-2", "on"): "8e6cb5de7488eeb2c7a80c2bb4623d0d6cf53ae78b358f5b1edd8b403dce7620",
    ("site-2", "off"): "fdc22d27eb75c46901e37bae70c6fbefc2ac81e0c5077af5d9a0e471eddf80d6",
}
GOLDEN_SITE3 = {  # (links, price) -> artifact hash; pins: LocalLoop, abuse@example.in
    ("on", "1299"): "b1790060d8a9e850a008f1560e5d93e3de394db0336c66fcee46898e3f7fb060",
    ("on", None): "6feeedc3fd648cc126c051e9dfbde782a6162fe902417d1844fbdd5aa643a820",
    ("off", "1299"): "acdd2242ef347695c36fc7b69cad08cf88cfdcfe9736c0706f41b7a171e4b97e",
    ("off", None): "fe45bfb68e8747c63770dcbc055f0ce8f4228d2f3f0f61154d1a79138cf2272c",
}
GOLDEN_SITE3_CONTENT_HASH = "e2be9af53f24d2193e499ba59c614dac55ee17269877433eed5a2e11d450eee3"
GOLDEN_SITE2_MAX_NONE = "7575dc191870959eaf7694f79bec97ef2685e08df9a4e4b03ae68a8e7d0e8e7a"
GOLDEN_CONTENT_HASH = {  # fixtures/llm/content.json under each template version
    "site-1": "c0a8769316ac179db47ef2691d0e38e4d69ffd55ee5c9ba0463dd2d49fe98842",
    "site-2": "c63a552253526a71b1e64be820c9438137b0c3b6e43d05177f3bb038146d110d",
}
GOLDEN_SITE2_MAX_CONTENT_HASH = "93c22c0fa65217ad744a92c29a400d3e0c565d1983c56367c06040f1dc96f9a6"

PIN3 = {
    "waitlist": True,
    "abuse_email": "abuse@example.in",
    "business_name": "LocalLoop",
    "price_guess": "1299.00",
}


def build(version: str, links: SiteLinks, *, config=None, name="LocalLoop", price="1299", c=None):  # noqa: ANN001, ANN201
    return render_site(
        c or fixture_content(),
        business_name=name,
        host=HOST,
        price_guess=None if price is None else Decimal(price),
        links=links,
        template_version=version,
        render_config=config,
    )


def site1(links: SiteLinks):  # noqa: ANN201
    return render_site(
        fixture_content(),
        business_name="LocalLoop",
        host=HOST,
        price_guess=Decimal("1299"),
        links=links,
    )


def sha(path) -> str:  # noqa: ANN001
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- A: frozen assets -------------------------------------------------------------------------


def test_frozen_assets_match_their_recorded_hashes() -> None:
    assert set(FROZEN_SHA256) == {
        "site.html.j2",
        "site-2.html.j2",
        "site.css",
        "site-3.html.j2",
        "site-3.css",
        "site-4.html.j2",  # site-4 added; the site-1/2/3 entries above are unchanged
        "site-4.css",
    }
    assert FROZEN_SHA256["site-3.html.j2"] == (
        "5fe2cd46dde6d5bf3f66102ffd0adae807088012128662c60a363ffd983d45f4"
    )
    assert FROZEN_SHA256["site-3.css"] == (
        "7401d7c1fd8d0be591442525f666099098f2a00be2209445f6ce24f1c822a598"
    )
    for name, expected in FROZEN_SHA256.items():
        assert sha(TEMPLATES_DIR / name) == expected, f"{name} was edited: add a new version"


@pytest.fixture
def scratch_templates(tmp_path, monkeypatch):  # noqa: ANN001, ANN201
    """A private copy of the templates directory that tests may modify."""
    target = tmp_path / "templates"
    shutil.copytree(TEMPLATES_DIR, target, ignore=shutil.ignore_patterns("v2"))
    monkeypatch.setattr(render_mod, "TEMPLATES_DIR", target)
    render_mod._env.cache_clear()
    yield target
    render_mod._env.cache_clear()


@pytest.mark.parametrize(
    "asset", ["site.css", "site.html.j2", "site-2.html.j2", "site-3.html.j2", "site-3.css"]
)
def test_editing_a_frozen_asset_fails_clearly_for_its_versions(scratch_templates, asset) -> None:  # noqa: ANN001
    path = scratch_templates / asset
    path.write_bytes(path.read_bytes() + b"\n")  # a one-byte edit
    users = [v for v, (html, css) in TEMPLATE_ASSETS.items() if asset in (html, css)]
    assert users  # the asset belongs to at least one frozen version
    for version in users:
        config = (
            None
            if version == "site-1"
            else default_render_config(ON, version, business_name="LocalLoop", price_guess=None)
        )
        with pytest.raises(ReleaseConfigError, match="frozen template asset"):
            build(version, ON, config=config)


def test_unmodified_frozen_assets_render_from_the_scratch_copy(scratch_templates) -> None:  # noqa: ANN001
    assert site1(LEGACY_ON).artifact_hash == GOLDEN_ARTIFACT[("site-1", "on")]


# --- B: per-version assets and byte-identical legacy output -----------------------------------


@pytest.mark.parametrize("key", [("site-1", "on"), ("site-1", "off")])
def test_site1_golden_hashes(key) -> None:  # noqa: ANN001
    assert site1(LEGACY_ON if key[1] == "on" else OFF).artifact_hash == GOLDEN_ARTIFACT[key]


@pytest.mark.parametrize("key", [("site-2", "on"), ("site-2", "off")])
def test_site2_golden_hashes_and_content_hash(key) -> None:  # noqa: ANN001
    site = build("site-2", ON if key[1] == "on" else OFF)
    assert site.artifact_hash == GOLDEN_ARTIFACT[key]
    assert site.content_hash == GOLDEN_CONTENT_HASH["site-2"]


def test_site2_golden_with_maximum_content_and_no_price() -> None:
    site = build("site-2", OFF, price=None, c=content(max_content()))
    assert site.artifact_hash == GOLDEN_SITE2_MAX_NONE
    assert site.content_hash == GOLDEN_SITE2_MAX_CONTENT_HASH


def test_each_version_names_its_own_assets() -> None:
    assert TEMPLATE_ASSETS["site-1"] == ("site.html.j2", "site.css")
    assert TEMPLATE_ASSETS["site-2"] == ("site-2.html.j2", "site.css")
    assert TEMPLATE_ASSETS["site-3"] == ("site-3.html.j2", "site-3.css")
    assert (TEMPLATES_DIR / "site-3.html.j2").is_file() and (TEMPLATES_DIR / "site-3.css").is_file()


def test_site3_assets_start_as_byte_copies_of_site2() -> None:
    assert (TEMPLATES_DIR / "site-3.html.j2").read_bytes() == (
        TEMPLATES_DIR / "site-2.html.j2"
    ).read_bytes()
    assert (TEMPLATES_DIR / "site-3.css").read_bytes() == (TEMPLATES_DIR / "site.css").read_bytes()
    s2 = build("site-2", ON)
    s3 = build("site-3", ON, config=PIN3 | {"abuse_email": "abuse@example.in"})
    assert s3.files["index.html"] == s2.files["index.html"]
    assert s3.files["styles.css"] == s2.files["styles.css"]
    assert s3.manifest["template_version"] == "site-3" and s3.manifest["render_config"] == PIN3


@pytest.mark.parametrize("links_key", ["on", "off"])
@pytest.mark.parametrize("price", ["1299", None])
def test_site3_golden_hashes(links_key, price) -> None:  # noqa: ANN001
    links = ON if links_key == "on" else OFF
    cfg = default_render_config(
        links,
        "site-3",
        business_name="LocalLoop",
        price_guess=None if price is None else Decimal(price),
    )
    site = build("site-3", links, config=cfg, price=price)
    assert site.artifact_hash == GOLDEN_SITE3[(links_key, price)]
    assert site.content_hash == GOLDEN_SITE3_CONTENT_HASH


def test_a_future_version_can_use_separate_assets_without_touching_frozen_ones(
    scratch_templates,
    monkeypatch,  # noqa: ANN001
) -> None:
    """A hypothetical site-5 with its own html and css leaves site-1/2/3 byte-identical."""

    def all_three():  # noqa: ANN202
        return {
            v: build(
                v,
                ON,
                config=None
                if v == "site-1"
                else default_render_config(
                    ON, v, business_name="LocalLoop", price_guess=Decimal("1299")
                ),
            ).artifact_hash
            for v in ("site-1", "site-2", "site-3")
        }

    def load_site5_ok() -> bool:
        site = build("site-5", ON)  # unpinned, unfrozen assets
        return b"site-5 only" in site.files["styles.css"] and b"Jump" in site.files["index.html"]

    before = all_three()
    (scratch_templates / "site-5.css").write_bytes(b"/* site-5 only */\nbody { margin: 0; }\n")
    (scratch_templates / "site-5.html.j2").write_bytes(
        (scratch_templates / "site-3.html.j2").read_bytes().replace(b"Skip to content", b"Jump")
    )
    monkeypatch.setitem(TEMPLATE_ASSETS, "site-5", ("site-5.html.j2", "site-5.css"))
    monkeypatch.setitem(render_mod.HTML_TEMPLATES, "site-5", "site-5.html.j2")
    monkeypatch.setattr(
        render_mod, "SUPPORTED_TEMPLATES", (*render_mod.SUPPORTED_TEMPLATES, "site-5")
    )
    html_name, css = render_mod.load_assets("site-5")  # unfrozen: no hash guard
    assert html_name == "site-5.html.j2" and b"site-5 only" in css
    assert load_site5_ok()
    assert all_three() == before


# --- C: site-3 pins ---------------------------------------------------------------------------


def test_site3_rerender_ignores_live_name_and_price() -> None:
    first = build("site-3", ON, config=PIN3)
    drifted = build("site-3", OFF, config=PIN3, name="Totally Other Name", price="1")
    gone = build("site-3", OFF, config=PIN3, name="Other", price=None)
    assert drifted.artifact_hash == first.artifact_hash == gone.artifact_hash
    html = first.files["index.html"].decode()
    assert "LocalLoop" in html and "₹1,299" in html and "Other" not in html


def test_site3_pin_values_drive_the_page() -> None:
    free = build("site-3", OFF, config=PIN3 | {"price_guess": "0.00", "waitlist": False})
    html = free.files["index.html"].decode()
    assert "Free" in html and "<form" not in html
    none = build("site-3", OFF, config=PIN3 | {"price_guess": None}, price="999")
    assert "Pricing will be shared before launch." in none.files["index.html"].decode()
    named = build("site-3", OFF, config=PIN3 | {"business_name": "Pinned Name"}, name="Live")
    assert "Pinned Name" in named.files["index.html"].decode()


def test_site3_requires_an_explicit_render_config() -> None:
    with pytest.raises(ReleaseConfigError, match="explicit render_config"):
        build("site-3", ON)  # never defaulted from live data


def test_legacy_versions_keep_their_unpinned_live_inputs() -> None:
    """site-1/site-2 still read name/price live: drift changes the bytes (so restores and Arena
    re-renders fail closed on the artifact hash instead of silently differing)."""
    for version in ("site-1", "site-2"):
        base = build(version, ON)
        assert build(version, ON, price="999").artifact_hash != base.artifact_hash
        assert build(version, ON, name="Other").artifact_hash != base.artifact_hash


def manifest3(**changes):  # noqa: ANN003, ANN201
    cfg = copy.deepcopy(PIN3)
    for key, value in changes.items():
        if value is _DROP:
            cfg.pop(key)
        else:
            cfg[key] = value
    return {"template_version": "site-3", "render_config": cfg}


_DROP = object()

BAD3 = {
    "no_render_config": {"template_version": "site-3"},
    "render_config_list": {"template_version": "site-3", "render_config": []},
    "missing_waitlist": manifest3(waitlist=_DROP),
    "missing_abuse": manifest3(abuse_email=_DROP),
    "missing_name": manifest3(business_name=_DROP),
    "missing_price": manifest3(price_guess=_DROP),
    "extra_key": manifest3(host="x.example.in"),
    "waitlist_string": manifest3(waitlist="yes"),
    "waitlist_int": manifest3(waitlist=1),
    "waitlist_none": manifest3(waitlist=None),
    "abuse_invalid": manifest3(abuse_email="not an email"),
    "abuse_int": manifest3(abuse_email=5),
    "name_none": manifest3(business_name=None),
    "name_int": manifest3(business_name=7),
    "name_empty": manifest3(business_name=""),
    "name_whitespace": manifest3(business_name=" LocalLoop"),
    "name_too_long": manifest3(business_name="x" * 64),
    "name_markup": manifest3(business_name="<b>Loop</b>"),
    "price_int": manifest3(price_guess=1299),
    "price_float": manifest3(price_guess=1299.0),
    "price_no_decimals": manifest3(price_guess="1299"),
    "price_one_decimal": manifest3(price_guess="1299.5"),
    "price_three_decimals": manifest3(price_guess="1299.000"),
    "price_negative": manifest3(price_guess="-1.00"),
    "price_padded": manifest3(price_guess=" 1299.00"),
    "price_exponent": manifest3(price_guess="1e3"),
    "price_empty": manifest3(price_guess=""),
}


@pytest.mark.parametrize("manifest", BAD3.values(), ids=BAD3.keys())
def test_invalid_site3_manifests_fail_closed(manifest) -> None:  # noqa: ANN001
    with pytest.raises(ReleaseConfigError):
        require_pinned(manifest)
    with pytest.raises(ReleaseConfigError):
        inherited_render(manifest, ON, has_parent=True)
    with pytest.raises(SiteConfigError):
        normalize_render_config(manifest.get("render_config") or {}, "site-3")


def test_valid_site3_manifests_including_null_price_and_free() -> None:
    assert require_pinned(manifest3()) == ("site-3", PIN3)
    assert require_pinned(manifest3(price_guess=None))[1]["price_guess"] is None
    assert require_pinned(manifest3(price_guess="0.00"))[1]["price_guess"] == "0.00"
    assert require_pinned(manifest3(abuse_email=None, waitlist=False))[0] == "site-3"
    # site-1 and site-2 manifests keep their existing, looser schemas
    assert require_pinned({"template_version": "site-1"}) == ("site-1", None)
    assert require_pinned(
        {"template_version": "site-2", "render_config": {"waitlist": True, "abuse_email": None}}
    ) == ("site-2", {"waitlist": True, "abuse_email": None})


def test_canonical_price() -> None:
    assert canonical_price(None) is None
    assert canonical_price(Decimal("149")) == "149.00"
    assert canonical_price(Decimal("0")) == "0.00"
    assert canonical_price(Decimal("1299.5")) == "1299.50"
    assert canonical_price(Decimal("99999999999.99")) == "99999999999.99"
    with pytest.raises(ValueError):
        canonical_price(Decimal("-1"))


def test_inheritance_for_site3_passes_the_parent_pins_exactly() -> None:
    parent = build("site-3", ON, config=PIN3).manifest
    version, cfg = inherited_render(
        parent, OFF, has_parent=True, business_name="Live Name", price_guess=Decimal("5")
    )
    assert (version, cfg) == ("site-3", PIN3)  # the live name/price arguments are not consulted


def test_parentless_site3_pins_need_a_name_and_validate_it() -> None:
    with pytest.raises(SiteConfigError):
        inherited_render(None, ON, has_parent=False)
    with pytest.raises(ValueError):
        inherited_render(None, ON, has_parent=False, business_name="<a href=x>")


def test_release_price_uses_the_pin_for_site3_and_the_fallback_otherwise() -> None:
    live = Decimal("7")
    assert release_price(manifest3(), live) == Decimal("1299.00")
    assert release_price(manifest3(price_guess=None), live) is None
    assert release_price(site1(ON).manifest, live) == live
    assert release_price(build("site-2", ON).manifest, live) == live
    assert release_price(None, live) == live
    with pytest.raises(ReleaseConfigError):
        release_price(manifest3(price_guess=12), live)


# --- schema / content-hash guard --------------------------------------------------------------


def test_stored_content_round_trips_to_the_same_content_hash() -> None:
    for raw in (
        json.loads((TEMPLATES_DIR.parents[3] / "fixtures/llm/content.json").read_text()),
        max_content(),
    ):
        model = WebsiteContent.model_validate(raw)
        again = WebsiteContent.model_validate(model.model_dump(mode="json"))
        for version in ("site-1", "site-2", "site-3"):
            assert content_hash(model, version) == content_hash(again, version)
    fixture = fixture_content()
    assert content_hash(fixture, "site-1") == GOLDEN_CONTENT_HASH["site-1"]
    assert content_hash(fixture, "site-2") == GOLDEN_CONTENT_HASH["site-2"]
    assert content_hash(content(max_content()), "site-2") == GOLDEN_SITE2_MAX_CONTENT_HASH
