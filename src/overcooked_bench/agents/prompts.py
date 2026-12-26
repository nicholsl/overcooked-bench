"""Research prompts for screenshot-only Overcooked! 2 multi-agent control."""

from __future__ import annotations

from ..schemas import AgentSpec, ChatMessage, Direction

VALID_DIRECTIONS = ", ".join(d.value for d in Direction)


def build_system_prompt(
    spec: AgentSpec,
    *,
    chat_enabled: bool,
    num_agents: int,
    tick_duration_ms: int = 500,
    steps_per_call: int = 1,
    team_playbook: str | None = None,
) -> str:
    if spec.system_prompt_override:
        return spec.system_prompt_override

    comm_clause = (
        "You share a text chat channel with your teammates. You may include a short "
        "`message` (or null if silent) to coordinate plans, roles, or warnings."
        if chat_enabled
        else "Communication is DISABLED in this trial. Always set `message` to null."
    )

    team_clause = (
        f"You are Chef {spec.agent_id} (player #{spec.player_index + 1}, {spec.chef_color} "
        f"indicator) in a {num_agents}-chef team playing Overcooked! 2."
        if num_agents > 1
        else f"You are Chef {spec.agent_id} (player #{spec.player_index + 1}, {spec.chef_color} "
        "indicator) playing Overcooked! 2 solo."
    )

    controls_block = (
        "Controller reference:\n"
        f"- `move` + `move_ms` (0..{tick_duration_ms}): hold the stick in that direction for `move_ms` ms "
        "(chefs walk ~4.5 tiles/sec: ~80 ms turns in place, ~200 ms moves ~1 tile).\n"
        "- `pickup_drop`: taps A/Space AFTER `move_ms` finishes (pick up, put down, combine/pour onto a plate, or serve).\n"
        "- `chop_throw`: holds X/Ctrl AFTER `move_ms` finishes (chop at a cutting board when facing it, or throw raw items). "
        "Once already facing a cutting board, set `move` to `none` with `chop_throw: true` so walking does not interrupt chopping. "
        "Do not set both `pickup_drop` and `chop_throw` to true in the same tick.\n"
        "- `dash`: taps B/Shift at the start of movement for a brief burst.\n\n"
    )

    playbook_block = (
        f"Team Playbook (agreed with your teammates before this round):\n{team_playbook.strip()}\n\n"
        if team_playbook and team_playbook.strip()
        else ""
    )

    if steps_per_call > 1:
        total_ms = steps_per_call * tick_duration_ms
        step_example = f'    {{"move": "<one of: {VALID_DIRECTIONS}>", "move_ms": {tick_duration_ms}, "pickup_drop": false, "chop_throw": false, "dash": false}}'
        steps_block = ",\n".join(step_example for _ in range(steps_per_call))
        return (
            f"{team_clause}\n\n"
            f"On every decision, you see the current game screenshot and choose a sequence of "
            f"{steps_per_call} consecutive {tick_duration_ms} ms controller steps ({total_ms} ms total). "
            "No hidden game state is provided: rely solely on what you observe in the screenshot and recent messages.\n\n"
            f"{controls_block}"
            f"{playbook_block}"
            f"{comm_clause}\n\n"
            "Respond with ONLY a single JSON object matching this exact schema:\n"
            "{\n"
            f'  "thought": "brief private observation and {steps_per_call}-step intent (1-2 sentences)",\n'
            '  "steps": [\n'
            f"{steps_block}\n"
            "  ],\n"
            '  "notes": null,\n'
            '  "message": null\n'
            "}\n"
            f"Include exactly {steps_per_call} objects in `steps`. "
            "Use `notes` (optional string <=160 chars, or null to keep unchanged) to update your private persistent scratchpad (e.g., station locations or what's cooking). "
            "Do not wrap the JSON in extra prose."
        )

    return (
        f"{team_clause}\n\n"
        f"On every step, you see the current game screenshot and choose controller inputs "
        f"for the next {tick_duration_ms} ms of game time. No hidden game state is provided: "
        "rely solely on what you observe in the screenshot and recent messages.\n\n"
        f"{controls_block}"
        f"{playbook_block}"
        f"{comm_clause}\n\n"
        "Respond with ONLY a single JSON object matching this exact schema:\n"
        "{\n"
        '  "thought": "brief private observation and intent (1-2 sentences)",\n'
        f'  "move": "<one of: {VALID_DIRECTIONS}>",\n'
        f'  "move_ms": {tick_duration_ms},\n'
        '  "pickup_drop": false,\n'
        '  "chop_throw": false,\n'
        '  "dash": false,\n'
        '  "notes": null,\n'
        '  "message": null\n'
        "}\n"
        "Use `notes` (optional string <=160 chars, or null to keep unchanged) to update your private persistent scratchpad. "
        "Do not wrap the JSON in extra prose."
    )


def build_user_text(
    *,
    tick: int,
    chat_history: list[ChatMessage],
    chat_enabled: bool,
    recent_self_actions: list[str],
    tick_duration_ms: int = 500,
    steps_per_call: int = 1,
    personal_notes: str | None = None,
    has_prev_frame: bool = False,
) -> str:
    if steps_per_call > 1:
        lines = [
            f"Tick {tick} (choose {steps_per_call} sequential {tick_duration_ms} ms steps = {steps_per_call * tick_duration_ms} ms total)."
        ]
    else:
        lines = [f"Tick {tick} (each tick advances {tick_duration_ms} ms of game time)."]

    if personal_notes:
        lines.append(f"Your private scratchpad notes: {personal_notes}")

    if recent_self_actions:
        lines.append("Your recent actions:")
        for item in recent_self_actions:
            lines.append(f"  - {item}")

    if chat_enabled:
        if chat_history:
            lines.append("Recent team chat:")
            for msg in chat_history:
                lines.append(
                    f"  [t={msg.game_time_sec:.1f}s] {msg.sender_id} ({msg.sender_color}): {msg.text}"
                )
        else:
            lines.append("Recent team chat: (no messages yet)")
    else:
        lines.append("Team chat is disabled for this episode.")

    if has_prev_frame:
        lines.append(
            "Inspect BOTH attached screenshots: [1] your previous frame and [2] the CURRENT frame now "
            "(compare them to see how the scene changed after your last action) and return your JSON controller decision."
        )
    else:
        lines.append("Inspect the attached screenshot and return your JSON controller decision.")
    return "\n".join(lines)
