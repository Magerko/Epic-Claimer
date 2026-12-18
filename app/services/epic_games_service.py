"""Epic store automation: discover the current free games and claim them."""

import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from datetime import UTC, datetime
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urljoin, urlsplit

import httpx
from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger
from playwright.async_api import Locator, Page, Response
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from models import ClaimResult, ClaimStatus, PromotionGame
from settings import RUNTIME_DIR, SCREENSHOTS_DIR, settings
from utils import mask_email, redact, register_secret

URL_STORE = "https://store.epicgames.com"
URL_CLAIM = f"{URL_STORE}/en-US/free-games"
URL_PROMOTIONS = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
URL_PRODUCT_PAGE = f"{URL_STORE}/en-US/p/"
URL_PRODUCT_BUNDLES = f"{URL_STORE}/en-US/bundles/"

PROMOTIONS_PARAMS = {"locale": "en-US"}
PROMOTIONS_TIMEOUT = 20.0
PROMOTIONS_ATTEMPTS = 3
PROMOTIONS_RETRY_DELAY = 2.0

# Two page templates live side by side (checked 2026-12-10): /bundles/ pages still carry the
# data-testid, the redesigned /p/ pages only have a CSS-module class on the sidebar button.
CTA_SELECTOR = "button[data-testid='purchase-cta-button'], button[class*='_sidebarBuyButton_']"
CTA_FALLBACK_CONTAINER = "[class*='_sidebar_'] button"
# Labels from the store's own string table (epic.purchase.action.*), 2026-12-10.
CTA_FALLBACK_TEXT = re.compile(
    r"^\s*(get|add to library|in library|view in library|owned|buy now|coming soon|"
    r"pre-purchase|pre-register|requires base game|unavailable|subscribe)\s*$",
    re.IGNORECASE,
)
CTA_TIMEOUT = 30.0
CHECKOUT_READY_TIMEOUT = 60.0
ORDER_RESULT_TIMEOUT = 60.0
# Failed rounds in a row. Epic can ask once after "Get" and again after the order (Actions,
# 2026-12-17: the third round after Get was solved, and the one after the order was never
# tried because three rounds were already spent), so a solved round starts the count over.
CAPTCHA_MAX_ROUNDS = 3
CAPTCHA_ROUND_CEILING = 6
CAPTCHA_BUDGET_SLACK = 10.0
VERIFY_ATTEMPTS_AFTER_SUCCESS = 3
VERIFY_RETRY_DELAY = 5.0
POLL_INTERVAL = 1.0
# Seconds of the account's TASK_TIMEOUT_SECONDS a second attempt at a game needs to be worth
# starting (a claim through three captcha rounds takes about three minutes), and the part
# kept back for the report.
RETRY_MIN_SECONDS = 180.0
RETRY_MARGIN = 20.0
MAX_RELOGINS = 1
CLOUDFLARE_WAIT = 15.0

NO_CONFIRM_DETAIL = "Не появилась кнопка подтверждения заказа"
NO_RESULT_DETAIL = "Epic не подтвердил заказ"
CAPTCHA_DETAIL = "Не удалось пройти капчу"
CLOUDFLARE_DETAIL = (
    "Epic показал проверку Cloudflare («Verify you are human») — страница игры не открылась"
)
GUEST_DETAIL = "Вход не удержался: магазин снова показывает гостя"
RELOGIN_FAILED_DETAIL = "Магазин показывает гостя, а повторный вход не удался: {}"
RETRY_FAILED_NOTE = " (повторная попытка в этом прогоне тоже не удалась)"
RETRY_CUT_NOTE = " (на повторную попытку не хватило времени TASK_TIMEOUT_SECONDS)"
NOT_REACHED_DETAIL = "Не обработана: закончилось время на аккаунт (TASK_TIMEOUT_SECONDS)"
CLAIMED_DETAIL = "Добавлена в библиотеку"

# Copied from vogler/free-games-claimer: the store sets this cookie once the age gate is passed.
AGE_GATE_COOKIE = {
    "name": "HasAcceptedAgeGates",
    "value": "USK:9007199254740991,general:18,EPIC SUGGESTED RATING:18",
    "domain": "store.epicgames.com",
    "path": "/",
}

# Wording from the checkout's own string table (store.epicgames.com/checkout, 2026-12-10);
# "Thanks for your order!" is the older wording used by vogler/free-games-claimer.
# On 2026-12-10 the checkout closed silently and the store opened "Final Step: Is Epic Games
# Launcher installed?"; the sidebar button flipped to "In Library" at the same moment.
SUCCESS_TEXT = re.compile(
    r"thanks for your (order|purchase)|your order is confirmed|it.s all yours|payment complete"
    r"|is epic games launcher installed",
    re.IGNORECASE,
)
REGION_BLOCK_TEXT = re.compile(
    r"(unavailable|isn.t available|not available) in your region", re.IGNORECASE
)
CHECKOUT_ERROR_TEXT = re.compile(
    r"unable to download any more free games|you must complete the captcha"
    r"|an error occurred during checkout|we couldn.t confirm your purchase",
    re.IGNORECASE,
)
SEL_ORDER_SUCCESS = f"text=/{SUCCESS_TEXT.pattern}/i"
SEL_REGION_BLOCK = f"text=/{REGION_BLOCK_TEXT.pattern}/i"
SEL_PAYMENT_ERROR = ".payment__errors, [id^='talon_error_container']"
SEL_CHECKOUT_ERROR_TEXT = f"text=/{CHECKOUT_ERROR_TEXT.pattern}/i"
SEL_PARENTAL_PIN = ".payment-pin-code"
SEL_LICENSE_AGREE = "label[for='agree'], input#agree"
SEL_LICENSE_ACCEPT = "button:text-is('Accept'), button:has(span:text-is('Accept'))"
SEL_EU_CONSENT = "button:has-text('I Accept'), button:has-text('I Agree')"
# "Add to library" is the free checkout's confirm button; the product CTA can carry the same
# label, so I exclude it here.
SEL_PLACE_ORDER = (
    "button:has-text('Place Order'):not(:has(.payment-loading--loading)), "
    "button:has-text('Add to library'):not([class*='_sidebarBuyButton_'])"
    ":not([data-testid='purchase-cta-button'])"
)
SEL_YES_BUY_NOW = "button:has-text('Yes, buy now')"
SEL_CONTINUE = "button:has-text('Continue')"
SEL_AGE_SELECT = "[data-testid='AgeSelect']"
SEL_AGE_COMBO = "[role=combobox][aria-label='{}']"
# :text-is() only looks at an element's own text nodes and Epic wraps labels in <span>,
# so I match on the span or use substring :has-text().
SEL_NOT_FOUND = "h1:has-text('Page Not Found')"
AGE_GATE_DATE = (("Month", "01"), ("Day", "01"), ("Year", "1990"))
AGE_GATE_SETTLE_MS = 3000
SEL_FREE_NOW_CARD = 'a:has(span:text-is("Free Now"))'
# Cloudflare's "One more step" page that Epic puts in front of a product page for datacenter
# addresses (Actions, 2026-12-16): HTTP 403, a Turnstile checkbox, no store markup at all.
SEL_CLOUDFLARE = (
    ".cf_challenge_container, input[name='cf-turnstile-response'], "
    "iframe[src*='challenges.cloudflare.com']"
)
SEL_TURNSTILE_INPUT = "input[name='cf-turnstile-response']"

_SLUG_RE = re.compile(r"[\w.~-]+(?:/[\w.~-]+)*")


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def is_free_now(element: dict, now: datetime) -> bool:
    """True if any active promotional offer makes the item free right now."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    promotions = element.get("promotions")
    if not isinstance(promotions, dict):
        return False
    for group in promotions.get("promotionalOffers") or []:
        if not isinstance(group, dict):
            continue
        for offer in group.get("promotionalOffers") or []:
            if not isinstance(offer, dict):
                continue
            setting = offer.get("discountSetting")
            if not isinstance(setting, dict):
                continue
            percentage = setting.get("discountPercentage")
            if isinstance(percentage, bool) or not isinstance(percentage, (int, float)):
                continue
            if percentage != 0:
                continue
            start, end = _parse_ts(offer.get("startDate")), _parse_ts(offer.get("endDate"))
            if start and end and start <= now < end:
                return True
    return False


def _clean_slug(value: Any) -> str | None:
    if isinstance(value, list):
        return next((s for s in map(_clean_slug, value) if s), None)
    if not isinstance(value, str):
        return None
    slug = value.strip().strip("/")
    slug = slug.removesuffix("/home")
    return slug if slug and _SLUG_RE.fullmatch(slug) else None


def _first_page_slug(mappings: Any) -> str | None:
    if not isinstance(mappings, list):
        return None
    for mapping in mappings:
        if isinstance(mapping, dict):
            slug = _clean_slug(mapping.get("pageSlug"))
            if slug:
                return slug
    return None


def resolve_slug(element: dict) -> str | None:
    catalog_ns = element.get("catalogNs")
    candidates = (
        _first_page_slug(element.get("offerMappings")),
        _first_page_slug(catalog_ns.get("mappings") if isinstance(catalog_ns, dict) else None),
        _clean_slug(element.get("productSlug")),
        _clean_slug(element.get("urlSlug")),
    )
    return next((s for s in candidates if s), None)


def is_bundle(element: dict) -> bool:
    if element.get("offerType") == "BUNDLE":
        return True
    for category in element.get("categories") or []:
        path = category.get("path") if isinstance(category, dict) else None
        if isinstance(path, str) and (path == "bundles" or path.startswith("bundles/")):
            return True
    return False


def build_product_url(element: dict) -> str | None:
    slug = resolve_slug(element)
    if not slug:
        return None
    base = URL_PRODUCT_BUNDLES if is_bundle(element) else URL_PRODUCT_PAGE
    return f"{base}{slug}"


def alternate_product_url(url: str) -> str | None:
    """The same slug under the other page kind (/p/ <-> /bundles/)."""
    if "/p/" in url:
        return url.replace("/p/", "/bundles/", 1)
    if "/bundles/" in url:
        return url.replace("/bundles/", "/p/", 1)
    return None


def parse_promotions(data: Any, now: datetime | None = None) -> list[PromotionGame]:
    now = now or datetime.now(UTC)
    try:
        elements = data["data"]["Catalog"]["searchStore"]["elements"]
    except (KeyError, TypeError, IndexError):
        logger.warning("Unexpected promotions payload shape")
        return []
    if not isinstance(elements, list):
        logger.warning("Unexpected promotions payload shape")
        return []

    promotions: list[PromotionGame] = []
    for element in elements:
        if not isinstance(element, dict):
            continue
        try:
            if not is_free_now(element, now):
                continue
            title = element.get("title") if isinstance(element.get("title"), str) else ""
            url = build_product_url(element)
            if not url:
                logger.warning(f"Free promotion without a usable page slug: {title!r}")
                continue
            promotions.append(
                PromotionGame(
                    title=title or url.rsplit("/", 1)[-1],
                    url=url,
                    id=str(element.get("id") or ""),
                    namespace=str(element.get("namespace") or ""),
                    description=str(element.get("description") or ""),
                    offerType=str(element.get("offerType") or ""),
                )
            )
            logger.info(f"Free now: {promotions[-1].title} - {url}")
        except Exception as err:
            logger.warning(f"Skipping malformed promotion element: {err!r}")
    return promotions


async def _fetch_promotions_json(transport: httpx.AsyncBaseTransport | None) -> Any | None:
    async with httpx.AsyncClient(
        timeout=PROMOTIONS_TIMEOUT, transport=transport, follow_redirects=True
    ) as client:
        for attempt in range(1, PROMOTIONS_ATTEMPTS + 1):
            try:
                resp = await client.get(URL_PROMOTIONS, params=PROMOTIONS_PARAMS)
                resp.raise_for_status()
                return resp.json()
            except (httpx.HTTPError, ValueError) as err:
                logger.warning(
                    f"Promotions request failed ({attempt}/{PROMOTIONS_ATTEMPTS}): {err!r}"
                )
            if attempt < PROMOTIONS_ATTEMPTS:
                await asyncio.sleep(PROMOTIONS_RETRY_DELAY * attempt)
    return None


async def get_promotions(
    *, transport: httpx.AsyncBaseTransport | None = None, now: datetime | None = None
) -> list[PromotionGame]:
    """Return the games that are free to claim right now. Never raises."""
    try:
        data = await _fetch_promotions_json(transport)
        if data is None:
            logger.error("Failed to get promotions from the Epic API")
            return []

        with suppress(Exception):
            cache = RUNTIME_DIR.joinpath("promotions.json")
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

        return parse_promotions(data, now)
    except Exception as err:
        logger.exception(f"Failed to get promotions: {err!r}")
        return []


def title_from_card(text: str, url: str) -> str:
    noise = {"free now", "free", "mystery game"}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.lower() in noise or line.lower().startswith("free "):
            continue
        return line
    return url.rstrip("/").rsplit("/", 1)[-1]


def _dedupe(promotions: Iterable[PromotionGame]) -> list[PromotionGame]:
    seen: set[str] = set()
    unique = []
    for p in promotions:
        if p.url not in seen:
            seen.add(p.url)
            unique.append(p)
    return unique


class CtaState(str, Enum):
    GET = "get"
    OWNED = "owned"
    COMING_SOON = "coming_soon"
    UNAVAILABLE = "unavailable"
    PAID = "paid"
    REQUIRES_BASE_GAME = "requires_base_game"
    MISSING = "missing"
    UNKNOWN = "unknown"


def classify_cta(text: str | None) -> CtaState:
    """Map the purchase button label to what the claimer should do."""
    if text is None:
        return CtaState.MISSING
    label = " ".join(text.split()).lower()
    if not label:
        return CtaState.MISSING
    if any(k in label for k in ("in library", "owned", "manage", "launch")):
        return CtaState.OWNED
    if "requires base game" in label:
        return CtaState.REQUIRES_BASE_GAME
    if "coming soon" in label or "pre-register" in label:
        return CtaState.COMING_SOON
    if "unavailable" in label or "not available" in label:
        return CtaState.UNAVAILABLE
    if re.fullmatch(r"get(?: (?:it|now))?(?: free)?|add to library", label):
        return CtaState.GET
    if re.search(r"\bbuy\b|purchase|add to cart|in cart|pre-?order|subscribe|[$€£¥₽]|\d", label):
        return CtaState.PAID
    return CtaState.UNKNOWN


_CTA_SKIP_DETAILS = {
    CtaState.COMING_SOON: "Раздача ещё не началась (кнопка «Coming Soon»)",
    CtaState.UNAVAILABLE: "Недоступна в вашем регионе",
    CtaState.REQUIRES_BASE_GAME: "Это дополнение: сначала нужна основная игра",
}


class _Checkout(NamedTuple):
    status: ClaimStatus | None
    detail: str = ""
    saw_success: bool = False
    temporary: bool = False


class StoreGuest(Exception):
    """The store treats the browser as a guest: only a new sign-in helps, not more clicks."""


_STORE_SIGN_IN_PATH = re.compile(r"^(?:/[a-z]{2}(?:-[A-Z]{2})?)?/login(?:/|$)")


def is_sign_in_url(url: str) -> bool:
    """Epic's sign-in and account-picker pages (and the store's own /login hop)."""
    parts = urlsplit(url or "")
    host = parts.hostname or ""
    if host == "store.epicgames.com":
        return bool(_STORE_SIGN_IN_PATH.match(parts.path))
    if host != "epicgames.com" and not host.endswith(".epicgames.com"):
        return False
    return parts.path.startswith("/id/") and not parts.path.startswith("/id/api/")


def _captcha_config():
    # AgentV retries a failed challenge recursively with no upper bound; I bound it myself.
    return settings.model_copy(update={"RETRY_ON_FAILURE": False})


DEBUG_SNAPSHOTS_ENV = "DEBUG_SNAPSHOTS"
MAX_PENDING_SNAPSHOTS = 10

_DROP_BLOCKS = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_OPEN_BLOCK = re.compile(r"<(script|style|noscript)\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[a-zA-Z][^<>]*>")
_ATTR = re.compile(r"""\s([^\s=/>"']+)\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+)""")
_SECRET_ATTR_NAME = re.compile(r"token|secret|session|nonce|csrf|auth|password|key", re.I)
_SECRET_URL_PARAM = re.compile(
    # "chl" covers Cloudflare's __cf_chl_*_tk challenge tokens.
    r"([?&#;][\w.-]*(?:token|session|code|key|ticket|auth|sid|state|signature|nonce|email|chl)"
    r"[\w.-]*=)[^&#\"'\s<>]*",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[\w.+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_HEX_ID = re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{32}(?![0-9a-fA-F])")
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "wbr"}


def debug_snapshots_enabled() -> bool:
    return os.getenv(DEBUG_SNAPSHOTS_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def sanitize_text(text: str, names: Iterable[str] = ()) -> str:
    """Mask the account names, tokens in URLs, e-mail addresses, registered secrets and
    Epic's 32-hex ids (account, purchase)."""
    known = sorted({n for n in names if n and len(n) >= 3}, key=len, reverse=True)
    text = redact(text)
    # A name that is a whole e-mail goes before the e-mail mask, which would only half hide it;
    # plain names go after it, or a name inside an address would break the address apart.
    for name in (n for n in known if "@" in n):
        text = re.sub(re.escape(name), "***", text, flags=re.IGNORECASE)
    text = _SECRET_URL_PARAM.sub(r"\1***", text)
    text = _EMAIL.sub(lambda m: mask_email(m.group(0)), text)
    for name in (n for n in known if "@" not in n):
        text = re.sub(re.escape(name), "***", text, flags=re.IGNORECASE)
    return _HEX_ID.sub("<id>", text)


class _AccountTiles(HTMLParser):
    """Labels and text inside Epic's saved-account tiles: the picker that "Get" opens for a
    guest shows the display name and the e-mail there, before I could learn the name."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: set[str] = set()
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self._depth:
            self._depth += tag not in _VOID_TAGS
        elif "data-account-id" in attrs:
            self._depth = 1
        else:
            return
        for key in ("aria-label", "title", "alt"):
            if value := (attrs.get(key) or "").strip():
                self.found.add(value)

    def handle_endtag(self, tag):
        if self._depth and tag not in _VOID_TAGS:
            self._depth -= 1

    def handle_data(self, data):
        if self._depth and data.strip():
            self.found.add(data.strip())


def _account_tile_texts(html: str) -> set[str]:
    parser = _AccountTiles()
    with suppress(Exception):
        parser.feed(html)
        parser.close()
    return parser.found


def _clean_tag(tag: str) -> str:
    is_input = tag[1:6].lower() == "input"

    def attr(m: re.Match) -> str:
        name, value = m.group(1), m.group(2)
        lowered = name.lower()
        if is_input and lowered == "value":
            return ""
        if _SECRET_ATTR_NAME.search(lowered) and lowered not in {
            "data-testid",
            "aria-keyshortcuts",
        }:
            return ""
        # State blobs ride in data-* attributes; the short ones (data-testid etc.) I keep.
        if lowered.startswith("data-") and (len(value) > 80 or "{" in value):
            return ""
        return m.group(0)

    return _ATTR.sub(attr, tag)


def sanitize_html(html: str, names: Iterable[str] = ()) -> str:
    """HTML that is safe to keep: markup and visible text stay, scripts, state and values go."""
    names = {*names, *_account_tile_texts(html)}
    html = _DROP_BLOCKS.sub(lambda m: f"<{m.group(1)}></{m.group(1)}>", html)
    # A snapshot can cut a script short; then everything after its opening tag is script.
    opened = list(_OPEN_BLOCK.finditer(html))
    if opened:
        last = opened[-1]
        if f"</{last.group(1).lower()}" not in html[last.end() :].lower():
            html = html[: last.start()]
    html = _TAG.sub(lambda m: _clean_tag(m.group(0)), html)
    return sanitize_text(html, names)


class _Snapshot(NamedTuple):
    name: str
    png: bytes | None
    files: list[tuple[str, str]]


def _drain_solver(agent: Any) -> int:
    """Drop what AgentV queued before the order: the invisible hCaptcha already runs on "Get",
    and a leftover pass would make wait_for_challenge() report success unsolved."""
    dropped = 0
    for name in ("_captcha_response_queue", "_captcha_payload_queue"):
        queue = getattr(agent, name, None)
        if not isinstance(queue, asyncio.Queue):
            continue
        while not queue.empty():
            queue.get_nowait()
            dropped += 1
    return dropped


def _short(err: BaseException, limit: int = 200) -> str:
    # Playwright errors carry a multi-line call log; the first line is the useful part.
    first = (str(err).strip().splitlines() or [type(err).__name__])[0]
    return first if len(first) <= limit else first[: limit - 1] + "…"


def _slug_of(url: str) -> str:
    slug = url.rstrip("/").rsplit("/", 1)[-1] or "page"
    return re.sub(r"[^A-Za-z0-9._-]+", "_", slug)[:80]


class EpicAgent:

    def __init__(
        self,
        page: Page,
        *,
        debug_snapshots: bool | None = None,
        relogin: Callable[[], Awaitable[str | None]] | None = None,
        deadline: float | None = None,
    ):
        """`relogin` signs the store in again and returns None or the reason it could not;
        `deadline` is the event loop time by which the account must be done."""
        self.page = page
        if debug_snapshots is None:
            debug_snapshots = debug_snapshots_enabled()
        self._debug_snapshots = debug_snapshots
        self._relogin = relogin
        self._relogins = 0
        self._relogin_failure: str | None = None
        self._deadline = deadline
        self._temporary = False
        self._order_sent = False
        self._trace: list[str] = []
        self._dumped: set[str] = set()
        self._pending: list[_Snapshot] = []
        self._account_names: set[str] = set()
        if debug_snapshots:
            logger.warning(
                f"{DEBUG_SNAPSHOTS_ENV} is on: full page snapshots are written to "
                f"{SCREENSHOTS_DIR.joinpath('claim')} at every step. They contain personal data "
                "(account name, e-mail, purchase tokens) - do not share them, turn it off after use"
            )

    async def collect_epic_games(
        self, results: list[ClaimResult] | None = None
    ) -> list[ClaimResult]:
        """Claim every free game. Results go into `results` as each game ends, so the caller
        keeps them even if the account's time limit cuts the run short."""
        results = [] if results is None else results
        await self._ensure_logged_in()

        promotions = await get_promotions()
        if not promotions:
            logger.warning("Promotions API gave nothing, falling back to the free-games page")
            promotions = await self._scrape_free_now()
        promotions = _dedupe(promotions)
        if not promotions:
            logger.info("No free games right now")
            return results

        with suppress(Exception):
            await self.page.context.add_cookies([AGE_GATE_COOKIE])

        base = len(results)
        results.extend(
            self._result(p, p.url, ClaimStatus.FAILED, NOT_REACHED_DETAIL) for p in promotions
        )
        temporary, ordered = [], []
        for i, promo in enumerate(promotions):
            results[base + i] = await self._claim_guarded(promo)
            temporary.append(self._temporary)
            ordered.append(self._order_sent)

        for i, promo in enumerate(promotions):
            if results[base + i].status is ClaimStatus.FAILED and temporary[i]:
                results[base + i] = await self._second_attempt(promo, results[base + i], ordered[i])
        return results

    def _time_left(self) -> float | None:
        if self._deadline is None:
            return None
        return self._deadline - asyncio.get_running_loop().time()

    async def _second_attempt(
        self, promo: PromotionGame, first: ClaimResult, ordered: bool
    ) -> ClaimResult:
        """One more go at a game that failed for a reason that may pass (a captcha, a missing
        button, Cloudflare), if the account's time limit leaves room for a whole claim."""
        left = self._time_left()
        if left is not None and left < RETRY_MIN_SECONDS:
            logger.info(f"No time to retry {promo.title}: {int(left)} s left")
            return first
        logger.info(f"Second attempt at {promo.title} after: {first.detail}")
        try:
            # asyncio raises the built-in TimeoutError, not Playwright's of the same name.
            async with asyncio.timeout(None if left is None else left - RETRY_MARGIN):
                second = await self._claim_guarded(promo)
        except TimeoutError:
            logger.warning(f"Second attempt at {promo.title} ran out of time")
            return first.model_copy(update={"detail": first.detail + RETRY_CUT_NOTE})
        if second.status is ClaimStatus.OWNED and ordered:
            # The first attempt's order went through; the library only showed it later.
            return second.model_copy(
                update={"status": ClaimStatus.CLAIMED, "detail": CLAIMED_DETAIL}
            )
        if second.status is ClaimStatus.FAILED and self._temporary:
            second = second.model_copy(update={"detail": second.detail + RETRY_FAILED_NOTE})
        return second

    async def _claim_guarded(self, promo: PromotionGame) -> ClaimResult:
        """Claim one game; a guest store gets one new sign-in and the game is tried again."""
        slug = _slug_of(promo.url)
        logger.debug(f"Claiming {promo.title} - {promo.url}")
        while True:
            self._temporary = self._order_sent = False
            try:
                result = await self._claim_one(promo)
            except StoreGuest as guest:
                result = await self._after_guest(promo, slug, str(guest))
                if result is None:
                    continue
            except Exception as err:
                logger.exception(f"Unexpected error while claiming {promo.url}: {err!r}")
                await self._dump(slug, "exception")
                self._temporary = True
                result = self._result(
                    promo, promo.url, ClaimStatus.FAILED, f"Непредвиденная ошибка: {_short(err)}"
                )
            self._finish_snapshots(slug, result.status)
            logger.info(f"{result.status.value}: {result.title} {result.detail}".rstrip())
            return result

    async def _after_guest(self, promo: PromotionGame, slug: str, where: str) -> ClaimResult | None:
        """None once the store is signed in again, else the final result for the game."""
        self._step(f"the store shows a guest ({where})")
        await self._dump(slug, "guest")
        if self._relogin is None or self._relogins >= MAX_RELOGINS:
            detail = self._relogin_failure or GUEST_DETAIL
            return self._result(promo, promo.url, ClaimStatus.FAILED, detail)
        self._relogins += 1
        logger.warning(f"The store shows a guest ({where}); signing in again")
        try:
            reason = await self._relogin()
        except Exception as err:
            logger.warning(f"New sign-in crashed: {_short(err)}")
            reason = f"сбой при входе ({_short(err)})"
        if reason is not None:
            self._relogin_failure = RELOGIN_FAILED_DETAIL.format(reason)
            return self._result(promo, promo.url, ClaimStatus.FAILED, self._relogin_failure)
        logger.info(f"Store session is back; claiming {promo.title} again")
        return None

    async def _ensure_logged_in(self):
        # The sign-in was checked on the store app that runs the checkout. The old free-games
        # page still carries the display name in its header, which I mask in snapshots.
        with suppress(Exception):
            await self.page.goto(URL_CLAIM, wait_until="domcontentloaded")
            nav = self.page.locator("egs-navigation").first
            await nav.wait_for(state="attached", timeout=30000)
            for _ in range(20):
                if await nav.get_attribute("isloggedin") == "true":
                    await self._remember_account_name(nav)
                    return
                await asyncio.sleep(0.5)

    async def _remember_account_name(self, nav: Locator):
        # The store header carries the display name; I mask it in snapshots and logs.
        with suppress(Exception):
            name = (await nav.get_attribute("displayname") or "").strip()
            if name and name.lower() not in {"null", "undefined"}:
                self._account_names.add(name)
                register_secret(name)

    async def _scrape_free_now(self) -> list[PromotionGame]:
        try:
            if not self.page.url.startswith(URL_CLAIM):
                await self.page.goto(URL_CLAIM, wait_until="domcontentloaded")
            cards = self.page.locator(SEL_FREE_NOW_CARD)
            with suppress(PlaywrightTimeoutError):
                await cards.last.wait_for(timeout=20000)
            found = []
            for card in await cards.all():
                href = await card.get_attribute("href")
                if not href:
                    continue
                url = urljoin(URL_STORE, href)
                text = ""
                with suppress(Exception):
                    text = await card.inner_text(timeout=2000)
                found.append(PromotionGame(title=title_from_card(text, url), url=url))
            logger.info(f"Free-games page lists {len(found)} free item(s)")
            return found
        except Exception as err:
            logger.warning(f"Failed to read the free-games page: {err!r}")
            return []

    async def _claim_one(self, promo: PromotionGame) -> ClaimResult:
        self._trace = []
        self._dumped = set()
        self._pending = []
        slug = _slug_of(promo.url)

        url = await self._open_product(promo.url)
        if url is None:
            await self._dump(slug, "not-found")
            return self._result(
                promo, promo.url, ClaimStatus.FAILED, "Страница товара не найдена (404)"
            )
        if await self._behind_cloudflare():
            await self._dump(slug, "cloudflare")
            return self._temporary_failure(promo, url, CLOUDFLARE_DETAIL)
        if await self._store_guest():
            raise StoreGuest("product page")

        cta, text = await self._read_cta()
        state = classify_cta(text)
        self._step(f"cta={text!r} -> {state.value}")
        if state is CtaState.GET:
            await self._dump(slug, "product")
        else:
            await self._checkpoint(slug, "product")

        if state is CtaState.OWNED:
            return self._result(promo, url, ClaimStatus.OWNED, "Уже в библиотеке")
        if state in _CTA_SKIP_DETAILS:
            return self._result(promo, url, ClaimStatus.SKIPPED, _CTA_SKIP_DETAILS[state])
        if state is CtaState.PAID:
            detail = f"Не бесплатна для этого аккаунта (кнопка «{text}»)"
            return self._result(promo, url, ClaimStatus.SKIPPED, detail)
        if state is CtaState.MISSING:
            await self._dump(slug, "no-cta")
            return self._temporary_failure(promo, url, "На странице нет кнопки «Get»")
        if state is CtaState.UNKNOWN:
            await self._dump(slug, "unknown-cta")
            detail = f"Непонятное состояние кнопки: «{text}»"
            return self._result(promo, url, ClaimStatus.FAILED, detail)

        checkout = await self._purchase(cta, slug)
        if checkout.status is ClaimStatus.SKIPPED:
            return self._result(promo, url, ClaimStatus.SKIPPED, checkout.detail)

        attempts = VERIFY_ATTEMPTS_AFTER_SUCCESS if checkout.saw_success else 1
        if await self._verify_in_library(url, attempts):
            return self._result(promo, url, ClaimStatus.CLAIMED, CLAIMED_DETAIL)

        await self._dump(slug, "verify")
        self._temporary = checkout.temporary or not checkout.detail
        self._order_sent = checkout.saw_success or checkout.detail == NO_RESULT_DETAIL
        detail = checkout.detail or "Заказ отправлен, но игра не появилась в библиотеке"
        return self._result(promo, url, ClaimStatus.FAILED, detail)

    @staticmethod
    def _result(promo: PromotionGame, url: str, status: ClaimStatus, detail: str) -> ClaimResult:
        return ClaimResult(title=promo.title, url=url, status=status, detail=detail)

    def _temporary_failure(self, promo: PromotionGame, url: str, detail: str) -> ClaimResult:
        self._temporary = True
        return self._result(promo, url, ClaimStatus.FAILED, detail)

    async def _store_guest(self) -> bool:
        """The product page runs in the store app that does the checkout, so its header tells
        the truth about the session (the free-games page does not)."""
        if is_sign_in_url(self.page.url):
            return True
        with suppress(Exception):
            nav = self.page.locator("egs-navigation").first
            return await nav.get_attribute("isloggedin", timeout=5000) == "false"
        return False

    async def _behind_cloudflare(self) -> bool:
        with suppress(Exception):
            return await self.page.locator(SEL_CLOUDFLARE).count() > 0
        return False

    async def _cloudflare_gone(self, seconds: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while loop.time() < deadline:
            if not await self._behind_cloudflare():
                self._step("Cloudflare check passed")
                return True
            await asyncio.sleep(POLL_INTERVAL)
        return False

    async def _pass_cloudflare(self) -> bool:
        """Get past Cloudflare's check the simple ways: it often lets the browser through on
        its own; else one click on the Turnstile box, then one reload."""
        if not await self._behind_cloudflare():
            return True
        self._step("Cloudflare check on the page")
        if await self._cloudflare_gone(CLOUDFLARE_WAIT):
            return True
        await self._click_turnstile()
        if await self._cloudflare_gone(CLOUDFLARE_WAIT):
            return True
        with suppress(Exception):
            await self.page.reload(wait_until="domcontentloaded")
            self._step("Cloudflare: reloaded the page")
        return await self._cloudflare_gone(CLOUDFLARE_WAIT)

    async def _click_turnstile(self) -> None:
        # The checkbox is drawn inside Cloudflare's frame, out of reach of selectors (the saved
        # page shows no markup for it), so I click where it sits: the widget's left edge.
        box = None
        with suppress(Exception):
            for frame in list(self.page.frames):
                if "challenges.cloudflare.com" in (frame.url or ""):
                    box = await (await frame.frame_element()).bounding_box()
                    break
            if box is None:
                # The widget is drawn in the element that also holds its hidden answer field.
                host = self.page.locator(SEL_TURNSTILE_INPUT).first.locator("xpath=..")
                box = await host.bounding_box(timeout=2000)
        if not box or box["width"] < 30 or box["height"] < 30:
            self._step("Cloudflare: no checkbox to click")
            return
        with suppress(Exception):
            await self.page.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
            self._step("Cloudflare: clicked the checkbox")

    async def _open_product(self, url: str) -> str | None:
        for candidate in (url, alternate_product_url(url)):
            if not candidate:
                continue
            resp = await self.page.goto(candidate, wait_until="domcontentloaded")
            status = resp.status if resp else None
            landed = _SECRET_URL_PARAM.sub(r"\1***", self.page.url)
            self._step(f"goto {candidate} -> HTTP {status} ({landed})")
            if status == 404:
                continue
            # Neither page has a product on it; the caller says which one it was.
            if not await self._pass_cloudflare() or is_sign_in_url(self.page.url):
                return candidate
            await self._pass_age_gate()
            # A missing /bundles/ page answers 200 and only says so in the heading.
            if await self.page.locator(SEL_NOT_FOUND).filter(visible=True).count():
                self._step("page says 'Page Not Found'")
                continue
            return candidate
        return None

    def _cta_locator(self) -> Locator:
        page = self.page
        fallback = page.locator(CTA_FALLBACK_CONTAINER).filter(has_text=CTA_FALLBACK_TEXT)
        return page.locator(CTA_SELECTOR).or_(fallback).filter(visible=True).first

    async def _pass_age_gate(self):
        page = self.page
        month = page.locator(SEL_AGE_COMBO.format("Month"))
        anchor = page.locator(
            f"{CTA_SELECTOR}, {SEL_AGE_SELECT}, {SEL_AGE_COMBO.format('Month')}, {SEL_NOT_FOUND}"
        )
        with suppress(PlaywrightTimeoutError):
            await anchor.filter(visible=True).first.wait_for(state="visible", timeout=20000)
        # The server renders the product with its buy button and the client swaps in the age
        # form a moment later, so a visible button right after load proves nothing.
        with suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state("load", timeout=15000)
        await page.wait_for_timeout(AGE_GATE_SETTLE_MS)
        if await page.locator(SEL_NOT_FOUND).filter(visible=True).count():
            return

        has_combo = await month.filter(visible=True).count() > 0
        has_legacy = await page.locator(SEL_AGE_SELECT).count() > 0
        cont = page.locator(SEL_CONTINUE).filter(visible=True).first
        if not has_combo and not has_legacy and not await cont.count():
            return

        self._step(f"age gate (combobox form: {has_combo}, legacy form: {has_legacy})")
        for field, value in AGE_GATE_DATE:
            with suppress(Exception):
                if has_combo:
                    combo = page.locator(SEL_AGE_COMBO.format(field)).first
                    await combo.click(timeout=5000)
                    option = page.get_by_role("option", name=value, exact=True).first
                    try:
                        await option.click(timeout=4000)
                    except Exception:
                        await combo.type(value, delay=80)
                        await page.keyboard.press("Enter")
                    self._step(f"age gate: {field} -> {(await combo.inner_text()).strip()!r}")
                elif has_legacy:
                    await page.locator(f"#{field.lower()}_toggle").click(timeout=5000)
                    await page.locator(f"#{field.lower()}_menu li:has-text('{value}')").first.click(
                        timeout=5000
                    )
                else:
                    break
        # Continue stays disabled until a full date is picked; click() waits for it to enable.
        try:
            await cont.click(timeout=8000)
            self._step("age gate: clicked Continue")
            await page.locator(CTA_SELECTOR).filter(visible=True).first.wait_for(timeout=15000)
        except Exception as err:
            self._step(f"age gate not passed: {_short(err)}")

    async def _read_cta(self) -> tuple[Locator, str | None]:
        cta = self._cta_locator()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CTA_TIMEOUT
        text: str | None = None
        while loop.time() < deadline:
            with suppress(Exception):
                if await cta.count():
                    text = (await cta.inner_text(timeout=2000)).strip()
                    # The button renders empty while the offer is still loading.
                    if text:
                        return cta, text
            await asyncio.sleep(0.5)
        return cta, text

    async def _verify_in_library(self, url: str, attempts: int) -> bool:
        for i in range(attempts):
            if i:
                await asyncio.sleep(VERIFY_RETRY_DELAY)
            try:
                if await self._open_product(url) is None:
                    continue
                _, text = await self._read_cta()
            except Exception as err:
                self._step(f"verify #{i + 1} error: {err!r}")
                continue
            self._step(f"verify #{i + 1}: cta={text!r}")
            if classify_cta(text) is CtaState.OWNED:
                return True
        return False

    async def _purchase(self, cta: Locator, slug: str) -> _Checkout:
        page = self.page
        agent: AgentV | None = None
        try:
            # I create the agent before the order: it must see the getcaptcha response.
            agent = AgentV(page=page, agent_config=_captcha_config())
        except Exception as err:
            logger.warning(f"Captcha solver unavailable: {err!r}")

        page.on("response", self._on_response)
        try:
            await cta.click()
            self._step("clicked Get")
            return await self._drive_checkout(agent, slug)
        finally:
            with suppress(Exception):
                page.remove_listener("response", self._on_response)
            if agent is not None:
                with suppress(Exception):
                    page.remove_listener("response", agent._task_handler)

    async def _drive_checkout(self, agent: AgentV | None, slug: str) -> _Checkout:
        loop = asyncio.get_running_loop()
        started = loop.time()
        order_clock: float | None = None
        last_order_click = 0.0
        clicks = {"order": 0, "continue": 0, "yes": 0, "license": 0, "eu": 0}
        captcha_rounds = captcha_failures = 0

        while True:
            # "Get" sends a guest to the sign-in form or the account picker; their buttons
            # (also labelled "Continue") must never be clicked from here (server, 2026-12-18).
            if is_sign_in_url(self.page.url):
                where = urlsplit(self.page.url)
                self._step(f"sign-in page after Get: {where.hostname}{where.path}")
                await self._dump(slug, "sign-in")
                raise StoreGuest("sign-in page after Get")
            now = loop.time()
            if order_clock is None and now - started > CHECKOUT_READY_TIMEOUT:
                await self._dump(slug, "no-confirm")
                return _Checkout(None, NO_CONFIRM_DETAIL, temporary=True)
            if order_clock is not None and now - order_clock > ORDER_RESULT_TIMEOUT:
                await self._dump(slug, "no-result")
                return _Checkout(None, NO_RESULT_DETAIL, temporary=True)

            if await self._order_succeeded(order_placed=order_clock is not None):
                self._step("order success marker")
                await self._dump(slug, "success")
                return _Checkout(None, saw_success=True)

            if await self._visible_in_frames(SEL_REGION_BLOCK):
                self._step("unavailable in region")
                return _Checkout(ClaimStatus.SKIPPED, "Недоступна в вашем регионе")

            error = await self._payment_error()
            if error:
                self._step(f"payment error: {error!r}")
                await self._dump(slug, "payment-error")
                return _Checkout(ClaimStatus.FAILED, f"Epic сообщил об ошибке: {error}")

            if await self._captcha_visible():
                captcha_rounds += 1
                self._step(f"captcha visible (round {captcha_rounds})")
                await self._dump(slug, f"captcha{captcha_rounds}")
                if (
                    agent is None
                    or captcha_failures >= CAPTCHA_MAX_ROUNDS
                    or captcha_rounds > CAPTCHA_ROUND_CEILING
                ):
                    await self._dump(slug, "captcha")
                    return _Checkout(ClaimStatus.FAILED, CAPTCHA_DETAIL, temporary=True)
                outcome = await self._solve_captcha(agent)
                self._step(f"captcha round {captcha_rounds}: {outcome}")
                if outcome == "success":
                    return _Checkout(None, saw_success=True)
                captcha_failures = 0 if outcome == "solved" else captcha_failures + 1
                order_clock = loop.time()
                continue

            if await self._visible_in_frames(SEL_PARENTAL_PIN):
                await self._dump(slug, "parental-pin")
                return _Checkout(
                    ClaimStatus.FAILED, "Нужен PIN родительского контроля — заберите игру вручную"
                )

            if clicks["license"] < 3 and await self._accept_license():
                clicks["license"] += 1
                continue

            if clicks["eu"] < 3 and await self._click_visible(SEL_EU_CONSENT, "EU consent"):
                clicks["eu"] += 1
                continue

            # A second click only if the first one evidently did not register.
            if clicks["order"] == 0 or (clicks["order"] < 2 and now - last_order_click > 20):
                # The order is placed once per game, so I always keep the confirm window.
                if await self._visible_in_frames(SEL_PLACE_ORDER):
                    await self._dump_once(slug, "before-order")
                    _drain_solver(agent)
                if await self._click_visible(SEL_PLACE_ORDER, "place order", enabled=True):
                    clicks["order"] += 1
                    last_order_click = loop.time()
                    order_clock = order_clock or last_order_click
                    await self._dump(slug, "ordered")
                    continue

            if order_clock is None:
                for key, selector, limit in (
                    ("yes", SEL_YES_BUY_NOW, 2),
                    # "Device not supported" and similar notices that open after Get.
                    ("continue", SEL_CONTINUE, 3),
                ):
                    if clicks[key] >= limit or not await self._visible_in_frames(selector):
                        continue
                    await self._dump_once(slug, f"dialog-{key}")
                    if await self._click_visible(selector, key):
                        clicks[key] += 1
                        break
                else:
                    await asyncio.sleep(POLL_INTERVAL)
                continue

            await asyncio.sleep(POLL_INTERVAL)

    async def _solve_captcha(self, agent: AgentV) -> str:
        cfg = agent.config
        budget = cfg.EXECUTION_TIMEOUT + cfg.RESPONSE_TIMEOUT + CAPTCHA_BUDGET_SLACK
        task = asyncio.create_task(asyncio.wait_for(agent.wait_for_challenge(), timeout=budget))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=1.5)
                if not task.done() and await self._order_succeeded(order_placed=True):
                    return "success"
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task})

        if task.cancelled():
            return "cancelled"
        if task.exception() is not None:
            logger.warning(f"Captcha solver error: {task.exception()!r}")
            return "error"
        signal = task.result()
        return "solved" if signal == ChallengeSignal.SUCCESS else f"failed:{signal}"

    async def _order_succeeded(self, order_placed: bool) -> bool:
        # I only trust the "thanks" text after an order was placed: it is matched while still
        # hidden, and I do not know whether the checkout template ships it up front.
        if order_placed:
            for frame in list(self.page.frames):
                with suppress(Exception):
                    if await frame.locator(SEL_ORDER_SUCCESS).count():
                        return True
        with suppress(Exception):
            cta = self._cta_locator()
            if await cta.count():
                text = await cta.inner_text(timeout=1000)
                return classify_cta(text) is CtaState.OWNED
        return False

    async def _payment_error(self) -> str | None:
        for selector in (SEL_PAYMENT_ERROR, SEL_CHECKOUT_ERROR_TEXT):
            loc = await self._visible_in_frames(selector)
            if loc is None:
                continue
            with suppress(Exception):
                text = " ".join((await loc.inner_text(timeout=1000)).split())
                # The talon container holds a "{{errorMessage}}" template and a retry button.
                text = text.replace("TRY AGAIN", "").strip()
                if text:
                    return text
        return None

    async def _captcha_visible(self) -> bool:
        for frame in list(self.page.frames):
            url = frame.url or ""
            if "hcaptcha" not in url or "frame=challenge" not in url:
                continue
            with suppress(Exception):
                element = await frame.frame_element()
                if not await element.is_visible():
                    continue
                box = await element.bounding_box()
                # hCaptcha keeps the idle challenge frame parked off-screen.
                if box and box["width"] > 50 and box["height"] > 50 and box["y"] > -1000:
                    return True
        return False

    async def _accept_license(self) -> bool:
        for frame in list(self.page.frames):
            with suppress(Exception):
                agree = frame.locator(SEL_LICENSE_AGREE).filter(visible=True).first
                if not await agree.count():
                    continue
                self._step("license agreement")
                checkbox = frame.locator("input#agree").first
                # Clicking the label again would untick an already ticked box.
                if not await checkbox.count() or not await checkbox.is_checked():
                    await agree.click(timeout=4000)
                accept = frame.locator(SEL_LICENSE_ACCEPT).first
                if await accept.count() and await accept.is_enabled():
                    await accept.click(timeout=4000)
                await asyncio.sleep(1.5)
                return True
        return False

    async def _visible_in_frames(self, selector: str) -> Locator | None:
        for frame in list(self.page.frames):
            if is_sign_in_url(frame.url):
                continue
            with suppress(Exception):
                match = frame.locator(selector).filter(visible=True).first
                if await match.count():
                    return match
        return None

    async def _click_visible(self, selector: str, label: str, enabled: bool = False) -> bool:
        loc = await self._visible_in_frames(selector)
        if loc is None or is_sign_in_url(self.page.url):
            return False
        with suppress(Exception):
            if enabled and not await loc.is_enabled():
                return False
            await loc.click(timeout=5000, delay=50)
            self._step(f"clicked {label}")
            await asyncio.sleep(1.5)
            return True
        return False

    def _step(self, message: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self._trace.append(f"{stamp} {message}")
        logger.debug(message)

    def _on_response(self, response: Response):
        url = response.url
        if url.endswith((".js", ".css", ".png", ".svg", ".woff2", ".jpg", ".webp")):
            return
        if any(k in url for k in ("/purchase", "/order", "getcaptcha", "checkcaptcha")):
            url = url if self._debug_snapshots else _SECRET_URL_PARAM.sub(r"\1***", url)
            self._step(f"HTTP {response.status} {response.request.method} {url[:200]}")

    async def _checkpoint(self, slug: str, tag: str):
        if self._debug_snapshots:
            await self._dump(slug, tag)

    async def _dump_once(self, slug: str, tag: str):
        if tag not in self._dumped:
            self._dumped.add(tag)
            await self._dump(slug, tag)

    async def _dump(self, slug: str, tag: str):
        """Snapshot the page and its frames.

        Sanitized and kept in memory, written only if the game ends FAILED; with
        DEBUG_SNAPSHOTS the raw snapshot goes to disk at once.
        """
        raw = self._debug_snapshots
        snapshot = await self._capture(slug, tag, raw=raw)
        if raw:
            self._write_snapshot(snapshot)
            return
        self._pending.append(snapshot)
        if len(self._pending) > MAX_PENDING_SNAPSHOTS:
            # The first snapshot (the product page) and the latest ones tell the most.
            del self._pending[1]

    def _finish_snapshots(self, slug: str, status: ClaimStatus):
        pending, self._pending = self._pending, []
        if status is not ClaimStatus.FAILED or self._debug_snapshots:
            return
        for snapshot in pending:
            self._write_snapshot(snapshot)
        if pending:
            folder = SCREENSHOTS_DIR.joinpath("claim")
            logger.warning(f"Saved {len(pending)} sanitized snapshot(s) of {slug} to {folder}")

    async def _capture(self, slug: str, tag: str, raw: bool) -> _Snapshot:
        page = self.page
        names = self._account_names

        def clean_text(text: str) -> str:
            return text if raw else sanitize_text(text, names)

        def clean_html(html: str) -> str:
            return html if raw else sanitize_html(html, names)

        png = None
        with suppress(Exception):
            png = await page.screenshot(timeout=15000)
        files: list[tuple[str, str]] = []
        with suppress(Exception):
            html = await asyncio.wait_for(page.content(), timeout=10)
            files.append((".html", clean_html(html)))

        frames_info = []
        for i, frame in enumerate(list(page.frames)):
            frames_info.append(clean_text(f"[{i}] name={frame.name!r} url={frame.url}"))
            if frame is page.main_frame:
                continue
            # hCaptcha frames are a ~1 MB static bundle; only worth keeping around a challenge.
            if "hcaptcha" in (frame.url or "") and not tag.startswith("captcha"):
                continue
            with suppress(Exception):
                html = await asyncio.wait_for(frame.content(), timeout=5)
                header = clean_text(f"<!-- {frame.url} -->\n")
                files.append((f"-frame{i}.html", header + clean_html(html)))

        lines = [f"page: {page.url}", "", "frames:", *frames_info, "", "steps:", *self._trace]
        files.append(("-trace.txt", clean_text("\n".join(lines))))
        name = f"{slug}-{tag}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        return _Snapshot(name=name, png=png, files=files)

    @staticmethod
    def _write_snapshot(snapshot: _Snapshot) -> Path | None:
        try:
            folder = SCREENSHOTS_DIR.joinpath("claim")
            folder.mkdir(parents=True, exist_ok=True)
            base = folder.joinpath(snapshot.name)
            if snapshot.png:
                Path(f"{base}.png").write_bytes(snapshot.png)
            for suffix, text in snapshot.files:
                Path(f"{base}{suffix}").write_text(text, encoding="utf-8")
        except Exception as err:
            logger.warning(f"Cannot write claim diagnostics: {err!r}")
            return None
        logger.debug(f"Saved claim diagnostics: {base}.*")
        return base
