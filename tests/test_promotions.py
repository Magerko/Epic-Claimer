import asyncio
import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from services import epic_games_service as svc
from services.epic_games_service import CtaState, classify_cta

FIXTURE = Path(__file__).parent / "fixtures" / "free_games_promotions_2026-12-10.json"
NOW = datetime(2026, 12, 10, 18, 30, tzinfo=UTC)
SKULL_URL = "https://store.epicgames.com/en-US/p/skull-and-bones--deluxe-edition"


@pytest.fixture(scope="module")
def payload() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(svc, "PROMOTIONS_RETRY_DELAY", 0)


def wrap(*elements: dict) -> dict:
    return {"data": {"Catalog": {"searchStore": {"elements": list(elements)}}}}


def offer(pct, start="2026-12-10T16:00:00.000Z", end="2026-12-17T16:00:00.000Z") -> dict:
    return {
        "startDate": start,
        "endDate": end,
        "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": pct},
    }


def element(title="Game", *groups, **extra) -> dict:
    base = {
        "title": title,
        "id": "id-" + title,
        "namespace": "ns-" + title,
        "description": title,
        "offerType": "BASE_GAME",
        "productSlug": None,
        "urlSlug": "url-slug",
        "offerMappings": [],
        "catalogNs": {"mappings": []},
        "categories": [{"path": "games"}],
        "promotions": {
            "promotionalOffers": [{"promotionalOffers": list(g)} for g in groups],
            "upcomingPromotionalOffers": [],
        },
    }
    base.update(extra)
    return base


def run_get(handler, now=NOW):
    return asyncio.run(svc.get_promotions(transport=httpx.MockTransport(handler), now=now))


# --- real API payload from 2026-12-10 -------------------------------------------------


def test_fixture_yields_only_skull_and_bones(payload):
    games = svc.parse_promotions(payload, NOW)
    assert [(g.title, g.url) for g in games] == [("Skull and Bones Deluxe Edition", SKULL_URL)]


def test_fixture_mystery_game_2_not_listed_even_inside_its_upcoming_window(payload):
    inside_window = datetime(2026, 12, 17, 17, 0, tzinfo=UTC)
    titles = [g.title for g in svc.parse_promotions(payload, inside_window)]
    assert not any("Mystery Game 2" in t for t in titles)


def test_fixture_discounted_games_not_listed(payload):
    titles = {g.title for g in svc.parse_promotions(payload, NOW)}
    for discounted in ("Eternal Threads", "Ghostrunner 2", "LISA: The Definitive Edition"):
        assert discounted not in titles


def test_get_promotions_over_mock_http(payload):
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(200, json=payload)

    games = run_get(handler)
    assert [g.url for g in games] == [SKULL_URL]
    assert seen[0].url.params.get("locale") == "en-US"
    assert "local" not in seen[0].url.params


# --- date window ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "now, expected",
    [
        (datetime(2026, 12, 10, 15, 59, 59, tzinfo=UTC), False),
        (datetime(2026, 12, 10, 16, 0, 0, tzinfo=UTC), True),
        (datetime(2026, 12, 17, 15, 59, 59, tzinfo=UTC), True),
        (datetime(2026, 12, 17, 16, 0, 0, tzinfo=UTC), False),
    ],
)
def test_window_boundaries(now, expected):
    assert svc.is_free_now(element("G", [offer(0)]), now) is expected


def test_naive_now_is_treated_as_utc():
    assert svc.is_free_now(element("G", [offer(0)]), datetime(2026, 12, 10, 16, 0))


def test_offer_without_dates_is_not_current():
    broken = offer(0)
    del broken["endDate"]
    assert not svc.is_free_now(element("G", [broken]), NOW)


def test_any_group_counts():
    e = element("G", [offer(50)], [offer(0)])
    assert svc.is_free_now(e, NOW)


def test_expired_free_offer_ignored_when_other_group_is_paid():
    expired = offer(0, "2026-12-01T16:00:00.000Z", "2026-12-08T16:00:00.000Z")
    assert not svc.is_free_now(element("G", [expired], [offer(30)]), NOW)


def test_non_zero_discount_is_not_free():
    assert not svc.is_free_now(element("G", [offer(20)]), NOW)


def test_upcoming_offers_ignored():
    e = element("G")
    e["promotions"]["upcomingPromotionalOffers"] = [{"promotionalOffers": [offer(0)]}]
    assert not svc.is_free_now(e, NOW)


@pytest.mark.parametrize("promotions", [None, "x", {"promotionalOffers": None}, {}])
def test_missing_promotions(promotions):
    assert not svc.is_free_now(element("G", promotions=promotions), NOW)


# --- product URL ----------------------------------------------------------------------


def test_slug_priority_offer_mappings_first():
    e = element(
        "G",
        offerMappings=[{"pageSlug": "from-offer"}],
        catalogNs={"mappings": [{"pageSlug": "from-catalog"}]},
        productSlug="from-product",
        urlSlug="from-url",
    )
    assert svc.build_product_url(e) == "https://store.epicgames.com/en-US/p/from-offer"


def test_slug_priority_catalog_then_product_then_url():
    e = element(
        "G",
        catalogNs={"mappings": [{"pageSlug": "from-catalog"}]},
        productSlug="from-product",
        urlSlug="from-url",
    )
    assert svc.resolve_slug(e) == "from-catalog"
    e["catalogNs"] = {"mappings": []}
    assert svc.resolve_slug(e) == "from-product"
    e["productSlug"] = None
    assert svc.resolve_slug(e) == "from-url"
    e["urlSlug"] = None
    assert svc.resolve_slug(e) is None
    assert svc.build_product_url(e) is None


def test_product_slug_home_suffix_dropped():
    e = element("G", productSlug="thems-fightin-herds/home")
    assert svc.build_product_url(e) == "https://store.epicgames.com/en-US/p/thems-fightin-herds"


@pytest.mark.parametrize("product_slug", [[], "[]", "", "   ", {"a": 1}])
def test_unusable_product_slug_falls_back_to_url_slug(product_slug):
    e = element("G", productSlug=product_slug, urlSlug="fallback")
    assert svc.resolve_slug(e) == "fallback"


def test_product_slug_as_non_empty_list():
    assert svc.resolve_slug(element("G", productSlug=["listed/home"])) == "listed"


def test_bundle_by_offer_type():
    e = element("G", offerType="BUNDLE", offerMappings=[{"pageSlug": "pack"}])
    assert svc.build_product_url(e) == "https://store.epicgames.com/en-US/bundles/pack"


def test_bundle_by_category():
    e = element("G", offerMappings=[{"pageSlug": "pack"}], categories=[{"path": "bundles/games"}])
    assert svc.build_product_url(e) == "https://store.epicgames.com/en-US/bundles/pack"


def test_free_bundle_is_listed():
    e = element("Pack", [offer(0)], offerType="BUNDLE", productSlug="pack")
    games = svc.parse_promotions(wrap(e), NOW)
    assert [g.url for g in games] == ["https://store.epicgames.com/en-US/bundles/pack"]


def test_alternate_product_url():
    p = "https://store.epicgames.com/en-US/p/x"
    b = "https://store.epicgames.com/en-US/bundles/x"
    assert svc.alternate_product_url(p) == b
    assert svc.alternate_product_url(b) == p
    assert svc.alternate_product_url("https://store.epicgames.com/en-US/free-games") is None


# --- broken payloads and network ------------------------------------------------------


@pytest.mark.parametrize("data", [None, [], {}, {"data": None}, {"data": {"Catalog": {}}}, "x"])
def test_parse_bad_shapes(data):
    assert svc.parse_promotions(data, NOW) == []


def test_one_broken_element_does_not_hide_the_rest():
    good = element("Good", [offer(0)], productSlug="good")
    weird = element("Weird", [offer(0)], productSlug="weird")
    weird["promotions"]["promotionalOffers"][0]["promotionalOffers"].append("garbage")
    games = svc.parse_promotions(wrap("garbage", None, weird, good), NOW)
    assert [g.title for g in games] == ["Weird", "Good"]


def test_free_element_without_any_slug_is_skipped():
    e = element("NoSlug", [offer(0)], urlSlug=None)
    assert svc.parse_promotions(wrap(e), NOW) == []


def test_invalid_json_returns_empty_after_retries():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, text="<html>not json</html>")

    assert run_get(handler) == []
    assert len(calls) == svc.PROMOTIONS_ATTEMPTS == 3


def test_server_error_returns_empty_after_retries():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    assert run_get(handler) == []
    assert len(calls) == 3


def test_network_error_returns_empty_without_raising():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectError("boom", request=request)

    assert run_get(handler) == []
    assert len(calls) == 3


def test_recovers_on_second_attempt(payload):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=payload)

    assert [g.url for g in run_get(handler)] == [SKULL_URL]
    assert len(calls) == 2


def test_empty_elements_returns_empty():
    assert run_get(lambda r: httpx.Response(200, json=wrap())) == []


def test_unexpected_exception_is_swallowed(monkeypatch, payload):
    def explode(*_args, **_kwargs):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(svc, "parse_promotions", explode)
    assert run_get(lambda r: httpx.Response(200, json=payload)) == []


def test_promotions_cache_written(tmp_path, payload):
    run_get(lambda r: httpx.Response(200, json=payload))
    cached = json.loads((tmp_path / "promotions.json").read_text(encoding="utf-8"))
    assert cached == payload


def test_fixture_not_mutated(payload):
    before = copy.deepcopy(payload)
    svc.parse_promotions(payload, NOW)
    assert payload == before


# --- purchase button --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, state",
    [
        ("Get", CtaState.GET),
        ("  GET  ", CtaState.GET),
        ("Get Now", CtaState.GET),
        ("In Library", CtaState.OWNED),
        ("Owned", CtaState.OWNED),
        ("Manage", CtaState.OWNED),
        ("Coming Soon", CtaState.COMING_SOON),
        ("Unavailable", CtaState.UNAVAILABLE),
        ("Not Available In Your Region", CtaState.UNAVAILABLE),
        ("Requires Base Game", CtaState.REQUIRES_BASE_GAME),
        ("Buy Now", CtaState.PAID),
        ("Pre-Purchase", CtaState.PAID),
        ("Add To Cart", CtaState.PAID),
        ("$19.99", CtaState.PAID),
        ("", CtaState.MISSING),
        (None, CtaState.MISSING),
        ("Wishlist", CtaState.UNKNOWN),
        ("Get Base Game", CtaState.UNKNOWN),
    ],
)
def test_classify_cta(text, state):
    assert classify_cta(text) is state


# --- free-games page fallback -----------------------------------------------------------


def test_title_from_card():
    url = "https://store.epicgames.com/en-US/p/skull-and-bones--deluxe-edition"
    text = "Free Now\nSkull and Bones Deluxe Edition\nFree Now - Dec 17 at 04:00 PM"
    assert svc.title_from_card(text, url) == "Skull and Bones Deluxe Edition"
    assert svc.title_from_card("Free Now", url) == "skull-and-bones--deluxe-edition"


def test_dedupe_keeps_order():
    a = svc.PromotionGame(title="A", url="u1")
    b = svc.PromotionGame(title="B", url="u2")
    assert [p.title for p in svc._dedupe([a, b, a])] == ["A", "B"]
