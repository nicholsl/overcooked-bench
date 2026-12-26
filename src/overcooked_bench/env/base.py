"""Abstract interface shared by the mock kitchen and the real Overcooked! 2 bridge."""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..schemas import ControllerAction, StepObservation


class OvercookedEnv(ABC):
    """Pause-and-step environment yielding clean screenshots + private eval telemetry."""

    @abstractmethod
    async def reset(self, *, num_players: int = 4) -> StepObservation:
        """Start or restart the level, pause at t=0, and return the initial screenshot."""

    @abstractmethod
    async def step(
        self, actions: dict[int, ControllerAction]
    ) -> StepObservation:
        """Apply controller actions for player indices, advance 1 tick (e.g. 500 ms), re-pause."""

    @abstractmethod
    async def close(self) -> None:
        """Release resources / unpause cleanly if needed."""
