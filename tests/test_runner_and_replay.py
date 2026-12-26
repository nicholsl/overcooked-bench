"""End-to-end tests for the parallel runner, trajectory recorder, and HTML replay."""

from __future__ import annotations

import asyncio
from pathlib import Path

from overcooked_bench.runner import run_episode
from overcooked_bench.schemas import (
    AgentSpec,
    CommunicationConfig,
    CommunicationMode,
    EnvConfig,
    EpisodeConfig,
)


def test_4agent_mock_episode_and_replay_html(tmp_path: Path):
    cfg = EpisodeConfig(
        experiment_name="pytest_4agent_replay",
        run_id="test_run_01",
        max_ticks=10,
        max_budget_usd=5.0,
        save_frames=True,
        output_dir=str(tmp_path),
        env=EnvConfig(backend="mock", kitchen_id="kitchen_1_onion_soup"),
        communication=CommunicationConfig(mode=CommunicationMode.UNRESTRICTED),
        agents=[
            AgentSpec(agent_id="chef_blue", player_index=0, chef_color="blue"),
            AgentSpec(agent_id="chef_red", player_index=1, chef_color="red"),
            AgentSpec(agent_id="chef_green", player_index=2, chef_color="green"),
            AgentSpec(agent_id="chef_yellow", player_index=3, chef_color="yellow"),
        ],
    )

    summary = asyncio.run(run_episode(cfg))
    assert summary.ticks_completed == 10
    assert summary.num_agents == 4
    assert summary.stopped_reason == "max_ticks_reached"

    run_dir = tmp_path / "test_run_01"
    assert (run_dir / "config.json").exists()
    assert (run_dir / "ticks.jsonl").exists()
    assert (run_dir / "summary.json").exists()
    assert (run_dir / "replay.html").exists()
    assert len(list((run_dir / "frames").glob("*.png"))) == 10

    html = (run_dir / "replay.html").read_text(encoding="utf-8")
    assert "data:image/png;base64," in html
    assert "Grabbing onions for the first soup!" in html
