"""State parsing against markup saved from the live claim of 2026-12-10 (no browser)."""

from html.parser import HTMLParser
from pathlib import Path

import pytest

from services import epic_games_service as svc
from services.epic_games_service import CtaState, classify_cta

PAGES = Path(__file__).parent / "fixtures" / "epic_pages"


class _Collector(HTMLParser):
    """Visible text plus every button with its attributes and label."""

    def __init__(self):
        super().__init__()
        self.text: list[str] = []
        self.buttons: list[tuple[dict, str]] = []
        self._button: tuple[dict, list[str]] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "button":
            self._button = (dict(attrs), [])

    def handle_endtag(self, tag):
        if tag == "button" and self._button:
            attrs, parts = self._button
            self.buttons.append((attrs, " ".join("".join(parts).split())))
            self._button = None

    def handle_data(self, data):
        self.text.append(data)
        if self._button:
            self._button[1].append(data)


def parse(name: str) -> _Collector:
    collector = _Collector()
    collector.feed((PAGES / name).read_text(encoding="utf-8"))
    return collector


def page_text(name: str) -> str:
    return " ".join(" ".join(parse(name).text).split())


def cta_text(name: str) -> str | None:
    for attrs, label in parse(name).buttons:
        cls = attrs.get("class") or ""
        if attrs.get("data-testid") == "purchase-cta-button" or "_sidebarBuyButton_" in cls:
            return label
    return None


@pytest.mark.parametrize(
    "name, state",
    [
        ("product_sidebar_get.html", CtaState.GET),
        ("product_sidebar_owned.html", CtaState.OWNED),
    ],
)
def test_sidebar_button_state(name, state):
    text = cta_text(name)
    assert classify_cta(text) is state
    assert svc.CTA_FALLBACK_TEXT.match(text)


def test_sidebar_has_no_legacy_testid():
    attrs = [a for a, _ in parse("product_sidebar_get.html").buttons]
    assert not any(a.get("data-testid") == "purchase-cta-button" for a in attrs)


def test_other_sidebar_buttons_are_not_mistaken_for_the_cta():
    labels = [label for _, label in parse("product_sidebar_get.html").buttons]
    assert labels.count("Get") == 1
    assert not any(svc.CTA_FALLBACK_TEXT.match(label) for label in labels if label != "Get")


def test_checkout_confirm_button():
    labels = [label for _, label in parse("checkout_free.html").buttons]
    assert "Add to library" in labels
    assert "Place Order" not in labels


def test_checkout_is_not_success_or_error():
    text = page_text("checkout_free.html")
    assert not svc.SUCCESS_TEXT.search(text)
    assert not svc.REGION_BLOCK_TEXT.search(text)
    assert not svc.CHECKOUT_ERROR_TEXT.search(text)


def test_device_dialog_offers_continue():
    labels = [label for _, label in parse("dialog_device_not_supported.html").buttons]
    assert labels == ["Cancel", "Continue"]
    assert not svc.SUCCESS_TEXT.search(page_text("dialog_device_not_supported.html"))


def test_post_order_prompt_counts_as_success():
    assert svc.SUCCESS_TEXT.search(page_text("dialog_after_order.html"))


@pytest.mark.parametrize("name", ["product_sidebar_get.html", "product_sidebar_owned.html"])
def test_product_page_is_not_a_success_marker(name):
    assert not svc.SUCCESS_TEXT.search(page_text(name))


@pytest.mark.parametrize(
    "message",
    [
        "This product isn’t available in your region",
        "This product is unavailable in your region",
    ],
)
def test_region_block_wording(message):
    assert svc.REGION_BLOCK_TEXT.search(message)


@pytest.mark.parametrize(
    "message",
    [
        "An error occurred during checkout. Please try again later.",
        "We couldn't confirm your purchase. Check your library before trying again.",
        "Your account is unable to download any more free games at this time",
    ],
)
def test_checkout_error_wording(message):
    assert svc.CHECKOUT_ERROR_TEXT.search(message)


@pytest.mark.parametrize(
    "label, state",
    [
        ("Add to Library", CtaState.GET),
        ("View in Library", CtaState.OWNED),
        ("Pre-register", CtaState.COMING_SOON),
        ("Subscribe", CtaState.PAID),
        ("View in Cart", CtaState.PAID),
    ],
)
def test_store_string_table_labels(label, state):
    assert classify_cta(label) is state
