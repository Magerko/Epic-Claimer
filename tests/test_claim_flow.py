"""Checkout state machine and captcha race, driven by fakes instead of a browser."""

import asyncio
from types import SimpleNamespace

import pytest
from hcaptcha_challenger.models import ChallengeSignal

from models import ClaimStatus, PromotionGame
from services import epic_games_service as svc

PRODUCT_URL = "https://store.epicgames.com/p/some-game?lang=en-US"


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    monkeypatch.setattr(svc, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(svc, "CHECKOUT_READY_TIMEOUT", 0.3)
    monkeypatch.setattr(svc, "ORDER_RESULT_TIMEOUT", 0.4)
    monkeypatch.setattr(svc, "CAPTCHA_BUDGET_SLACK", 0.0)


class FakeSolver:
    def __init__(self, behaviour):
        self.config = SimpleNamespace(EXECUTION_TIMEOUT=0.3, RESPONSE_TIMEOUT=0.1)
        self.behaviour = behaviour
        self.calls = 0
        self.cancelled = 0

    async def wait_for_challenge(self):
        self.calls += 1
        try:
            return await self.behaviour(self)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise


class Checkout(svc.EpicAgent):
    """EpicAgent with page probes replaced by a scripted state."""

    def __init__(self, **state):
        super().__init__(page=SimpleNamespace(url=PRODUCT_URL))
        self.state = {
            "order_button": True,
            "captcha_after_order": False,
            "success_after_order": False,
            "region": False,
            "error": None,
        }
        self.state.update(state)
        self.ordered = False
        self.success = False
        self.captcha = False
        self.dumps: list[str] = []
        self.clicked: list[str] = []

    async def _order_succeeded(self, order_placed: bool) -> bool:
        return self.success

    async def _visible_in_frames(self, selector):
        if selector == svc.SEL_REGION_BLOCK and self.state["region"]:
            return object()
        if selector == svc.SEL_PLACE_ORDER and self.state["order_button"] and not self.ordered:
            return object()
        return None

    async def _payment_error(self):
        return self.state["error"]

    async def _captcha_visible(self) -> bool:
        return self.captcha

    async def _accept_license(self) -> bool:
        return False

    async def _click_visible(self, selector, label, enabled=False) -> bool:
        if selector == svc.SEL_PLACE_ORDER and self.state["order_button"] and not self.ordered:
            self.clicked.append(label)
            self.ordered = True
            self.captcha = self.state["captcha_after_order"]
            self.success = self.state["success_after_order"]
            return True
        return False

    async def _dump(self, slug, tag):
        self.dumps.append(tag)


def run(coro):
    async def main():
        result = await coro
        await asyncio.sleep(0)
        leftovers = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        return result, leftovers

    return asyncio.run(main())


def test_order_without_captcha_reports_success():
    agent = Checkout(success_after_order=True)
    result, leftovers = run(agent._drive_checkout(FakeSolver(None), "g"))
    assert result == svc._Checkout(None, "", True)
    assert agent.clicked == ["place order"]
    assert not leftovers


def test_success_during_captcha_cancels_solver():
    agent = Checkout(captcha_after_order=True)

    async def hang_until_success(solver):
        await asyncio.sleep(0.05)
        agent.success = True
        await asyncio.sleep(60)

    solver = FakeSolver(hang_until_success)
    result, leftovers = run(agent._drive_checkout(solver, "g"))
    assert result.saw_success and result.status is None
    assert solver.calls == 1 and solver.cancelled == 1
    assert not leftovers


def test_captcha_rounds_are_bounded():
    agent = Checkout(captcha_after_order=True)

    async def always_fail(solver):
        return ChallengeSignal.FAILURE

    solver = FakeSolver(always_fail)
    result, leftovers = run(agent._drive_checkout(solver, "g"))
    assert result.status is ClaimStatus.FAILED
    assert solver.calls == svc.CAPTCHA_MAX_ROUNDS
    assert "captcha" in agent.dumps
    assert not leftovers


def test_hanging_solver_is_cut_by_its_budget():
    agent = Checkout(captcha_after_order=True)

    async def hang(solver):
        await asyncio.sleep(60)

    solver = FakeSolver(hang)
    result, leftovers = run(asyncio.wait_for(agent._drive_checkout(solver, "g"), timeout=10))
    assert result.status is ClaimStatus.FAILED
    assert solver.calls == svc.CAPTCHA_MAX_ROUNDS
    assert solver.cancelled == svc.CAPTCHA_MAX_ROUNDS
    assert not leftovers


def test_solved_captcha_then_success():
    agent = Checkout(captcha_after_order=True)

    async def solve(solver):
        agent.captcha = False
        agent.success = True
        return ChallengeSignal.SUCCESS

    result, _ = run(agent._drive_checkout(FakeSolver(solve), "g"))
    assert result.saw_success


def test_no_place_order_button_times_out():
    agent = Checkout(order_button=False)
    result, _ = run(agent._drive_checkout(FakeSolver(None), "g"))
    assert result.status is None and not result.saw_success
    assert "кнопка подтверждения" in result.detail
    assert agent.dumps == ["no-confirm"]


def test_order_without_any_result_times_out():
    agent = Checkout()
    result, _ = run(agent._drive_checkout(FakeSolver(None), "g"))
    assert result.status is None and not result.saw_success
    assert agent.dumps == ["before-order", "ordered", "no-result"]


def test_region_block_is_skipped():
    result, _ = run(Checkout(region=True)._drive_checkout(FakeSolver(None), "g"))
    assert result.status is ClaimStatus.SKIPPED


def test_payment_error_fails_with_text():
    agent = Checkout(error="Failed to challenge captcha, please try again later.")
    result, _ = run(agent._drive_checkout(FakeSolver(None), "g"))
    assert result.status is ClaimStatus.FAILED
    assert "Failed to challenge captcha" in result.detail


def test_purchase_detaches_listeners_even_on_error(monkeypatch):
    class FakeAgentV:
        def __init__(self, page, agent_config):
            assert agent_config.RETRY_ON_FAILURE is False
            page.on("response", self._task_handler)

        async def _task_handler(self, response):
            pass

    class FakePage:
        def __init__(self):
            self.listeners = []

        def on(self, event, handler):
            self.listeners.append((event, handler))

        def remove_listener(self, event, handler):
            self.listeners.remove((event, handler))

    class BrokenCta:
        async def click(self):
            raise RuntimeError("click failed")

    monkeypatch.setattr(svc, "AgentV", FakeAgentV)
    page = FakePage()
    agent = svc.EpicAgent(page)
    with pytest.raises(RuntimeError):
        asyncio.run(agent._purchase(BrokenCta(), "g"))
    assert page.listeners == []


def test_short_error_text():
    err = RuntimeError("Locator.click: Timeout 5000ms exceeded.\nCall log:\n  - waiting")
    assert svc._short(err) == "Locator.click: Timeout 5000ms exceeded."
    assert len(svc._short(RuntimeError("x" * 500))) == 200


class CaptchaBeforeAndAfterOrder(Checkout):
    """Actions run of 2026-12-17: a challenge right after "Get" took three rounds, the order
    button came up, and the order itself brought a second challenge."""

    def __init__(self):
        super().__init__(captcha_after_order=True, success_after_order=False)
        self.captcha = True

    async def _visible_in_frames(self, selector):
        if self.captcha:
            return None
        return await super()._visible_in_frames(selector)


def test_solved_round_after_get_does_not_use_up_the_order_captcha():
    agent = CaptchaBeforeAndAfterOrder()
    answers = [ChallengeSignal.FAILURE, ChallengeSignal.FAILURE, ChallengeSignal.SUCCESS]

    async def solve(solver):
        if answers:
            signal = answers.pop(0)
            if signal == ChallengeSignal.SUCCESS:
                agent.captcha = False
            return signal
        agent.captcha, agent.success = False, True
        return ChallengeSignal.SUCCESS

    solver = FakeSolver(solve)
    result, leftovers = run(agent._drive_checkout(solver, "g"))
    assert agent.clicked == ["place order"]
    assert solver.calls == 4
    assert result.saw_success and result.status is None
    assert not leftovers


def test_order_captcha_rounds_still_have_a_ceiling():
    agent = Checkout(captcha_after_order=True)
    flip = [False]

    async def alternate(solver):
        # Solved, failed, solved, ...: a run of failures never reaches three.
        flip[0] = not flip[0]
        return ChallengeSignal.SUCCESS if flip[0] else ChallengeSignal.FAILURE

    solver = FakeSolver(alternate)
    result, leftovers = run(asyncio.wait_for(agent._drive_checkout(solver, "g"), timeout=10))
    assert result.status is ClaimStatus.FAILED
    assert solver.calls <= 6
    assert not leftovers


class Claimer(Checkout):
    """The whole claim of one game, with the browser parts scripted.

    `attempts` lists what each attempt's checkout does: "captcha" (never solved),
    "ok" (ordered and in the library), "pin" (parental PIN, not worth a retry).
    """

    def __init__(self, attempts):
        super().__init__()
        self.attempts = list(attempts)
        self.claims = 0
        self.owned = False

    async def _ensure_logged_in(self):
        return None

    async def _open_product(self, url):
        return url

    async def _read_cta(self):
        return object(), ("In Library" if self.owned else "Get")

    async def _purchase(self, cta, slug):
        self.claims += 1
        plan = self.attempts.pop(0)
        self.ordered, self.success, self.captcha = False, False, False
        self.state.update(order_button=True, captcha_after_order=False, success_after_order=False)
        if plan == "captcha":
            self.state["captcha_after_order"] = True
        elif plan == "pin":
            self.state["order_button"] = False
            self.pin = True
        else:
            self.state["success_after_order"] = True

        async def answer(solver):
            return ChallengeSignal.FAILURE

        return await self._drive_checkout(FakeSolver(answer), slug)

    async def _visible_in_frames(self, selector):
        if selector == svc.SEL_PARENTAL_PIN and getattr(self, "pin", False):
            return object()
        return await super()._visible_in_frames(selector)

    async def _verify_in_library(self, url, attempts):
        self.owned = self.success
        return self.owned


GAME = PromotionGame(title="Some Game", url=PRODUCT_URL)


def claim_all(monkeypatch, agent, deadline_in=None):
    async def promotions():
        return [GAME]

    monkeypatch.setattr(svc, "get_promotions", promotions)

    async def main():
        if deadline_in is not None:
            agent._deadline = asyncio.get_running_loop().time() + deadline_in
        return await agent.collect_epic_games()

    return asyncio.run(main())


def test_temporary_failure_gets_a_second_attempt_in_the_same_run(monkeypatch):
    agent = Claimer(["captcha", "ok"])
    [result] = claim_all(monkeypatch, agent)
    assert agent.claims == 2
    assert result.status is ClaimStatus.CLAIMED


def test_second_failure_is_reported_as_such(monkeypatch):
    agent = Claimer(["captcha", "captcha"])
    [result] = claim_all(monkeypatch, agent)
    assert agent.claims == 2
    assert result.status is ClaimStatus.FAILED
    assert "капч" in result.detail.lower() and "повтор" in result.detail.lower()


def test_no_second_attempt_without_time_for_it(monkeypatch):
    agent = Claimer(["captcha", "ok"])
    [result] = claim_all(monkeypatch, agent, deadline_in=30)
    assert agent.claims == 1
    assert result.status is ClaimStatus.FAILED


def test_lasting_failure_is_not_retried(monkeypatch):
    agent = Claimer(["pin", "ok"])
    [result] = claim_all(monkeypatch, agent)
    assert agent.claims == 1
    assert "PIN" in result.detail
