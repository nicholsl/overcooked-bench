"""Unattended multi-condition batch runner and hidden-telemetry analyzer."""

from __future__ import annotations

import asyncio
import csv
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .env import BepInExOvercookedEnv
from .runner import run_episode
from .schemas import (
    AgentSpec,
    CommunicationConfig,
    CommunicationMode,
    EnvConfig,
    EpisodeConfig,
)
from .video import export_run_mp4


class SweepConfig(BaseModel):
    sweep_name: str = "study_sweep"
    output_dir: str = "runs/sweeps"
    bridge_url: str = "http://127.0.0.1:17420"
    kitchens: list[str] = Field(default_factory=lambda: ["s_sushi_1_2"])
    comm_modes: list[CommunicationMode] = Field(
        default_factory=lambda: [CommunicationMode.UNRESTRICTED, CommunicationMode.SILENT]
    )
    repetitions: int = 1
    tick_duration_ms: int = 250
    steps_per_call: int = 1
    stagger_agents: bool = False
    max_ticks: int = 100
    max_budget_per_episode_usd: float = 3.0
    total_sweep_budget_usd: float = 15.0
    save_frames: bool = True
    export_videos: bool = False
    agents: list[AgentSpec] = Field(default_factory=list)


def compute_run_metrics(run_dir: Path) -> dict[str, Any]:
    """Extract automated research metrics from hidden telemetry + chat logs."""
    ticks_path = run_dir / "ticks.jsonl"
    summary_path = run_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}

    ticks: list[dict[str, Any]] = []
    if ticks_path.exists():
        with ticks_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    ticks.append(json.loads(line))

    chat_count = 0
    fire_ticks = 0
    burn_ticks = 0
    parse_errors = 0
    prev_pos: dict[int, tuple[float, float]] = {}
    dist_by_slot: dict[int, float] = {}
    mean_x_by_slot: dict[int, list[float]] = {}
    held_counts: dict[str, int] = {}

    for rec in ticks:
        chat_count += sum(1 for m in rec.get("messages_sent", []) if m.get("delivered", True))
        for dec in rec.get("decisions", []):
            if dec.get("parse_error"):
                parse_errors += 1

        extra = rec.get("telemetry", {}).get("extra", {})
        if int(extra.get("fires_active", 0)) > 0:
            fire_ticks += 1
        if int(extra.get("burning_pots", 0)) > 0:
            burn_ticks += 1

        raw_chefs = extra.get("chefs", [])
        chef_items = raw_chefs.values() if isinstance(raw_chefs, dict) else raw_chefs
        for c in chef_items:
            if not isinstance(c, dict):
                continue
            slot = int(c.get("slot", 0))
            x = float(c.get("x", 0.0))
            z = float(c.get("z", 0.0))
            if slot in prev_pos:
                px, pz = prev_pos[slot]
                dist_by_slot[slot] = dist_by_slot.get(slot, 0.0) + math.hypot(x - px, z - pz)
            prev_pos[slot] = (x, z)
            mean_x_by_slot.setdefault(slot, []).append(x)
            held = str(c.get("held") or "").strip()
            if held:
                held_counts[held] = held_counts.get(held, 0) + 1

    # Spatial separation between chef mean X positions (simple specialization proxy)
    mean_xs = [sum(xs) / len(xs) for xs in mean_x_by_slot.values() if xs]
    spatial_spread_x = round(max(mean_xs) - min(mean_xs), 2) if len(mean_xs) >= 2 else 0.0

    return {
        "run_id": summary.get("run_id", run_dir.name),
        "experiment_name": summary.get("experiment_name", ""),
        "kitchen": summary.get("kitchen_id", ""),
        "comm_mode": summary.get("comm_mode", ""),
        "num_agents": summary.get("num_agents", 0),
        "ticks_completed": summary.get("ticks_completed", len(ticks)),
        "final_score": summary.get("final_score", 0),
        "dishes_delivered": summary.get("dishes_delivered", 0),
        "orders_failed": summary.get("orders_failed", 0),
        "chat_messages": chat_count,
        "fire_ticks": fire_ticks,
        "burn_ticks": burn_ticks,
        "parse_errors": parse_errors,
        "spatial_spread_x": spatial_spread_x,
        "total_distance_tiles": round(sum(dist_by_slot.values()), 2),
        "top_held_items": ",".join(
            f"{k}:{v}" for k, v in sorted(held_counts.items(), key=lambda kv: -kv[1])[:5]
        ),
        "total_cost_usd": summary.get("total_cost_usd", 0.0),
        "total_wall_sec": summary.get("total_wall_sec", 0.0),
        "stopped_reason": summary.get("stopped_reason", ""),
    }


async def _prepare_live_kitchen(
    bridge_url: str,
    scene: str,
    num_players: int,
    *,
    timeout_sec: float = 90.0,
) -> None:
    env = BepInExOvercookedEnv(EnvConfig(backend="bepinex", bridge_url=bridge_url))
    try:
        await env.set_windowed(width=1280, height=720)
        health = await env.health()
        current_scene = str(health.get("scene", ""))
        in_kitchen = bool(health.get("telemetry", {}).get("extra", {}).get("in_kitchen", False))

        if not in_kitchen or current_scene in ("StartScreen", "Lobbies", "Loading", ""):
            await env.auto_boot(scene=scene, num_players=num_players)
        else:
            await env.engage(num_players=num_players)
            # If reloading the exact same scene, bounce cleanly via a fast neutral kitchen first
            if current_scene == scene:
                bounce = "s_sushi_1_3" if scene != "s_sushi_1_3" else "s_sushi_1_2"
                await env.restart_level(scene=bounce)
                bounce_deadline = asyncio.get_event_loop().time() + 25.0
                while asyncio.get_event_loop().time() < bounce_deadline:
                    await asyncio.sleep(1.5)
                    try:
                        bh = await env.health()
                        if bh.get("scene") == bounce:
                            break
                    except Exception:  # noqa: BLE001
                        pass
            await env.restart_level(scene=scene)

        deadline = asyncio.get_event_loop().time() + timeout_sec
        while asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(1.5)
            try:
                h = await env.health()
            except Exception:  # noqa: BLE001
                continue
            tel = h.get("telemetry", {})
            extra = tel.get("extra", {})
            if (
                h.get("scene") == scene
                and extra.get("in_kitchen")
                and int(h.get("bound_chefs", 0)) >= num_players
                and float(tel.get("game_time_sec", 0.0)) > 0.3
            ):
                return
        raise TimeoutError(f"Timed out waiting for scene '{scene}' with {num_players} bound chefs")
    finally:
        await env.close()


async def run_sweep(cfg: SweepConfig) -> Path:
    sweep_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + cfg.sweep_name
    sweep_dir = Path(cfg.output_dir) / sweep_id
    sweep_dir.mkdir(parents=True, exist_ok=True)
    (sweep_dir / "sweep_config.json").write_text(cfg.model_dump_json(indent=2), encoding="utf-8")

    rows: list[dict[str, Any]] = []
    cumulative_cost = 0.0
    csv_path = sweep_dir / "sweep_results.csv"

    conditions = [
        (kitchen, mode, rep)
        for kitchen in cfg.kitchens
        for mode in cfg.comm_modes
        for rep in range(1, cfg.repetitions + 1)
    ]

    for idx, (kitchen, mode, rep) in enumerate(conditions, start=1):
        if cumulative_cost >= cfg.total_sweep_budget_usd:
            print(
                f"[sweep] Stopping early: cumulative cost ${cumulative_cost:.2f} >= cap ${cfg.total_sweep_budget_usd:.2f}",
                flush=True,
            )
            break

        print(
            f"\n[sweep {idx}/{len(conditions)}] kitchen={kitchen} comm={mode.value} rep={rep}/{cfg.repetitions}",
            flush=True,
        )
        await _prepare_live_kitchen(cfg.bridge_url, kitchen, len(cfg.agents))

        remaining_budget = max(0.05, cfg.total_sweep_budget_usd - cumulative_cost)
        ep_budget = min(cfg.max_budget_per_episode_usd, remaining_budget)
        ep_cfg = EpisodeConfig(
            experiment_name=f"{cfg.sweep_name}_{kitchen}_{mode.value}_r{rep}",
            max_ticks=cfg.max_ticks,
            max_budget_usd=ep_budget,
            save_frames=cfg.save_frames,
            output_dir=str(sweep_dir),
            env=EnvConfig(
                backend="bepinex",
                kitchen_id=kitchen,
                tick_duration_ms=cfg.tick_duration_ms,
                steps_per_call=cfg.steps_per_call,
                stagger_agents=cfg.stagger_agents,
                bridge_url=cfg.bridge_url,
            ),
            communication=CommunicationConfig(mode=mode),
            agents=cfg.agents,
        )
        summary = await run_episode(ep_cfg)
        cumulative_cost += summary.total_cost_usd

        run_dir = sweep_dir / summary.run_id
        if cfg.export_videos:
            try:
                export_run_mp4(run_dir)
            except Exception as exc:  # noqa: BLE001
                print(f"[sweep] video export skipped ({exc})", flush=True)

        metrics = compute_run_metrics(run_dir)
        metrics["kitchen"] = kitchen
        metrics["rep"] = rep
        rows.append(metrics)

        # Write incremental CSV + JSON after every completed game
        if rows:
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
            (sweep_dir / "sweep_summary.json").write_text(
                json.dumps(
                    {
                        "sweep_id": sweep_id,
                        "completed_episodes": len(rows),
                        "total_cost_usd": round(cumulative_cost, 6),
                        "results": rows,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

    return sweep_dir
