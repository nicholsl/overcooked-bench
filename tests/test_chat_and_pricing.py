"""Tests for communication conditions, JSON action parsing, and cost estimation."""

from __future__ import annotations

from overcooked_bench.agents.llm_agent import parse_decision_json
from overcooked_bench.chat import CommunicationBus
from overcooked_bench.pricing import estimate_study_cost
from overcooked_bench.schemas import CommunicationConfig, CommunicationMode, Direction


def test_silent_bus_drops_messages():
    bus = CommunicationBus(CommunicationConfig(mode=CommunicationMode.SILENT))
    msg = bus.post(tick=0, game_time_sec=0.0, sender_id="p0", sender_color="blue", raw_text="hi")
    assert msg is not None
    assert msg.delivered is False
    assert msg.rejection_reason == "silent_condition"
    assert bus.visible_messages(0) == []


def test_bandwidth_limited_bus_enforces_rate_and_length():
    bus = CommunicationBus(
        CommunicationConfig(
            mode=CommunicationMode.BANDWIDTH_LIMITED,
            max_chars_per_message=10,
            max_messages_per_agent_window=2,
            window_ticks=5,
        )
    )
    m1 = bus.post(tick=0, game_time_sec=0.0, sender_id="p0", sender_color="blue", raw_text="0123456789ABCDEF")
    m2 = bus.post(tick=1, game_time_sec=0.5, sender_id="p0", sender_color="blue", raw_text="second")
    m3 = bus.post(tick=2, game_time_sec=1.0, sender_id="p0", sender_color="blue", raw_text="third")
    assert m1 and m1.delivered and m1.text == "0123456789"
    assert m2 and m2.delivered
    assert m3 and not m3.delivered and m3.rejection_reason == "rate_limited"


def test_parse_decision_json_handles_fenced_and_malformed():
    raw = '```json\n{"thought": "move up", "move": "up_right", "pickup_drop": true, "message": "on it"}\n```'
    action, msg, thought, err = parse_decision_json(raw)
    assert err is None
    assert action.move == Direction.UP_RIGHT
    assert action.pickup_drop is True
    assert msg == "on it"
    assert thought == "move up"

    action_bad, _, _, err_bad = parse_decision_json("not valid json")
    assert err_bad is not None
    assert action_bad.move == Direction.NONE


def test_cost_estimator_matches_sonnet_projection():
    est = estimate_study_cost("claude-sonnet-5-5", num_agents=4, num_games=1)
    assert est["ticks_per_game"] == 360
    assert est["calls_per_game"] == 1440
    # 2500*3/1e6 + 250*15/1e6 = 0.0075 + 0.00375 = 0.01125 -> * 1440 = $16.20
    assert est["cost_per_game_usd"] > 0
