"""hCaptcha on Epic pages: spotting a challenge on screen and solving it in bounded rounds.

The same approach as the claim flow in epic_games_service: the solver only runs while a
challenge is really shown, every round has a time budget, and its queues are cleaned so a
leftover answer from an earlier check never passes for a fresh one.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any, Awaitable, Callable

from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger
from playwright.async_api import Page

from utils import short_error

BUDGET_SLACK = 10.0

SOLVED = "solved"
REJECTED = "rejected"  # hCaptcha checked the answer and said no
TIMEOUT = "timeout"
ERROR = "error"
GONE = "gone"  # the page moved on while the solver was still busy

OUTCOME_TEXT = {
    REJECTED: "hCaptcha не принял ответ Gemini (неверный ответ)",
    TIMEOUT: "решатель не уложился в отведённое время",
    ERROR: "ошибка решателя",
}


def enable_thinking(models) -> list[str]:
    """Let Gemini 3.x models the solver does not know think at the HIGH level.

    hcaptcha-challenger 0.19.0 sets thinking_level=HIGH only for the models in its own
    THINKING_LEVEL_MODELS list; any other model gets include_thoughts=True and no level,
    and gemini-3.5-flash-lite then answers without thinking at all (0 thought tokens in a
    probe on 2026-12-10, 83 with HIGH). Spatial tasks ("click all the items that...") need
    that reasoning. The provider reads the list object at call time, so appending is enough.
    """
    from hcaptcha_challenger.models import THINKING_LEVEL_MODELS

    added = []
    for model in models:
        if model and model.startswith("gemini-3") and model not in THINKING_LEVEL_MODELS:
            THINKING_LEVEL_MODELS.append(model)
            added.append(model)
    if added:
        logger.debug(f"Gemini thinking level HIGH enabled for: {', '.join(added)}")
    return added


def solver_config(base):
    # AgentV retries a failed challenge recursively and without a bound; I count rounds myself.
    return base.model_copy(update={"RETRY_ON_FAILURE": False})


async def challenge_visible(page: Page) -> bool:
    for frame in list(page.frames):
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


def reset_solver_queues(agent: Any) -> int:
    """Drop stale answers and all but the newest challenge payload.

    An old "pass" in the response queue makes wait_for_challenge() return success without
    solving anything; an old payload would describe a challenge that is no longer shown.
    """
    dropped = 0
    responses = getattr(agent, "_captcha_response_queue", None)
    if isinstance(responses, asyncio.Queue):
        while not responses.empty():
            responses.get_nowait()
            dropped += 1
    payloads = getattr(agent, "_captcha_payload_queue", None)
    if isinstance(payloads, asyncio.Queue):
        while payloads.qsize() > 1:
            payloads.get_nowait()
            dropped += 1
    return dropped


def plural_attempts(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} попытку"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} попытки"
    return f"{n} попыток"


class CaptchaRounds:
    """One AgentV per page, used only for challenges that are actually on screen."""

    def __init__(self, page: Page, config, max_rounds: int):
        self.page = page
        self.config = solver_config(config)
        self.max_rounds = max_rounds
        self.rounds = 0
        self.outcomes: list[str] = []
        self.last_error = ""
        self.agent: AgentV | None = None

    @property
    def round_budget(self) -> float:
        return self.config.EXECUTION_TIMEOUT + self.config.RESPONSE_TIMEOUT + BUDGET_SLACK

    @property
    def exhausted(self) -> bool:
        return self.rounds >= self.max_rounds

    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def solved(self) -> int:
        return self.outcomes.count(SOLVED)

    def new_page(self) -> None:
        """A reloaded page is a fresh challenge session: its rounds are counted anew."""
        self.rounds = 0
        if self.agent is not None:
            reset_solver_queues(self.agent)

    def attach(self) -> None:
        # The agent must hear getcaptcha before the challenge opens, so it joins early.
        enable_thinking(
            getattr(self.config, name, None)
            for name in (
                "CHALLENGE_CLASSIFIER_MODEL",
                "IMAGE_CLASSIFIER_MODEL",
                "SPATIAL_POINT_REASONER_MODEL",
                "SPATIAL_PATH_REASONER_MODEL",
            )
        )
        self.agent = AgentV(page=self.page, agent_config=self.config)

    def detach(self) -> None:
        """Stop the solver from reacting to responses: a late hsw.js on a closing page
        otherwise ends in "Target page, context or browser has been closed"."""
        if self.agent is None:
            return
        with suppress(Exception):
            self.page.remove_listener("response", self.agent._task_handler)
        self.agent = None

    async def solve(self, moved_on: Callable[[], Awaitable[bool]] | None = None) -> str:
        """Run one bounded round; `moved_on` lets the caller stop it once the page has
        clearly gone past the challenge."""
        if self.agent is None:
            self.attach()
        self.rounds += 1
        dropped = reset_solver_queues(self.agent)
        logger.info(f"Captcha round {self.rounds}/{self.max_rounds}")
        if dropped:
            logger.debug(f"Dropped {dropped} stale solver item(s)")

        task = asyncio.create_task(
            asyncio.wait_for(self.agent.wait_for_challenge(), timeout=self.round_budget)
        )
        outcome = ERROR
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=1.5)
                if not task.done() and moved_on is not None and await moved_on():
                    outcome = GONE
                    break
        finally:
            if not task.done():
                task.cancel()
            # I always collect the task so asyncio never reports it as unhandled.
            with suppress(BaseException):
                await task

        if outcome != GONE:
            outcome = self._outcome_of(task)
        self.outcomes.append(outcome)
        logger.info(f"Captcha round {self.rounds}: {outcome}")
        return outcome

    def _outcome_of(self, task: asyncio.Task) -> str:
        if task.cancelled():
            return TIMEOUT
        err = task.exception()
        if isinstance(err, asyncio.TimeoutError):
            return TIMEOUT
        if err is not None:
            self.last_error = short_error(err, 160).splitlines()[0]
            logger.debug(f"Captcha solver error: {self.last_error}")
            return ERROR
        signal = task.result()
        if signal == ChallengeSignal.SUCCESS:
            return SOLVED
        if signal == ChallengeSignal.EXECUTION_TIMEOUT:
            return TIMEOUT
        return REJECTED

    def failure_text(self, gemini_reason: str | None = None) -> str:
        """«капча не решена за 3 попытки: <why>»"""
        why = gemini_reason
        if not why:
            last = next((o for o in reversed(self.outcomes) if o in OUTCOME_TEXT), None)
            why = OUTCOME_TEXT.get(last, "")
            if last == ERROR and self.last_error:
                why = f"{why}: {self.last_error}"
        text = f"капча не решена за {plural_attempts(self.rounds)}"
        return f"{text}: {why}" if why else text
