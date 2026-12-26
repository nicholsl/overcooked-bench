"""Parallel multi-agent episode runner with budget circuit breaker."""

from __future__ import annotations

import asyncio
import base64
import io
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from .agents import AgentPolicy, LLMAgent, ScriptedAgent
from .chat import CommunicationBus
from .env import BepInExOvercookedEnv, MockOvercookedEnv, OvercookedEnv
from .replay import RunRecorder
from .schemas import (
    AgentDecision,
    AgentSpec,
    ControllerAction,
    EpisodeConfig,
    EpisodeSummary,
    TickRecord,
)


def build_env(config: EpisodeConfig) -> OvercookedEnv:
    if config.env.backend == "mock":
        return MockOvercookedEnv(config.env)
    if config.env.backend == "bepinex":
        return BepInExOvercookedEnv(config.env)
    raise ValueError(f"Unknown backend: {config.env.backend}")


def build_agent(
    spec: AgentSpec,
    *,
    num_agents: int,
    tick_duration_ms: int = 500,
    steps_per_call: int = 1,
    team_playbook: str | None = None,
    pre_round_summary: str | None = None,
    pre_round_dialogue: list[dict] | None = None,
    include_prev_frame: bool = True,
    prev_frame_width: int = 480,
) -> AgentPolicy:
    if spec.provider == "scripted":
        return ScriptedAgent(spec)
    return LLMAgent(
        spec,
        num_agents=num_agents,
        tick_duration_ms=tick_duration_ms,
        steps_per_call=steps_per_call,
        team_playbook=team_playbook,
        pre_round_summary=pre_round_summary,
        pre_round_dialogue=pre_round_dialogue,
        include_prev_frame=include_prev_frame,
        prev_frame_width=prev_frame_width,
    )


def _downscale_b64_frame(frame_b64: str, max_width: int | None) -> str:
    """Downscale screenshot sent to LLM agents while keeping recorded frames/videos full-res."""
    if not max_width:
        return frame_b64
    try:
        from PIL import Image
    except ImportError:
        return frame_b64
    try:
        raw = base64.b64decode(frame_b64)
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
            if w <= max_width:
                return frame_b64
            new_h = max(1, round(h * (max_width / w)))
            resized = im.convert("RGB").resize((max_width, new_h), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=78)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:  # noqa: BLE001
        return frame_b64


async def run_episode(
    config: EpisodeConfig,
    *,
    resume_from_dir: Path | None = None,
) -> EpisodeSummary:
    if not config.agents:
        raise ValueError("EpisodeConfig.agents must contain at least one agent")

    resuming = resume_from_dir is not None
    if resume_from_dir is not None:
        run_dir = Path(resume_from_dir)
        run_id = run_dir.name
    else:
        run_id = config.run_id or (
            datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            + "_"
            + uuid.uuid4().hex[:6]
        )
        run_dir = Path(config.output_dir) / run_id

    recorder = RunRecorder(run_dir, config, resume=resuming)
    env = build_env(config)
    bus = CommunicationBus(config.communication)
    steps_per_call = max(1, config.env.steps_per_call)
    stagger = bool(config.env.stagger_agents and steps_per_call > 1)
    agents = [
        build_agent(
            spec,
            num_agents=len(config.agents),
            tick_duration_ms=config.env.tick_duration_ms,
            steps_per_call=steps_per_call,
            team_playbook=config.team_playbook,
            pre_round_summary=config.pre_round_summary,
            pre_round_dialogue=config.pre_round_dialogue,
            include_prev_frame=config.env.include_prev_frame,
            prev_frame_width=config.env.prev_frame_width,
        )
        for spec in config.agents
    ]

    wall_start = time.perf_counter()
    total_input_tokens = 0
    total_output_tokens = 0
    cumulative_cost = 0.0
    start_tick = 0
    ticks_completed = 0
    stopped_reason = "max_ticks_reached"

    # Rehydrate prior checkpoint state when resuming an interrupted run
    if resuming:
        prior_ticks = recorder.load_existing_ticks()
        if prior_ticks:
            start_tick = prior_ticks[-1].tick + 1
            ticks_completed = start_tick
            agents_by_id = {a.spec.agent_id: a for a in agents}
            for rec in prior_ticks:
                for msg in rec.messages_sent:
                    bus.history.append(msg)
                for dec in rec.decisions:
                    total_input_tokens += dec.usage.input_tokens
                    total_output_tokens += dec.usage.output_tokens
                    ag = agents_by_id.get(dec.agent_id)
                    if isinstance(ag, LLMAgent):
                        if dec.notes:
                            ag._personal_notes = dec.notes
                        if ag.spec.memory_turns > 0 and dec.usage.input_tokens > 0:
                            summary_line = f"t{rec.tick}: {dec.action.move.value}"
                            if dec.thought:
                                summary_line += f" ({dec.thought[:90]})"
                            ag._recent_actions.append(summary_line)
            cumulative_cost = prior_ticks[-1].cumulative_cost_usd
            print(
                f"[resume] Loaded {len(prior_ticks)} prior ticks from {run_dir} "
                f"(resuming at tick {start_tick}, prior cost=${cumulative_cost:.4f})",
                flush=True,
            )

    def _fmt_action_str(d: AgentDecision, act: ControllerAction) -> str:
        btns = "".join(
            b
            for b, on in (
                ("P", act.pickup_drop),
                ("C", act.chop_throw),
                ("D", act.dash),
            )
            if on
        )
        ms_tag = (
            f"({act.move_ms}ms)"
            if act.move_ms is not None
            and act.move.value != "none"
            and act.move_ms < config.env.tick_duration_ms
            else ""
        )
        err_tag = f" ERR={d.parse_error[:40]}" if d.parse_error else ""
        msg_tag = f' say="{d.message[:50]}"' if d.message else ""
        skip_tag = " [RESPAWN-SKIP]" if d.thought == "[auto-skipped: chef respawning/uncontrollable]" else ""
        return f"{d.agent_id}:{act.move.value}{ms_tag}{('+' + btns) if btns else ''}{skip_tag}{msg_tag}{err_tag}"

    # Per-agent queued sub-steps for chunked / staggered execution
    pending_steps: dict[int, deque[tuple[ControllerAction, str]]] = {
        a.spec.player_index: deque() for a in agents
    }
    phase_offsets: dict[int, int] = {
        a.spec.player_index: (idx % steps_per_call if stagger else 0)
        for idx, a in enumerate(agents)
    }

    try:
        obs = await env.reset(num_players=len(agents))

        for tick in range(start_tick, config.max_ticks):
            tick_t0 = time.perf_counter()
            frame_rel = recorder.save_frame(tick, obs.frame_png_b64)
            agent_frame_b64 = _downscale_b64_frame(
                obs.frame_png_b64, config.env.max_agent_frame_width
            )
            visible_chat = bus.visible_messages(tick)

            # Check hidden controllability telemetry (skip paid API calls for respawning chefs)
            controllable_by_slot: dict[int, bool] = {}
            if config.env.skip_uncontrollable_agents:
                for c in obs.telemetry.extra.get("chefs", []):
                    if "slot" in c and "controllable" in c:
                        controllable_by_slot[int(c["slot"])] = bool(c["controllable"])

            due_agents: list[AgentPolicy] = []
            for agent in agents:
                pidx = agent.spec.player_index
                offset = phase_offsets[pidx]
                if tick >= offset and not pending_steps[pidx]:
                    due_agents.append(agent)

            async def _decide_or_skip(agent: AgentPolicy) -> AgentDecision:
                if not controllable_by_slot.get(agent.spec.player_index, True):
                    return AgentDecision(
                        agent_id=agent.spec.agent_id,
                        player_index=agent.spec.player_index,
                        action=ControllerAction(),
                        queued_actions=[],
                        thought="[auto-skipped: chef respawning/uncontrollable]",
                    )
                return await agent.decide(
                    tick=tick,
                    frame_png_b64=agent_frame_b64,
                    chat_history=visible_chat,
                    chat_enabled=bus.is_enabled(),
                )

            fresh_decisions: dict[int, AgentDecision] = {}
            messages_sent = []
            if due_agents:
                if config.env.sequential_turns:
                    # Strictly one-by-one within the tick so each agent sees the previous agent's chat immediately
                    for agent in due_agents:
                        live_chat = bus.visible_messages(tick)
                        if not controllable_by_slot.get(agent.spec.player_index, True):
                            dec = AgentDecision(
                                agent_id=agent.spec.agent_id,
                                player_index=agent.spec.player_index,
                                action=ControllerAction(),
                                queued_actions=[],
                                thought="[auto-skipped: chef respawning/uncontrollable]",
                            )
                        else:
                            dec = await agent.decide(
                                tick=tick,
                                frame_png_b64=agent_frame_b64,
                                chat_history=live_chat,
                                chat_enabled=bus.is_enabled(),
                            )
                        fresh_decisions[dec.player_index] = dec
                        posted = bus.post(
                            tick=tick,
                            game_time_sec=obs.telemetry.game_time_sec,
                            sender_id=agent.spec.agent_id,
                            sender_color=agent.spec.chef_color,
                            raw_text=dec.message,
                        )
                        if posted is not None:
                            messages_sent.append(posted)
                else:
                    dec_list = await asyncio.gather(*[_decide_or_skip(a) for a in due_agents])
                    for dec in dec_list:
                        fresh_decisions[dec.player_index] = dec

            tick_decisions: list[AgentDecision] = []

            for agent in agents:
                pidx = agent.spec.player_index
                if pidx in fresh_decisions:
                    dec = fresh_decisions[pidx]
                    total_input_tokens += dec.usage.input_tokens
                    total_output_tokens += dec.usage.output_tokens
                    cumulative_cost += dec.usage.estimated_cost_usd
                    if not config.env.sequential_turns:
                        posted = bus.post(
                            tick=tick,
                            game_time_sec=obs.telemetry.game_time_sec,
                            sender_id=agent.spec.agent_id,
                            sender_color=agent.spec.chef_color,
                            raw_text=dec.message,
                        )
                        if posted is not None:
                            messages_sent.append(posted)
                    # Enqueue any trailing chunk sub-steps for upcoming ticks
                    for sub_i, q_act in enumerate(dec.queued_actions, start=2):
                        pending_steps[pidx].append(
                            (q_act, f"[chunk {sub_i}/{steps_per_call}] {dec.thought or ''}".strip())
                        )
                    tick_decisions.append(dec)
                elif pending_steps[pidx]:
                    q_act, q_thought = pending_steps[pidx].popleft()
                    tick_decisions.append(
                        AgentDecision(
                            agent_id=agent.spec.agent_id,
                            player_index=pidx,
                            action=q_act,
                            thought=q_thought,
                        )
                    )
                else:
                    # Initial stagger wait before this agent's first decision phase
                    tick_decisions.append(
                        AgentDecision(
                            agent_id=agent.spec.agent_id,
                            player_index=pidx,
                            action=ControllerAction(),
                            thought="[stagger wait]",
                        )
                    )

            action_map = {d.player_index: d.action for d in tick_decisions}
            next_obs = await env.step(action_map)
            tick_wall_ms = (time.perf_counter() - tick_t0) * 1000.0

            recorder.append_tick(
                TickRecord(
                    tick=tick,
                    game_time_sec=obs.telemetry.game_time_sec,
                    frame_path=frame_rel,
                    decisions=tick_decisions,
                    messages_sent=messages_sent,
                    telemetry=next_obs.telemetry,
                    tick_wall_ms=round(tick_wall_ms, 2),
                    cumulative_cost_usd=round(cumulative_cost, 6),
                )
            )
            parts = [_fmt_action_str(d, d.action) for d in tick_decisions]
            stag_tag = f" [due={len(due_agents)}/{len(agents)}]" if (stagger or steps_per_call > 1) else ""
            print(
                f"[tick {tick:02d}{stag_tag} t={next_obs.telemetry.game_time_sec:5.1f}s "
                f"score={next_obs.telemetry.score} cost=${cumulative_cost:.4f} "
                f"{tick_wall_ms:.0f}ms] " + " | ".join(parts),
                flush=True,
            )
            obs = next_obs
            ticks_completed = tick + 1

            if obs.telemetry.done:
                stopped_reason = "level_completed"
                break
            if cumulative_cost >= config.max_budget_usd:
                stopped_reason = "budget_limit_reached"
                break

        summary = EpisodeSummary(
            run_id=run_id,
            experiment_name=config.experiment_name,
            backend=config.env.backend,
            kitchen_id=config.env.kitchen_id,
            comm_mode=config.communication.mode.value,
            num_agents=len(agents),
            ticks_completed=ticks_completed,
            final_score=obs.telemetry.score,
            dishes_delivered=obs.telemetry.dishes_delivered,
            orders_failed=obs.telemetry.orders_failed,
            total_input_tokens=total_input_tokens,
            total_output_tokens=total_output_tokens,
            total_cost_usd=round(cumulative_cost, 6),
            total_wall_sec=round(time.perf_counter() - wall_start, 2),
            stopped_reason=stopped_reason,
        )
        recorder.finalize(summary)
        return summary
    finally:
        await env.close()
        await asyncio.gather(*(a.close() for a in agents), return_exceptions=True)
