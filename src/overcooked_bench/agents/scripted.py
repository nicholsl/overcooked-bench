"""Deterministic zero-cost scripted agent for smoke testing and replay verification."""

from __future__ import annotations

import time

from ..schemas import (
    AgentDecision,
    AgentSpec,
    ChatMessage,
    ControllerAction,
    Direction,
    TokenUsage,
)
from .base import AgentPolicy

_PATROLS: list[list[tuple[Direction, bool, bool, bool, str | None]]] = [
    # P0 (blue): heads up-right toward onion crate & chopping board
    [
        (Direction.RIGHT, False, False, False, "Grabbing onions for the first soup!"),
        (Direction.UP, True, False, False, None),
        (Direction.DOWN, False, False, False, None),
        (Direction.LEFT, True, False, False, "Putting onion on left board."),
        (Direction.NONE, False, True, False, None),
        (Direction.NONE, False, True, False, "Chopped one onion — moving to pot."),
        (Direction.UP, True, False, False, None),
        (Direction.RIGHT, False, False, True, None),
    ],
    # P1 (red): works right side near plates & pot
    [
        (Direction.LEFT, False, False, False, "I'll watch the pot and grab plates."),
        (Direction.UP, True, False, False, None),
        (Direction.DOWN, False, False, False, None),
        (Direction.LEFT, False, False, False, None),
        (Direction.UP, True, False, False, "Checking soup pot."),
        (Direction.DOWN, False, False, True, None),
        (Direction.RIGHT, False, False, False, None),
        (Direction.DOWN, False, False, False, None),
    ],
    # P2 (green): lower-left shuttle
    [
        (Direction.UP, False, False, False, "Helping shuttle from left board."),
        (Direction.RIGHT, False, False, False, None),
        (Direction.RIGHT, False, False, False, None),
        (Direction.DOWN, False, False, False, None),
        (Direction.DOWN, False, False, False, None),
        (Direction.LEFT, False, False, False, None),
        (Direction.LEFT, False, False, False, None),
        (Direction.UP, False, False, False, None),
    ],
    # P3 (yellow): lower-right runner toward serving window
    [
        (Direction.LEFT, False, False, False, "Covering serving counter at the bottom."),
        (Direction.LEFT, False, False, False, None),
        (Direction.DOWN, False, False, False, None),
        (Direction.DOWN, True, False, False, None),
        (Direction.UP, False, False, False, None),
        (Direction.UP, False, False, False, None),
        (Direction.RIGHT, False, False, False, None),
        (Direction.RIGHT, False, False, False, None),
    ],
]


class ScriptedAgent(AgentPolicy):
    """Zero-cost deterministic chef used to test the full harness & replay pipeline."""

    def __init__(self, spec: AgentSpec) -> None:
        super().__init__(spec)
        self._pattern = _PATROLS[spec.player_index % len(_PATROLS)]

    async def decide(
        self,
        *,
        tick: int,
        frame_png_b64: str,
        chat_history: list[ChatMessage],
        chat_enabled: bool,
    ) -> AgentDecision:
        t0 = time.perf_counter()
        move, pickup, chop, dash, msg = self._pattern[tick % len(self._pattern)]
        out_msg = msg if (chat_enabled and tick < len(self._pattern)) else None
        thought = f"Scripted patrol step {tick % len(self._pattern)}: move={move.value}, pickup={pickup}, chop={chop}."
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return AgentDecision(
            agent_id=self.spec.agent_id,
            player_index=self.spec.player_index,
            action=ControllerAction(
                move=move,
                pickup_drop=pickup,
                chop_throw=chop,
                dash=dash,
            ),
            message=out_msg,
            thought=thought,
            latency_ms=round(elapsed_ms, 3),
            usage=TokenUsage(),
        )
