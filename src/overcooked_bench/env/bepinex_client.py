"""HTTP client for the local BepInEx 5 Overcooked! 2 bridge plugin."""

from __future__ import annotations

import httpx

from ..schemas import (
    ControllerAction,
    EnvConfig,
    GroundTruthTelemetry,
    StepObservation,
)
from .base import OvercookedEnv


class BepInExOvercookedEnv(OvercookedEnv):
    """Talks to the in-process BepInEx 5 bridge running inside real Overcooked! 2.

    Protocol (127.0.0.1:17420):
      GET  /health -> {"status": "ok", "scene": "...", "paused": true}
      POST /reset  -> {"kitchen_id": ..., "num_players": 4} -> StepObservation JSON
      POST /step   -> {"tick_ms": 500, "actions": [...]}    -> StepObservation JSON
      POST /unpause -> restores Time.timeScale = 1 on exit
    """

    def __init__(self, config: EnvConfig, *, timeout_sec: float = 70.0) -> None:
        self.config = config
        self._client = httpx.AsyncClient(
            base_url=config.bridge_url.rstrip("/"),
            timeout=timeout_sec,
            headers={"Connection": "close"},
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        self._tick = 0

    async def health(self) -> dict:
        resp = await self._client.get("/health")
        resp.raise_for_status()
        return resp.json()

    async def engage(self, *, num_players: int = 4) -> dict:
        resp = await self._client.post("/engage", json={"num_players": num_players})
        resp.raise_for_status()
        return resp.json()

    async def restart_level(self, *, scene: str = "") -> dict:
        resp = await self._client.post("/restart-level", json={"scene": scene})
        resp.raise_for_status()
        return resp.json()

    async def auto_boot(self, *, scene: str = "s_wizard_3_1", num_players: int = 4) -> dict:
        resp = await self._client.post(
            "/auto-boot",
            json={"scene": scene, "num_players": num_players},
            timeout=65.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def set_windowed(self, *, width: int = 1280, height: int = 720) -> dict:
        resp = await self._client.post("/windowed", json={"width": width, "height": height})
        resp.raise_for_status()
        return resp.json()

    async def reset(self, *, num_players: int = 4) -> StepObservation:
        self._tick = 0
        resp = await self._client.post(
            "/reset",
            json={
                "kitchen_id": self.config.kitchen_id,
                "num_players": num_players,
            },
        )
        resp.raise_for_status()
        return self._parse_bridge_payload(resp.json())

    async def step(self, actions: dict[int, ControllerAction]) -> StepObservation:
        self._tick += 1
        payload = {
            "tick_ms": self.config.tick_duration_ms,
            "actions": [
                act.to_bridge_dict(player_index, default_move_ms=self.config.tick_duration_ms)
                for player_index, act in sorted(actions.items())
            ],
        }
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._client.post("/step", json=payload)
                resp.raise_for_status()
                return self._parse_bridge_payload(resp.json())
            except (httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    raise
                if attempt == 2:
                    raise
        raise last_exc  # pragma: no cover

    async def close(self) -> None:
        try:
            await self._client.post("/unpause")
        except httpx.HTTPError:
            pass
        finally:
            await self._client.aclose()

    def _parse_bridge_payload(self, data: dict) -> StepObservation:
        tel = data.get("telemetry", {})
        return StepObservation(
            tick=self._tick,
            frame_png_b64=data["frame_png_b64"],
            frame_width=int(data.get("frame_width", 1280)),
            frame_height=int(data.get("frame_height", 720)),
            telemetry=GroundTruthTelemetry(
                score=int(tel.get("score", 0)),
                dishes_delivered=int(tel.get("dishes_delivered", 0)),
                orders_failed=int(tel.get("orders_failed", 0)),
                game_time_sec=float(tel.get("game_time_sec", self._tick * self.config.tick_duration_ms / 1000.0)),
                time_remaining_sec=float(tel.get("time_remaining_sec", 0.0)),
                done=bool(tel.get("done", False)),
                extra=tel.get("extra", {}),
            ),
        )
