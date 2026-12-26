"""Abstract interface for independent Overcooked! 2 agents."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..schemas import AgentDecision, AgentSpec, ChatMessage


class AgentPolicy(ABC):
    """Receives ONLY the screenshot + optional team chat and outputs controller buttons."""

    def __init__(self, spec: AgentSpec) -> None:
        self.spec = spec

    @abstractmethod
    async def decide(
        self,
        *,
        tick: int,
        frame_png_b64: str,
        chat_history: list[ChatMessage],
        chat_enabled: bool,
    ) -> AgentDecision:
        """Choose controller buttons (and optional chat message) for the next 500 ms tick."""

    async def close(self) -> None:
        return None
