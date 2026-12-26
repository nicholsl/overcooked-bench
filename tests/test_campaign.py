"""Unit tests for Campaign mode, Couch Debrief conversational context, and 1-2-3-4 staggering."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from overcooked_bench.agents.llm_agent import LLMAgent
from overcooked_bench.agents.prompts import build_system_prompt
from overcooked_bench.campaign import CampaignConfig, run_campaign
from overcooked_bench.schemas import AgentSpec


def test_four_step_stagger_prompt_schema() -> None:
    spec = AgentSpec(
        agent_id="blue_helium",
        player_index=0,
        chef_color="blue",
        provider="openrouter",
        model="google/gemini-helium",
    )
    prompt = build_system_prompt(
        spec, chat_enabled=True, num_agents=4, tick_duration_ms=200, steps_per_call=4
    )
    assert "4 consecutive 200 ms controller steps (800 ms total)" in prompt
    assert "Include exactly 4 objects in `steps`" in prompt
    assert prompt.count('"pickup_drop": false') == 4


def test_pre_round_dialogue_builds_alternating_turns() -> None:
    spec_red = AgentSpec(
        agent_id="red_helium",
        player_index=1,
        chef_color="red",
        provider="openrouter",
        model="google/gemini-helium",
    )
    dialogue = [
        {"round": 1, "agent_id": "blue_helium", "chef_color": "blue", "message": "Stove burned!"},
        {"round": 1, "agent_id": "red_helium", "chef_color": "red", "message": "I'll watch fish."},
        {"round": 1, "agent_id": "green_helium", "chef_color": "green", "message": "I'll tend rice."},
        {"round": 2, "agent_id": "blue_helium", "chef_color": "blue", "message": "Don't cover crates!"},
        {"round": 2, "agent_id": "red_helium", "chef_color": "red", "message": "Deal, plating on top counters."},
        {"round": 2, "agent_id": "green_helium", "chef_color": "green", "message": "Sounds good."},
    ]
    ag = LLMAgent(
        spec_red,
        num_agents=4,
        tick_duration_ms=200,
        steps_per_call=4,
        pre_round_summary="Previous attempt: Score 206 (1/3★).",
        pre_round_dialogue=dialogue,
    )
    turns, trailing = ag.build_pre_round_turns()
    # Strictly alternates user -> assistant -> user -> assistant
    assert [r for r, _ in turns] == ["user", "assistant", "user", "assistant"]
    assert "Score 206" in turns[0][1]
    assert "Stove burned!" in turns[0][1]
    assert turns[1][1] == "I'll watch fish."
    assert "I'll tend rice." in turns[2][1]
    assert "Don't cover crates!" in turns[2][1]
    assert turns[3][1] == "Deal, plating on top counters."
    assert "Sounds good." in trailing
    assert "flexible starting plan" in trailing


def test_campaign_runs_multiple_attempts_with_conversational_debrief(tmp_path: Path) -> None:
    cfg = CampaignConfig(
        campaign_name="unit_test_campaign",
        output_dir=str(tmp_path),
        backend="mock",
        kitchen="kitchen_1_onion_soup",
        target_stars=3,
        star_thresholds_fallback=[100, 200, 300],
        max_attempts=2,
        tick_duration_ms=200,
        steps_per_call=4,
        stagger_agents=True,
        max_ticks_per_attempt=8,
        max_budget_per_attempt_usd=5.0,
        total_campaign_budget_usd=10.0,
        save_frames=True,
        export_videos=False,
        agents=[
            AgentSpec(agent_id="blue", player_index=0, chef_color="blue", provider="scripted"),
            AgentSpec(agent_id="red", player_index=1, chef_color="red", provider="scripted"),
            AgentSpec(agent_id="green", player_index=2, chef_color="green", provider="scripted"),
            AgentSpec(agent_id="yellow", player_index=3, chef_color="yellow", provider="scripted"),
        ],
    )
    campaign_dir = asyncio.run(run_campaign(cfg))
    summary = json.loads((campaign_dir / "campaign_summary.json").read_text(encoding="utf-8"))
    assert len(summary["attempts"]) == 2
    assert len(summary["debriefs"]) == 1
    assert summary["attempts"][0]["pre_round_dialogue_turns"] == 0
    assert summary["attempts"][1]["pre_round_dialogue_turns"] == 8  # 4 agents x 2 rounds
    assert summary["attempts"][1]["playbook_used"] is None  # system prompt stays pure
    assert (campaign_dir / "debrief_after_attempt_01.json").exists()
    assert (campaign_dir / "campaign_report.md").exists()

    # Verify campaign --resume continues from attempt 3 without redoing attempts 1-2
    cfg_more = cfg.model_copy(update={"max_attempts": 3})
    resumed_dir = asyncio.run(run_campaign(cfg_more, resume_from_dir=campaign_dir))
    assert resumed_dir == campaign_dir
    summary2 = json.loads((campaign_dir / "campaign_summary.json").read_text(encoding="utf-8"))
    assert len(summary2["attempts"]) == 3
    assert summary2["attempts"][2]["attempt"] == 3
