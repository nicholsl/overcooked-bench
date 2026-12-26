"""CLI entrypoint for running episodes, estimating costs, and checking the BepInEx bridge."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path


def _load_dotenv() -> None:
    """Load key=value pairs from .env in cwd or project root if not already set."""
    for candidate in (Path.cwd() / ".env", Path(__file__).resolve().parents[2] / ".env"):
        if not candidate.is_file():
            continue
        for raw in candidate.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val

from .campaign import CampaignConfig, run_campaign
from .env import BepInExOvercookedEnv
from .fleet import FleetConfig, run_fleet
from .pricing import estimate_study_cost
from .replay import build_replay_html
from .runner import run_episode
from .schemas import EnvConfig, EpisodeConfig
from .sweep import SweepConfig, run_sweep
from .video import export_run_mp4


def _cmd_run(args: argparse.Namespace) -> None:
    resume_dir = Path(args.resume) if args.resume else None
    cfg_path = (
        resume_dir / "config.json"
        if (resume_dir is not None and (resume_dir / "config.json").exists() and not args.config)
        else Path(args.config)
    )
    cfg = EpisodeConfig.model_validate_json(cfg_path.read_text(encoding="utf-8"))
    if args.max_ticks is not None:
        cfg.max_ticks = args.max_ticks
    if args.output_dir is not None:
        cfg.output_dir = args.output_dir
    if args.backend is not None:
        cfg.env.backend = args.backend

    summary = asyncio.run(run_episode(cfg, resume_from_dir=resume_dir))
    print(summary.model_dump_json(indent=2))


def _cmd_replay(args: argparse.Namespace) -> None:
    out = build_replay_html(Path(args.run_dir))
    print(f"Wrote replay viewer to {out}")


def _cmd_export_video(args: argparse.Namespace) -> None:
    out_path = Path(args.out) if args.out else None
    out = export_run_mp4(Path(args.run_dir), output_path=out_path, speed=args.speed)
    print(f"Wrote MP4 video to {out} ({out.stat().st_size:,} bytes)")


def _cmd_sweep(args: argparse.Namespace) -> None:
    cfg = SweepConfig.model_validate_json(Path(args.config).read_text(encoding="utf-8"))
    sweep_dir = asyncio.run(run_sweep(cfg))
    print(f"Sweep complete: {sweep_dir}")


def _cmd_campaign(args: argparse.Namespace) -> None:
    resume_dir = Path(args.resume) if args.resume else None
    cfg_path = (
        resume_dir / "campaign_config.json"
        if (resume_dir is not None and (resume_dir / "campaign_config.json").exists() and not args.config)
        else Path(args.config)
    )
    cfg = CampaignConfig.model_validate_json(cfg_path.read_text(encoding="utf-8"))
    campaign_dir = asyncio.run(run_campaign(cfg, resume_from_dir=resume_dir))
    print(f"Campaign complete: {campaign_dir}")


def _cmd_fleet(args: argparse.Namespace) -> None:
    cfg = FleetConfig.model_validate_json(Path(args.config).read_text(encoding="utf-8"))
    fleet_dir = asyncio.run(run_fleet(cfg))
    print(f"Fleet complete: {fleet_dir}")


def _cmd_estimate(args: argparse.Namespace) -> None:
    est = estimate_study_cost(
        args.model,
        num_agents=args.agents,
        num_games=args.games,
        avg_input_tokens=args.input_tokens,
        avg_output_tokens=args.output_tokens,
    )
    print(json.dumps(est, indent=2))


def _cmd_check_bridge(args: argparse.Namespace) -> None:
    async def _probe() -> None:
        env = BepInExOvercookedEnv(EnvConfig(backend="bepinex", bridge_url=args.url))
        try:
            health = await env.health()
            print(json.dumps(health, indent=2))
        finally:
            await env.close()

    asyncio.run(_probe())


def _cmd_engage(args: argparse.Namespace) -> None:
    async def _go() -> None:
        env = BepInExOvercookedEnv(EnvConfig(backend="bepinex", bridge_url=args.url))
        try:
            res = await env.engage(num_players=args.players)
            print(json.dumps(res, indent=2))
        finally:
            await env.close()

    asyncio.run(_go())


def _cmd_restart(args: argparse.Namespace) -> None:
    async def _go() -> None:
        env = BepInExOvercookedEnv(EnvConfig(backend="bepinex", bridge_url=args.url))
        try:
            res = await env.restart_level(scene=args.scene)
            print(json.dumps(res, indent=2))
        finally:
            await env.close()

    asyncio.run(_go())


def _cmd_snap(args: argparse.Namespace) -> None:
    import base64

    async def _go() -> None:
        env = BepInExOvercookedEnv(EnvConfig(backend="bepinex", bridge_url=args.url))
        try:
            obs = await env.reset(num_players=1)
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(base64.b64decode(obs.frame_png_b64))
            print(f"Saved {obs.frame_width}x{obs.frame_height} PNG to {out} ({out.stat().st_size} bytes)")
        finally:
            await env.close()

    asyncio.run(_go())


def main() -> None:
    _load_dotenv()
    parser = argparse.ArgumentParser(prog="overcooked-bench")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run an evaluation episode from a JSON config")
    p_run.add_argument("config", nargs="?", default="", help="Path to EpisodeConfig JSON file (optional with --resume)")
    p_run.add_argument("--resume", type=str, default=None, help="Resume an interrupted run directory from its ticks.jsonl")
    p_run.add_argument("--max-ticks", type=int, default=None)
    p_run.add_argument("--output-dir", type=str, default=None)
    p_run.add_argument("--backend", choices=["mock", "bepinex"], default=None)
    p_run.set_defaults(func=_cmd_run)

    p_rep = sub.add_parser("replay", help="Rebuild replay.html for a recorded run directory")
    p_rep.add_argument("run_dir", help="Path to recorded run directory")
    p_rep.set_defaults(func=_cmd_replay)

    p_vid = sub.add_parser("export-video", help="Export a recorded run directory to a broadcast MP4 video")
    p_vid.add_argument("run_dir", help="Path to recorded run directory")
    p_vid.add_argument("--out", default=None, help="Output MP4 path (default: <run_dir>/demo.mp4)")
    p_vid.add_argument("--speed", type=float, default=0.75, help="Playback speed multiplier (1.0 = real-time)")
    p_vid.set_defaults(func=_cmd_export_video)

    p_swp = sub.add_parser("sweep", help="Run an unattended multi-condition sweep from a SweepConfig JSON")
    p_swp.add_argument("config", help="Path to SweepConfig JSON file")
    p_swp.set_defaults(func=_cmd_sweep)

    p_cmp = sub.add_parser("campaign", help="Run a multi-attempt 3-star campaign with between-rounds couch debrief")
    p_cmp.add_argument("config", nargs="?", default="", help="Path to CampaignConfig JSON file (optional with --resume)")
    p_cmp.add_argument("--resume", type=str, default=None, help="Resume an existing campaign directory from campaign_summary.json")
    p_cmp.set_defaults(func=_cmd_campaign)

    p_flt = sub.add_parser("fleet", help="Run many teams in parallel across a fleet of Overcooked! 2 workers")
    p_flt.add_argument("config", help="Path to FleetConfig JSON file")
    p_flt.set_defaults(func=_cmd_fleet)

    p_est = sub.add_parser("estimate-cost", help="Estimate API cost for a study design")
    p_est.add_argument("--model", default="claude-sonnet-5-5")
    p_est.add_argument("--agents", type=int, default=4)
    p_est.add_argument("--games", type=int, default=120)
    p_est.add_argument("--input-tokens", type=int, default=2500)
    p_est.add_argument("--output-tokens", type=int, default=250)
    p_est.set_defaults(func=_cmd_estimate)

    p_chk = sub.add_parser("check-bridge", help="Check local BepInEx 5 Overcooked! 2 bridge")
    p_chk.add_argument("--url", default="http://127.0.0.1:17420")
    p_chk.set_defaults(func=_cmd_check_bridge)

    p_eng = sub.add_parser("engage-players", help="Expose and engage N virtual controllers in Overcooked! 2")
    p_eng.add_argument("--players", type=int, default=4)
    p_eng.add_argument("--url", default="http://127.0.0.1:17420")
    p_eng.set_defaults(func=_cmd_engage)

    p_rst = sub.add_parser("restart-level", help="Restart current (or specified) Overcooked! 2 kitchen")
    p_rst.add_argument("--scene", default="")
    p_rst.add_argument("--url", default="http://127.0.0.1:17420")
    p_rst.set_defaults(func=_cmd_restart)

    p_snap = sub.add_parser("snap", help="Capture one live PNG screenshot from Overcooked! 2 and unpause")
    p_snap.add_argument("--out", default="runs/live_snap.png")
    p_snap.add_argument("--url", default="http://127.0.0.1:17420")
    p_snap.set_defaults(func=_cmd_snap)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
