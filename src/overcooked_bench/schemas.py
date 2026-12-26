"""Core data schemas for the Overcooked! 2 multi-agent benchmark harness."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class Direction(str, Enum):
    NONE = "none"
    UP = "up"
    DOWN = "down"
    LEFT = "left"
    RIGHT = "right"
    UP_LEFT = "up_left"
    UP_RIGHT = "up_right"
    DOWN_LEFT = "down_left"
    DOWN_RIGHT = "down_right"


DIRECTION_VECTORS: dict[Direction, tuple[float, float]] = {
    Direction.NONE: (0.0, 0.0),
    Direction.UP: (0.0, 1.0),
    Direction.DOWN: (0.0, -1.0),
    Direction.LEFT: (-1.0, 0.0),
    Direction.RIGHT: (1.0, 0.0),
    Direction.UP_LEFT: (-0.7071, 0.7071),
    Direction.UP_RIGHT: (0.7071, 0.7071),
    Direction.DOWN_LEFT: (-0.7071, -0.7071),
    Direction.DOWN_RIGHT: (0.7071, -0.7071),
}


class ControllerAction(BaseModel):
    """Low-level gamepad timeline executed by one chef during a single game tick."""

    move: Direction = Direction.NONE
    move_ms: int | None = Field(
        default=None,
        ge=0,
        le=1000,
        description="Milliseconds to hold movement stick within the tick (None = full tick)",
    )
    pickup_drop: bool = Field(default=False, description="A / Space: pick up or place item")
    chop_throw: bool = Field(default=False, description="X / Ctrl: chop at board or throw item")
    dash: bool = Field(default=False, description="B / Shift: short movement burst")

    def to_axis(self) -> tuple[float, float]:
        return DIRECTION_VECTORS[self.move]

    def to_bridge_dict(self, player_index: int, default_move_ms: int = 500) -> dict[str, Any]:
        mx, my = self.to_axis()
        return {
            "player_index": player_index,
            "move_x": mx,
            "move_y": my,
            "move_ms": self.move_ms if self.move_ms is not None else default_move_ms,
            "pickup_drop": self.pickup_drop,
            "chop_throw": self.chop_throw,
            "dash": self.dash,
        }


class TokenUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0


class ChatMessage(BaseModel):
    tick: int
    game_time_sec: float
    sender_id: str
    sender_color: str
    text: str
    delivered: bool = True
    rejection_reason: str | None = None


class AgentDecision(BaseModel):
    agent_id: str
    player_index: int
    action: ControllerAction = Field(default_factory=ControllerAction)
    queued_actions: list[ControllerAction] = Field(default_factory=list)
    message: str | None = None
    thought: str | None = None
    notes: str | None = None
    latency_ms: float = 0.0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    raw_response: str | None = None
    parse_error: str | None = None


class GroundTruthTelemetry(BaseModel):
    """Game metrics logged for evaluation ONLY — never exposed to agents."""

    score: int = 0
    dishes_delivered: int = 0
    orders_failed: int = 0
    game_time_sec: float = 0.0
    time_remaining_sec: float = 180.0
    done: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)


class StepObservation(BaseModel):
    """What a step produces: screenshot bytes for agents + private eval telemetry."""

    tick: int
    frame_png_b64: str
    frame_width: int
    frame_height: int
    telemetry: GroundTruthTelemetry


class CommunicationMode(str, Enum):
    SILENT = "silent"
    UNRESTRICTED = "unrestricted"
    BANDWIDTH_LIMITED = "bandwidth_limited"


class CommunicationConfig(BaseModel):
    mode: CommunicationMode = CommunicationMode.UNRESTRICTED
    max_chars_per_message: int = 240
    max_messages_per_agent_window: int = 3
    window_ticks: int = 10
    history_ticks_visible: int = 12
    max_messages_visible: int = 12


class AgentSpec(BaseModel):
    agent_id: str
    player_index: int = Field(ge=0, le=3)
    chef_color: str = "blue"
    provider: Literal["scripted", "anthropic", "openai", "openrouter", "gemini"] = "scripted"
    model: str = "scripted-v1"
    temperature: float = 0.2
    max_output_tokens: int = 250
    memory_turns: int = 4
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] = "low"
    system_prompt_override: str | None = None


class EnvConfig(BaseModel):
    backend: Literal["mock", "bepinex"] = "mock"
    kitchen_id: str = "kitchen_1_onion_soup"
    tick_duration_ms: int = 500
    steps_per_call: int = Field(
        default=1,
        ge=1,
        le=4,
        description="Sequential sub-ticks (each tick_duration_ms) executed per LLM API call",
    )
    stagger_agents: bool = Field(
        default=False,
        description="When steps_per_call > 1, stagger agent decision phases by player_index % steps_per_call",
    )
    sequential_turns: bool = Field(
        default=False,
        description="Call due agents sequentially within a tick so each immediately sees prior agents' chat messages",
    )
    skip_uncontrollable_agents: bool = True
    max_agent_frame_width: int | None = Field(
        default=720,
        ge=256,
        le=2048,
        description="Downscale frame sent to LLM agents to this max width (keeps saved frames/video full-res)",
    )
    include_prev_frame: bool = Field(
        default=True,
        description="Attach each agent's previous frame (short-term visual memory) alongside the current frame",
    )
    prev_frame_width: int = Field(
        default=480,
        ge=256,
        le=1024,
        description="Max width for the previous-frame visual delta image",
    )
    level_duration_sec: float = 180.0
    bridge_url: str = "http://127.0.0.1:17420"
    seed: int = 42


class EpisodeConfig(BaseModel):
    experiment_name: str = "demo_run"
    run_id: str | None = None
    max_ticks: int = 360
    max_budget_usd: float = 10.0
    save_frames: bool = True
    output_dir: str = "runs"
    env: EnvConfig = Field(default_factory=EnvConfig)
    communication: CommunicationConfig = Field(default_factory=CommunicationConfig)
    team_playbook: str | None = Field(
        default=None,
        description="Optional legacy shared strategy text (prefer pre_round_dialogue for natural context)",
    )
    pre_round_summary: str | None = Field(
        default=None,
        description="End-of-previous-round scoreboard summary shown at the start of couch dialogue context",
    )
    pre_round_dialogue: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Between-rounds couch chat turns injected into user/assistant message history (outside system prompt)",
    )
    agents: list[AgentSpec] = Field(default_factory=list)


class TickRecord(BaseModel):
    tick: int
    timestamp_utc: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    game_time_sec: float
    frame_path: str | None = None
    decisions: list[AgentDecision]
    messages_sent: list[ChatMessage]
    telemetry: GroundTruthTelemetry
    tick_wall_ms: float
    cumulative_cost_usd: float


class EpisodeSummary(BaseModel):
    run_id: str
    experiment_name: str
    backend: str
    kitchen_id: str
    comm_mode: str
    num_agents: int
    ticks_completed: int
    final_score: int
    dishes_delivered: int
    orders_failed: int
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    total_wall_sec: float
    stopped_reason: str
    replay_html_path: str | None = None
