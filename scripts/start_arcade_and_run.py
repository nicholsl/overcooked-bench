"""Vote through Arcade Lobby, wait until kitchen countdown clears, and run an episode."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from overcooked_bench.cli import _load_dotenv  # noqa: E402
from overcooked_bench.runner import run_episode  # noqa: E402
from overcooked_bench.schemas import EpisodeConfig  # noqa: E402


def make_client() -> httpx.Client:
    return httpx.Client(
        base_url="http://127.0.0.1:17420",
        timeout=20.0,
        headers={"Connection": "close"},
        limits=httpx.Limits(max_keepalive_connections=0),
    )


def press_accept(c: httpx.Client) -> None:
    c.post(
        "/step",
        json={
            "tick_ms": 150,
            "actions": [
                {
                    "player_index": 0,
                    "move_x": 0.0,
                    "move_y": 0.0,
                    "pickup_drop": True,
                    "chop_throw": False,
                    "dash": False,
                }
            ],
        },
    )
    c.post("/unpause")


def main() -> None:
    _load_dotenv()
    watch_only = "--watch-only" in sys.argv
    pos_args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cfg_path = Path(pos_args[0]) if pos_args else Path("configs/live_2agent_astra_neon.json")

    with make_client() as c:
        for attempt in range(240):
            try:
                h = c.get("/health").json()
            except httpx.HTTPError:
                if attempt % 4 == 0:
                    print(f"[wait {attempt:03d}] waiting for Overcooked! 2 bridge on :17420...", flush=True)
                time.sleep(2.5)
                continue

            scene = h.get("scene", "")
            tel = h.get("telemetry", {})
            in_kitchen = bool(tel.get("extra", {}).get("in_kitchen", False))
            bound = int(h.get("bound_chefs", 0))
            gtime = float(tel.get("game_time_sec", 0.0))

            if attempt % 4 == 0 or in_kitchen:
                print(
                    f"[wait {attempt:03d}] scene={scene} in_kitchen={in_kitchen} bound_chefs={bound} gtime={gtime:.2f}s",
                    flush=True,
                )
            if in_kitchen and bound >= 2 and gtime >= 0.5:
                print("Kitchen active and countdown cleared! Launching Astra 6.3 + Gemini 4 Neon...", flush=True)
                break

            if not watch_only and scene == "Lobbies" and attempt % 2 == 0:
                print("Pressing ACCEPT in Arcade Lobby...", flush=True)
                press_accept(c)
            time.sleep(2.5)
        else:
            raise SystemExit("Timed out waiting to enter an active kitchen.")

    cfg = EpisodeConfig.model_validate_json(cfg_path.read_text(encoding="utf-8"))
    summary = asyncio.run(run_episode(cfg))
    print(summary.model_dump_json(indent=2), flush=True)


if __name__ == "__main__":
    main()
