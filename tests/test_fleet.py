"""Unit tests for parallel multi-worker Fleet orchestrator."""

from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path

from overcooked_bench.fleet import FleetConfig, FleetJobSpec, WorkerSpec, run_fleet
from overcooked_bench.schemas import AgentSpec, CommunicationMode


def _make_job(job_id: str, team_name: str, comm: CommunicationMode = CommunicationMode.UNRESTRICTED) -> FleetJobSpec:
    return FleetJobSpec(
        job_id=job_id,
        team_name=team_name,
        kitchen="kitchen_1_onion_soup",
        target_stars=3,
        max_attempts=1,
        tick_duration_ms=250,
        steps_per_call=2,
        stagger_agents=True,
        sequential_turns=True,
        max_ticks_per_attempt=4,
        max_budget_per_attempt_usd=2.0,
        total_job_budget_usd=4.0,
        comm_mode=comm,
        save_frames=False,
        export_videos=False,
        agents=[
            AgentSpec(agent_id="blue", player_index=0, chef_color="blue", provider="scripted"),
            AgentSpec(agent_id="red", player_index=1, chef_color="red", provider="scripted"),
        ],
    )


def test_fleet_runs_jobs_across_worker_pool_and_writes_leaderboard(tmp_path: Path) -> None:
    cfg = FleetConfig(
        fleet_name="unit_fleet",
        output_dir=str(tmp_path),
        backend="mock",
        total_fleet_budget_usd=20.0,
        max_retries_per_job=1,
        workers=[
            WorkerSpec(worker_id="w1", bridge_url="http://127.0.0.1:17421"),
            WorkerSpec(worker_id="w2", bridge_url="http://127.0.0.1:17422"),
        ],
        jobs=[
            _make_job("team_a", "Team Alpha (Chat)", CommunicationMode.UNRESTRICTED),
            _make_job("team_b", "Team Beta (Silent)", CommunicationMode.SILENT),
            _make_job("team_c", "Team Gamma (Chat)", CommunicationMode.UNRESTRICTED),
        ],
    )

    fleet_dir = asyncio.run(run_fleet(cfg))
    assert (fleet_dir / "fleet_report.md").exists()
    assert (fleet_dir / "fleet_summary.json").exists()
    csv_path = fleet_dir / "fleet_leaderboard.csv"
    assert csv_path.exists()

    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 3
    assert {r["job_id"] for r in rows} == {"team_a", "team_b", "team_c"}
    assert all(r["status"] == "max_attempts_completed" for r in rows)
    # Both workers should be used across 3 jobs
    assert {r["worker_id"] for r in rows} == {"w1", "w2"}

    summary = json.loads((fleet_dir / "fleet_summary.json").read_text(encoding="utf-8"))
    assert len(summary["results"]) == 3
