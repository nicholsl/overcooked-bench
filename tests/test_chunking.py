"""Tests for 2-step action chunking and persistent chat visibility."""

from overcooked_bench.agents.llm_agent import parse_decision_chunk_json
from overcooked_bench.chat import CommunicationBus
from overcooked_bench.schemas import CommunicationConfig, CommunicationMode, Direction


def test_parse_two_step_chunk() -> None:
    raw = """
    {
      "thought": "Grab fish then move up to board.",
      "steps": [
        {"move": "down", "move_ms": 100, "pickup_drop": true, "chop_throw": false, "dash": false},
        {"move": "up", "move_ms": 250, "pickup_drop": false, "chop_throw": false, "dash": true}
      ],
      "notes": "Fish crate is center middle.",
      "message": "Getting fish!"
    }
    """
    actions, msg, thought, notes, err = parse_decision_chunk_json(raw, steps_per_call=2)
    assert err is None
    assert len(actions) == 2
    assert actions[0].move == Direction.DOWN
    assert actions[0].move_ms == 100
    assert actions[0].pickup_drop is True
    assert actions[1].move == Direction.UP
    assert actions[1].move_ms == 250
    assert actions[1].dash is True
    assert msg == "Getting fish!"
    assert notes == "Fish crate is center middle."
    assert "Grab fish" in (thought or "")


def test_parse_chunk_graceful_fallback_to_single_step() -> None:
    raw = '{"thought":"fallback","move":"left","move_ms":150,"pickup_drop":true,"message":null}'
    actions, msg, thought, notes, err = parse_decision_chunk_json(raw, steps_per_call=2)
    assert err is None
    assert len(actions) == 2
    assert actions[0].move == Direction.LEFT
    assert actions[0].pickup_drop is True
    assert actions[1].move == Direction.NONE
    assert msg is None
    assert notes is None


def test_persistent_chat_window() -> None:
    bus = CommunicationBus(
        CommunicationConfig(
            mode=CommunicationMode.UNRESTRICTED,
            history_ticks_visible=10,
            max_messages_visible=5,
        )
    )
    bus.post(tick=0, game_time_sec=0.5, sender_id="blue", sender_color="blue", raw_text="I do rice")
    bus.post(tick=1, game_time_sec=1.0, sender_id="red", sender_color="red", raw_text="I do fish")
    # Even 100 ticks later, the early role agreement stays visible!
    visible = bus.visible_messages(current_tick=100)
    assert [m.text for m in visible] == ["I do rice", "I do fish"]


def test_staggered_runner_phases(tmp_path) -> None:
    import asyncio
    from overcooked_bench import runner
    from overcooked_bench.agents.base import AgentPolicy
    from overcooked_bench.schemas import (
        AgentDecision,
        AgentSpec,
        ControllerAction,
        EnvConfig,
        EpisodeConfig,
    )

    call_ticks: dict[str, list[int]] = {}
    seen_chat_at_first_call: dict[str, list[str]] = {}

    class DummyChunkAgent(AgentPolicy):
        async def decide(self, *, tick, frame_png_b64, chat_history, chat_enabled):
            aid = self.spec.agent_id
            call_ticks.setdefault(aid, []).append(tick)
            if aid not in seen_chat_at_first_call:
                seen_chat_at_first_call[aid] = [m.text for m in chat_history]
            msg = f"{aid}@t{tick}" if tick == 0 else None
            return AgentDecision(
                agent_id=aid,
                player_index=self.spec.player_index,
                action=ControllerAction(move=Direction.RIGHT),
                queued_actions=[ControllerAction(move=Direction.UP)],
                message=msg,
                thought=f"plan@{tick}",
            )

    orig_build = runner.build_agent
    runner.build_agent = lambda spec, **kw: DummyChunkAgent(spec)
    try:
        cfg = EpisodeConfig(
            experiment_name="stagger_test",
            max_ticks=6,
            save_frames=False,
            output_dir=str(tmp_path),
            env=EnvConfig(
                backend="mock",
                tick_duration_ms=250,
                steps_per_call=2,
                stagger_agents=True,
            ),
            agents=[
                AgentSpec(agent_id="blue", player_index=0, chef_color="blue"),
                AgentSpec(agent_id="red", player_index=1, chef_color="red"),
                AgentSpec(agent_id="green", player_index=2, chef_color="green"),
                AgentSpec(agent_id="yellow", player_index=3, chef_color="yellow"),
            ],
        )
        summary = asyncio.run(runner.run_episode(cfg))
    finally:
        runner.build_agent = orig_build

    assert summary.ticks_completed == 6
    # Even-phase agents (Blue, Green) decide at ticks 0, 2, 4
    assert call_ticks["blue"] == [0, 2, 4]
    assert call_ticks["green"] == [0, 2, 4]
    # Odd-phase agents (Red, Yellow) decide at ticks 1, 3, 5
    assert call_ticks["red"] == [1, 3, 5]
    assert call_ticks["yellow"] == [1, 3, 5]
    # Red & Yellow already saw Blue & Green's tick-0 chat before making their very first decision!
    assert seen_chat_at_first_call["red"] == ["blue@t0", "green@t0"]
    assert seen_chat_at_first_call["yellow"] == ["blue@t0", "green@t0"]
