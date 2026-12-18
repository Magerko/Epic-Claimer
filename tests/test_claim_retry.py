"""Second attempts and the one new sign-in per run, driven by fakes (no browser)."""

import asyncio

from models import ClaimStatus, PromotionGame
from services import epic_games_service as svc
from test_claim_flow import GAME, PRODUCT_URL, Claimer, fast_clock  # noqa: F401  (autouse fixture)


class HangingSecondAttempt(Claimer):
    """First attempt fails on a captcha, the second one is still in the order when time ends."""

    async def _purchase(self, cta, slug):
        if self.claims == 0:
            return await super()._purchase(cta, slug)
        self.claims += 1
        await asyncio.sleep(60)


def run_with_deadline(monkeypatch, agent, games, seconds_left):
    async def promotions():
        return games

    monkeypatch.setattr(svc, "get_promotions", promotions)
    monkeypatch.setattr(svc, "RETRY_MIN_SECONDS", 0.5)
    monkeypatch.setattr(svc, "RETRY_MARGIN", 0.1)

    async def main():
        agent._deadline = asyncio.get_running_loop().time() + seconds_left
        return await agent.collect_epic_games()

    return asyncio.run(main())


def test_second_attempt_cut_by_the_time_limit_keeps_the_first_result(monkeypatch):
    # The account's limit ends the retry in the middle of an order: the run must still end with
    # a result for the game, not with an exception that throws away every result of the account.
    agent = HangingSecondAttempt(["captcha"])
    game = PromotionGame(title="Some Game", url=PRODUCT_URL)
    [result] = run_with_deadline(monkeypatch, agent, [game], seconds_left=0.7)
    assert agent.claims == 2
    assert result.status is ClaimStatus.FAILED
    assert "времени" in result.detail


class AlwaysGuest(Claimer):
    async def _claim_one(self, promo):
        self.claims += 1
        raise svc.StoreGuest("product page")


def two_games_with_guest_store(monkeypatch, relogin_says):
    games = [
        PromotionGame(title="Some Game", url=PRODUCT_URL),
        PromotionGame(title="Other Game", url=PRODUCT_URL.replace("some-game", "other-game")),
    ]
    agent = AlwaysGuest([])
    calls = []

    async def relogin():
        calls.append(1)
        return relogin_says

    agent._relogin = relogin

    async def promotions():
        return games

    monkeypatch.setattr(svc, "get_promotions", promotions)
    return calls, asyncio.run(agent.collect_epic_games())


def test_new_sign_in_is_tried_once_per_run_not_once_per_game(monkeypatch):
    calls, results = two_games_with_guest_store(monkeypatch, relogin_says="капча не решена")
    assert len(calls) == 1
    assert all(r.status is ClaimStatus.FAILED for r in results)


def test_later_games_still_name_the_failed_sign_in(monkeypatch):
    # After the one new sign-in failed, the user reads the second game's line as the reason.
    _, results = two_games_with_guest_store(monkeypatch, relogin_says="капча не решена")
    assert "капча не решена" in results[1].detail


OTHER_GAME = PromotionGame(title="Other Game", url=PRODUCT_URL.replace("some-game", "other-game"))


class GuestOnOtherGame(Claimer):
    """The first game is claimed; on the second one the store turns out to be a guest."""

    async def _claim_one(self, promo):
        if "other-game" in promo.url:
            raise svc.StoreGuest("product page")
        return await super()._claim_one(promo)


def run_games(monkeypatch, agent, games):
    async def promotions():
        return games

    monkeypatch.setattr(svc, "get_promotions", promotions)
    return asyncio.run(agent.collect_epic_games())


def test_crash_inside_the_new_sign_in_becomes_the_reason(monkeypatch):
    agent = GuestOnOtherGame(["ok"])

    async def relogin():
        raise RuntimeError("Page.goto: net::ERR_INTERNET_DISCONNECTED at https://store.example")

    agent._relogin = relogin
    claimed, failed = run_games(monkeypatch, agent, [GAME, OTHER_GAME])
    assert claimed.status is ClaimStatus.CLAIMED
    assert failed.status is ClaimStatus.FAILED
    assert "ERR_INTERNET_DISCONNECTED" in failed.detail


class LibraryLags(Claimer):
    """The order went through, but the library showed it only on the next visit."""

    async def _verify_in_library(self, url, attempts):
        self.owned = self.success
        return False


def test_order_seen_only_by_the_second_attempt_counts_as_claimed(monkeypatch):
    agent = LibraryLags(["ok"])
    [result] = run_games(monkeypatch, agent, [GAME])
    assert agent.claims == 1
    assert result.status is ClaimStatus.CLAIMED


def test_owned_before_any_order_stays_owned(monkeypatch):
    agent = Claimer([])
    agent.owned = True
    [result] = run_games(monkeypatch, agent, [GAME])
    assert result.status is ClaimStatus.OWNED


class TokenPage:
    url = PRODUCT_URL + "&__cf_chl_rt_tk=SECRETRT.token-value"

    async def goto(self, url, **kwargs):
        return type("Response", (), {"status": 200})()

    def locator(self, selector):
        class Nothing:
            def filter(self, **kwargs):
                return self

            async def count(self):
                return 0

        return Nothing()


def test_cloudflare_token_stays_out_of_the_trace():
    agent = svc.EpicAgent(TokenPage())

    async def nothing():
        return None

    agent._pass_age_gate = nothing
    asyncio.run(agent._open_product(PRODUCT_URL))
    assert agent._trace and not any("SECRETRT" in line for line in agent._trace)
    assert "SECRETRT" not in svc.sanitize_text(TokenPage.url)
