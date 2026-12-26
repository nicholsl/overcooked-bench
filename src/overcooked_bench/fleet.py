"""Parallel multi-worker fleet orchestrator for running many teams simultaneously."""

from __future__ import annotations

import asyncio
import csv
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from .campaign import CampaignConfig, run_campaign
from .schemas import AgentSpec, CommunicationMode


class WorkerSpec(BaseModel):
    worker_id: str
    bridge_url: str
    restart_cmd: str | None = Field(
        default=None,
        description="Optional shell command to restart an unhealthy worker (e.g. 'docker restart oc2-worker-1')",
    )


class FleetJobSpec(BaseModel):
    job_id: str
    team_name: str
    kitchen: str = "s_sushi_1_2"
    target_stars: int = 3
    max_attempts: int = 3
    tick_duration_ms: int = 250
    steps_per_call: int = 2
    stagger_agents: bool = True
    sequential_turns: bool = True
    max_ticks_per_attempt: int = 760
    max_budget_per_attempt_usd: float = 12.0
    total_job_budget_usd: float = 30.0
    comm_mode: CommunicationMode = CommunicationMode.UNRESTRICTED
    debrief_rounds: int = 2
    save_frames: bool = True
    export_videos: bool = True
    agents: list[AgentSpec] = Field(default_factory=list)


class FleetConfig(BaseModel):
    fleet_name: str = "parallel_study"
    output_dir: str = "runs/fleet"
    backend: Literal["mock", "bepinex"] = "bepinex"
    total_fleet_budget_usd: float = 150.0
    max_retries_per_job: int = Field(default=2, ge=0, le=5)
    worker_health_timeout_sec: float = 60.0
    workers: list[WorkerSpec] = Field(default_factory=list)
    jobs: list[FleetJobSpec] = Field(default_factory=list)


async def _check_worker_health(bridge_url: str, timeout_sec: float = 8.0) -> bool:
    try:
        async with httpx.AsyncClient(base_url=bridge_url.rstrip("/"), timeout=timeout_sec) as client:
            resp = await client.get("/health")
            return resp.status_code == 200 and resp.json().get("status") == "ok"
    except Exception:  # noqa: BLE001
        return False


async def _ensure_worker_healthy(worker: WorkerSpec, *, timeout_sec: float = 60.0) -> bool:
    if await _check_worker_health(worker.bridge_url):
        return True
    if not worker.restart_cmd:
        return False

    print(f"[fleet] Worker {worker.worker_id} unhealthy; running restart_cmd: {worker.restart_cmd}", flush=True)
    proc = await asyncio.to_thread(
        subprocess.run,
        worker.restart_cmd,
        shell=True,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(f"[fleet] Worker {worker.worker_id} restart_cmd failed ({proc.returncode}): {proc.stderr[:200]}", flush=True)

    deadline = asyncio.get_event_loop().time() + timeout_sec
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(2.5)
        if await _check_worker_health(worker.bridge_url):
            print(f"[fleet] Worker {worker.worker_id} recovered!", flush=True)
            return True
    return False


def _write_fleet_outputs(fleet_dir: Path, cfg: FleetConfig, results: list[dict[str, Any]]) -> None:
    csv_path = fleet_dir / "fleet_leaderboard.csv"
    fieldnames = [
        "job_id",
        "team_name",
        "kitchen",
        "comm_mode",
        "worker_id",
        "status",
        "attempts_completed",
        "best_score",
        "best_stars",
        "total_dishes",
        "total_fires",
        "total_chats",
        "total_parse_errors",
        "total_cost_usd",
        "campaign_dir",
        "error",
    ]
    sorted_rows = sorted(
        results,
        key=lambda r: (-int(r.get("best_score", 0)), -int(r.get("best_stars", 0)), r.get("job_id", "")),
    )
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in sorted_rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})

    total_cost = sum(float(r.get("total_cost_usd", 0.0)) for r in results)
    lines = [
        f"# Fleet Leaderboard: {cfg.fleet_name}",
        "",
        f"- **Backend:** `{cfg.backend}` | **Workers:** `{len(cfg.workers)}` | **Jobs Finished:** `{len(results)}/{len(cfg.jobs)}`",
        f"- **Total Spend:** `${total_cost:.2f}` / `${cfg.total_fleet_budget_usd:.2f}`",
        "",
        "| Rank | Team | Kitchen | Mode | Status | Attempts | Best Score | Stars | Dishes | Fires | Chats | Cost |",
        "|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for rank, r in enumerate(sorted_rows, start=1):
        lines.append(
            f"| {rank} | `{r['team_name']}` | `{r['kitchen']}` | `{r['comm_mode']}` | `{r['status']}` | "
            f"{r['attempts_completed']} | **{r['best_score']}** | {r['best_stars']}★ | "
            f"{r['total_dishes']} | {r['total_fires']} | {r['total_chats']} | ${float(r['total_cost_usd']):.2f} |"
        )
    (fleet_dir / "fleet_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (fleet_dir / "fleet_summary.json").write_text(
        json.dumps({"fleet_name": cfg.fleet_name, "total_cost_usd": round(total_cost, 4), "results": sorted_rows}, indent=2),
        encoding="utf-8",
    )


async def run_fleet(cfg: FleetConfig) -> Path:
    if not cfg.workers:
        raise ValueError("FleetConfig.workers must contain at least one worker")
    if not cfg.jobs:
        raise ValueError("FleetConfig.jobs must contain at least one job")

    fleet_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + cfg.fleet_name
    fleet_dir = Path(cfg.output_dir) / fleet_id
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet_config.json").write_text(cfg.model_dump_json(indent=2), encoding="utf-8")

    worker_queue: asyncio.Queue[WorkerSpec] = asyncio.Queue()
    for w in cfg.workers:
        worker_queue.put_nowait(w)

    budget_lock = asyncio.Lock()
    results_lock = asyncio.Lock()
    spent_usd = 0.0
    results: list[dict[str, Any]] = []

    async def _execute_job(job: FleetJobSpec) -> None:
        nonlocal spent_usd
        worker = await worker_queue.get()
        campaign_dir: Path | None = None
        last_err: str | None = None
        status = "failed"
        summary_data: dict[str, Any] = {}

        try:
            async with budget_lock:
                remaining_fleet = cfg.total_fleet_budget_usd - spent_usd
            if remaining_fleet < 0.25:
                status = "skipped_budget_limit"
            else:
                job_budget = min(job.total_job_budget_usd, remaining_fleet)
                camp_cfg = CampaignConfig(
                    campaign_name=job.job_id,
                    output_dir=str(fleet_dir),
                    backend=cfg.backend,
                    bridge_url=worker.bridge_url,
                    kitchen=job.kitchen,
                    target_stars=job.target_stars,
                    max_attempts=job.max_attempts,
                    tick_duration_ms=job.tick_duration_ms,
                    steps_per_call=job.steps_per_call,
                    stagger_agents=job.stagger_agents,
                    sequential_turns=job.sequential_turns,
                    max_ticks_per_attempt=job.max_ticks_per_attempt,
                    max_budget_per_attempt_usd=min(job.max_budget_per_attempt_usd, job_budget),
                    total_campaign_budget_usd=job_budget,
                    comm_mode=job.comm_mode,
                    debrief_rounds=job.debrief_rounds,
                    save_frames=job.save_frames,
                    export_videos=job.export_videos,
                    agents=job.agents,
                )

                for retry in range(cfg.max_retries_per_job + 1):
                    if cfg.backend == "bepinex":
                        ok = await _ensure_worker_healthy(
                            worker, timeout_sec=cfg.worker_health_timeout_sec
                        )
                        if not ok:
                            last_err = f"worker {worker.worker_id} ({worker.bridge_url}) unreachable"
                            continue

                    try:
                        print(
                            f"[fleet] Dispatching job={job.job_id} ({job.team_name}) -> worker={worker.worker_id} "
                            f"(try {retry + 1}/{cfg.max_retries_per_job + 1}, resume={campaign_dir is not None})",
                            flush=True,
                        )
                        campaign_dir = await run_campaign(camp_cfg, resume_from_dir=campaign_dir)
                        summ_path = campaign_dir / "campaign_summary.json"
                        if summ_path.exists():
                            summary_data = json.loads(summ_path.read_text(encoding="utf-8"))
                        status = str(summary_data.get("status", "completed"))
                        last_err = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        last_err = f"{type(exc).__name__}: {exc}"
                        print(
                            f"[fleet] Job {job.job_id} on {worker.worker_id} failed (try {retry + 1}): {last_err}",
                            flush=True,
                        )
                        # Find partial campaign dir so next retry resumes instead of replaying!
                        if campaign_dir is None:
                            matches = sorted(fleet_dir.glob(f"*_{job.job_id}"))
                            if matches:
                                campaign_dir = matches[-1]
                        await asyncio.sleep(2.0)

            job_cost = float(summary_data.get("total_cost_usd", 0.0))
            async with budget_lock:
                spent_usd += job_cost

            attempts = summary_data.get("attempts", [])
            row = {
                "job_id": job.job_id,
                "team_name": job.team_name,
                "kitchen": job.kitchen,
                "comm_mode": job.comm_mode.value,
                "worker_id": worker.worker_id,
                "status": status,
                "attempts_completed": len(attempts),
                "best_score": int(summary_data.get("best_score", 0)),
                "best_stars": int(summary_data.get("best_stars", 0)),
                "total_dishes": sum(int(a.get("dishes_delivered", 0)) for a in attempts),
                "total_fires": sum(int(a.get("hidden_metrics", {}).get("fire_ticks", 0)) for a in attempts),
                "total_chats": sum(int(a.get("hidden_metrics", {}).get("chat_messages", 0)) for a in attempts),
                "total_parse_errors": sum(int(a.get("hidden_metrics", {}).get("parse_errors", 0)) for a in attempts),
                "total_cost_usd": round(job_cost, 4),
                "campaign_dir": str(campaign_dir) if campaign_dir else "",
                "error": last_err or "",
            }
            async with results_lock:
                results.append(row)
                _write_fleet_outputs(fleet_dir, cfg, results)
                print(
                    f"[fleet] Finished {job.job_id}: status={status} best_score={row['best_score']} "
                    f"({row['best_stars']}★) cost=${job_cost:.2f}",
                    flush=True,
                )
        finally:
            worker_queue.put_nowait(worker)

    await asyncio.gather(*(_execute_job(job) for job in cfg.jobs))
    return fleet_dir
