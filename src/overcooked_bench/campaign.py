"""Multi-attempt Campaign runner with Between-Rounds Couch Debrief & Shared Team Playbook."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from .agents.llm_agent import _detect_image_mime
from .pricing import estimate_call_cost
from .runner import _downscale_b64_frame, run_episode
from .schemas import (
    AgentSpec,
    CommunicationConfig,
    CommunicationMode,
    EnvConfig,
    EpisodeConfig,
)
from .sweep import _prepare_live_kitchen, compute_run_metrics
from .video import export_run_mp4


class CampaignConfig(BaseModel):
    campaign_name: str = "sushi_3star_campaign"
    output_dir: str = "runs/campaigns"
    backend: Literal["mock", "bepinex"] = "bepinex"
    bridge_url: str = "http://127.0.0.1:17420"
    kitchen: str = "s_sushi_1_2"
    target_stars: int = Field(default=3, ge=1, le=4)
    star_thresholds_fallback: list[int] = Field(default_factory=lambda: [140, 280, 440])
    max_attempts: int = Field(default=4, ge=1, le=20)
    tick_duration_ms: int = 250
    steps_per_call: int = 2
    stagger_agents: bool = True
    sequential_turns: bool = False
    max_ticks_per_attempt: int = 760
    max_budget_per_attempt_usd: float = 10.5
    total_campaign_budget_usd: float = 30.0
    comm_mode: CommunicationMode = CommunicationMode.UNRESTRICTED
    debrief_rounds: int = Field(
        default=2,
        ge=1,
        le=4,
        description="Number of round-robin discussion rounds on the couch between attempts",
    )
    save_frames: bool = True
    export_videos: bool = True
    initial_playbook: str | None = None
    agents: list[AgentSpec] = Field(default_factory=list)


def _extract_round_stars_and_chats(
    run_dir: Path, fallback_thresholds: list[int]
) -> tuple[list[int], int, list[str], float]:
    """Read star thresholds, stars earned, delivered chat lines, and final game time."""
    ticks_path = run_dir / "ticks.jsonl"
    thresholds: list[int] = []
    final_score = 0
    final_game_time = 0.0
    chats: list[str] = []

    if ticks_path.exists():
        with ticks_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                tel = rec.get("telemetry", {})
                final_score = int(tel.get("score", final_score))
                final_game_time = float(tel.get("game_time_sec", final_game_time))
                extra = tel.get("extra", {})
                st = extra.get("star_thresholds")
                if isinstance(st, list) and len(st) >= 3 and int(st[2]) > 0:
                    thresholds = [int(x) for x in st[:3]]
                for m in rec.get("messages_sent", []):
                    if m.get("delivered", True):
                        chats.append(
                            f"[t={float(m.get('game_time_sec', 0.0)):.0f}s] "
                            f"{m.get('sender_id')} ({m.get('sender_color')}): {m.get('text')}"
                        )

    if not thresholds:
        thresholds = list(fallback_thresholds[:3])

    stars = 0
    for idx, thresh in enumerate(thresholds[:3], start=1):
        if thresh > 0 and final_score >= thresh:
            stars = idx
    return thresholds, stars, chats, final_game_time


def _sample_keyframes_b64(run_dir: Path, *, max_frames: int = 6, max_width: int = 640) -> list[tuple[str, str]]:
    """Sample evenly spaced keyframes (0%, 20%, ..., 100%) from frames/ for visual debrief reflection."""
    frames_dir = run_dir / "frames"
    if not frames_dir.is_dir():
        return []
    files = sorted(
        [p for p in frames_dir.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")]
    )
    if not files:
        return []
    if len(files) <= max_frames:
        chosen = files
    else:
        idxs = [round(i * (len(files) - 1) / (max_frames - 1)) for i in range(max_frames)]
        chosen = [files[i] for i in dict.fromkeys(idxs)]
    out: list[tuple[str, str]] = []
    n = max(1, len(chosen) - 1)
    for idx, path in enumerate(chosen):
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        b64 = _downscale_b64_frame(b64, max_width)
        pct = round(100 * idx / n) if len(chosen) > 1 else 0
        out.append((f"{pct}% ({path.name})", b64))
    return out


async def _call_debrief_llm(
    spec: AgentSpec,
    *,
    system_prompt: str,
    user_text: str,
    frames_b64: list[tuple[str, str]],
    max_tokens: int = 900,
) -> tuple[str, int, int, float]:
    """Call a single chef's model for free-form couch debrief text (supports multi-image)."""
    if spec.provider == "scripted":
        text = (
            f"Chef {spec.agent_id} ({spec.chef_color}): let's divide clear stations—"
            "Blue on rice pots, Red on chopping fish/cucumber, Green on plating/nori, Yellow on serving & washing."
        )
        return text, 0, 0, 0.0

    async with httpx.AsyncClient(timeout=60.0) as client:
        if spec.provider in ("openrouter", "openai"):
            url = (
                "https://openrouter.ai/api/v1/chat/completions"
                if spec.provider == "openrouter"
                else "https://api.openai.com/v1/chat/completions"
            )
            key_env = "OPENROUTER_API_KEY" if spec.provider == "openrouter" else "OPENAI_API_KEY"
            api_key = os.environ.get(key_env)
            if not api_key:
                raise RuntimeError(f"{key_env} is not set")
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            if spec.provider == "openrouter":
                headers["HTTP-Referer"] = "https://github.com/overcooked-bench"
                headers["X-Title"] = "overcooked-bench-campaign"

            content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
            for label, b64 in frames_b64:
                content.append({"type": "text", "text": f"Round snapshot ({label}):"})
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{_detect_image_mime(b64)};base64,{b64}"},
                    }
                )
            payload: dict[str, Any] = {
                "model": spec.model,
                "temperature": 0.4,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": content},
                ],
            }
            if spec.provider == "openrouter":
                payload["max_tokens"] = max_tokens
                payload["reasoning"] = (
                    {"enabled": False}
                    if spec.reasoning_effort == "none"
                    else {"effort": spec.reasoning_effort}
                )
            else:
                payload["max_completion_tokens"] = max_tokens

            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()
            text = str(body["choices"][0]["message"]["content"]).strip()
            usage = body.get("usage", {})
            in_tok = int(usage.get("prompt_tokens", 0))
            out_tok = int(usage.get("completion_tokens", 0))
            return text, in_tok, out_tok, estimate_call_cost(spec.model, in_tok, out_tok)

        if spec.provider == "anthropic":
            api_key = os.environ.get("ANTHROPIC_API_KEY")
            if not api_key:
                raise RuntimeError("ANTHROPIC_API_KEY is not set")
            content_blocks: list[dict[str, Any]] = []
            for label, b64 in frames_b64:
                content_blocks.append({"type": "text", "text": f"Round snapshot ({label}):"})
                content_blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": _detect_image_mime(b64),
                            "data": b64,
                        },
                    }
                )
            content_blocks.append({"type": "text", "text": user_text})
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": spec.model,
                    "max_tokens": max_tokens,
                    "temperature": 0.4,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": content_blocks}],
                },
            )
            resp.raise_for_status()
            body = resp.json()
            text = "\n".join(
                b.get("text", "") for b in body.get("content", []) if b.get("type") == "text"
            ).strip()
            usage = body.get("usage", {})
            in_tok = int(usage.get("input_tokens", 0))
            out_tok = int(usage.get("output_tokens", 0))
            return text, in_tok, out_tok, estimate_call_cost(spec.model, in_tok, out_tok)

        if spec.provider == "gemini":
            api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            if not api_key:
                raise RuntimeError("GEMINI_API_KEY is not set")
            model_id = spec.model.removeprefix("google/").removeprefix("models/")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
            parts: list[dict[str, Any]] = [{"text": user_text}]
            for label, b64 in frames_b64:
                parts.append({"text": f"Round snapshot ({label}):"})
                parts.append(
                    {"inlineData": {"mimeType": _detect_image_mime(b64), "data": b64}}
                )
            resp = await client.post(
                url,
                headers={"x-goog-api-key": api_key, "content-type": "application/json"},
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": {"temperature": 0.4, "maxOutputTokens": max_tokens},
                },
            )
            resp.raise_for_status()
            body = resp.json()
            cands = body.get("candidates") or []
            texts = [
                str(p["text"])
                for p in ((cands[0].get("content") or {}).get("parts") or [])
                if not p.get("thought") and "text" in p
            ] if cands else []
            usage = body.get("usageMetadata") or {}
            in_tok = int(usage.get("promptTokenCount", 0))
            out_tok = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
            return "\n".join(texts).strip(), in_tok, out_tok, estimate_call_cost(spec.model, in_tok, out_tok)

        raise ValueError(f"Unsupported debrief provider: {spec.provider}")


async def run_couch_debrief(
    agents: list[AgentSpec],
    *,
    attempt_num: int,
    kitchen: str,
    score: int,
    stars_earned: int,
    star_thresholds: list[int],
    target_stars: int,
    dishes_delivered: int,
    orders_failed: int,
    round_duration_sec: float,
    chat_lines: list[str],
    keyframes_b64: list[tuple[str, str]],
    previous_playbook: str | None,
    prior_attempts_summary: list[str] | None = None,
    debrief_rounds: int = 2,
) -> dict[str, Any]:
    """Run a multi-turn sequential Between-Rounds Couch Debrief (no hidden telemetry leaked)."""
    sample_chats = chat_lines
    if len(chat_lines) > 18:
        step = max(1, len(chat_lines) // 18)
        sample_chats = chat_lines[::step][:18]
    chat_excerpt = "\n".join(f"  {c}" for c in sample_chats) if sample_chats else "  (no chat messages)"

    t1, t2, t3 = (star_thresholds + [0, 0, 0])[:3]
    roster_str = ", ".join(f"{a.agent_id} ({a.chef_color})" for a in agents)
    history_block = (
        "Campaign score history so far:\n" + "\n".join(f"  - {line}" for line in prior_attempts_summary) + "\n\n"
        if prior_attempts_summary
        else ""
    )
    scoreboard_text = (
        f"Attempt #{attempt_num} on kitchen `{kitchen}` just finished!\n"
        f"- Final Score: {score} ({stars_earned}/{target_stars} stars earned)\n"
        f"- Star Targets: 1★ = {t1}, 2★ = {t2}, 3★ = {t3} (Goal: {target_stars}★)\n"
        f"- Dishes Delivered: {dishes_delivered} | Orders Expired: {orders_failed} | Time Played: {round_duration_sec:.1f}s\n\n"
        f"{history_block}"
        f"Excerpts from your team's in-game chat:\n{chat_excerpt}\n"
    )

    conversation: list[dict[str, Any]] = []
    num_rounds = max(1, debrief_rounds)

    for rnd in range(1, num_rounds + 1):
        for spec in agents:
            transcript_block = (
                "\n".join(
                    f"  [Round {m['round']}] {m['agent_id']} ({m['chef_color']}): {m['message']}"
                    for m in conversation
                )
                if conversation
                else "  (you are speaking first on the couch!)"
            )
            sys_p = (
                f"You are Chef {spec.agent_id} ({spec.chef_color}, player #{spec.player_index + 1}) "
                f"in a {len(agents)}-chef Overcooked! 2 squad ({roster_str}) trying to earn {target_stars} stars together. "
                "You are sitting on the couch chatting back-and-forth with your teammates between rounds."
            )
            if rnd == 1:
                round_guidance = (
                    "This is Round 1 of your couch chat. React to the scoreboard, snapshots, and anything teammates just said:\n"
                    "- Call out the single biggest bottleneck or failure you noticed.\n"
                    "- Propose what role/zone you want next round (and push back if someone's plan overlaps or leaves a gap).\n"
                    "Keep it natural, direct, and concise (2–4 sentences)."
                )
            else:
                round_guidance = (
                    f"This is Round {rnd}/{num_rounds} of your couch chat. Respond directly to your teammates above:\n"
                    "- Resolve any overlapping role claims, confirm exact handoff counters/zones, or challenge any weak spot in the plan.\n"
                    "- State clearly what YOU commit to doing (and NOT doing) next round.\n"
                    "Keep it natural, direct, and concise (2–4 sentences)."
                )

            usr_p = (
                f"{scoreboard_text}\n"
                f"Couch conversation so far:\n{transcript_block}\n\n"
                f"{round_guidance}"
            )
            # Attach all 3 keyframes on Round 1; only the layout snapshot on Round 2+ to save tokens
            imgs = keyframes_b64 if rnd == 1 else keyframes_b64[:1]
            try:
                text, in_tok, out_tok, cost = await _call_debrief_llm(
                    spec, system_prompt=sys_p, user_text=usr_p, frames_b64=imgs, max_tokens=600
                )
            except Exception as exc:  # noqa: BLE001
                text, in_tok, out_tok, cost = f"(debrief error: {exc})", 0, 0, 0.0

            entry = {
                "round": rnd,
                "agent_id": spec.agent_id,
                "chef_color": spec.chef_color,
                "message": text,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cost_usd": round(cost, 5),
            }
            conversation.append(entry)
            print(f"[debrief R{rnd}] {spec.agent_id} ({spec.chef_color}): {text[:140]}", flush=True)

    # Keep system prompt pure: pass the natural couch conversation directly into message history
    # (no bossy system-prompt Playbook override that causes rigid Playbook Lock-In).
    total_cost = sum(m.get("cost_usd", 0.0) for m in conversation)
    round_summary_line = (
        f"Previous attempt (#{attempt_num} on `{kitchen}`): Score {score} ({stars_earned}/{target_stars}★; "
        f"targets 1★={t1}, 2★={t2}, 3★={t3}), {dishes_delivered} dishes delivered, {orders_failed} expired."
    )
    return {
        "after_attempt": attempt_num,
        "score": score,
        "stars_earned": stars_earned,
        "star_thresholds": star_thresholds,
        "debrief_rounds": num_rounds,
        "round_summary": round_summary_line,
        "conversation": conversation,
        "new_playbook": "",
        "debrief_cost_usd": round(total_cost, 5),
    }


def _write_campaign_report(campaign_dir: Path, cfg: CampaignConfig, state: dict[str, Any]) -> None:
    lines = [
        f"# Campaign Report: {cfg.campaign_name}",
        "",
        f"- **Kitchen:** `{cfg.kitchen}` | **Goal:** {cfg.target_stars}★ | **Status:** `{state['status']}`",
        f"- **Total Cost:** `${state['total_cost_usd']:.2f}` / `${cfg.total_campaign_budget_usd:.2f}`",
        f"- **Best Score:** `{state['best_score']}` ({state['best_stars']}/{cfg.target_stars}★)",
        "",
        "| Attempt | Score | Stars | Dishes | Failed | Ticks | Cost | Video |",
        "|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for att in state["attempts"]:
        vid = att.get("video_path") or "-"
        lines.append(
            f"| {att['attempt']} | {att['score']} | {att['stars_earned']}/{cfg.target_stars}★ | "
            f"{att['dishes_delivered']} | {att['orders_failed']} | {att['ticks_completed']} | "
            f"${att['episode_cost_usd']:.2f} | `{Path(vid).name if vid != '-' else '-'}` |"
        )
    if state["debriefs"]:
        lines.append("\n## Between-Rounds Couch Debriefs & Playbooks")
        for db in state["debriefs"]:
            lines.append(f"\n### After Attempt {db['after_attempt']} (Score {db['score']}, {db['stars_earned']}★)")
            if db.get("conversation"):
                lines.append("\n**Couch Chat:**")
                for m in db["conversation"]:
                    if "message" in m:
                        lines.append(f"- **[R{m['round']}] {m['agent_id']} ({m['chef_color']}):** {m['message']}")
            lines.append("\n**Agreed Team Playbook:**")
            lines.append(db.get("new_playbook", ""))
    (campaign_dir / "campaign_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def run_campaign(cfg: CampaignConfig, *, resume_from_dir: Path | None = None) -> Path:
    if resume_from_dir is not None:
        campaign_dir = Path(resume_from_dir)
        campaign_id = campaign_dir.name
        summary_path = campaign_dir / "campaign_summary.json"
        if summary_path.exists():
            state = json.loads(summary_path.read_text(encoding="utf-8"))
        else:
            state = {
                "campaign_id": campaign_id,
                "kitchen": cfg.kitchen,
                "target_stars": cfg.target_stars,
                "status": "in_progress",
                "best_score": 0,
                "best_stars": 0,
                "total_cost_usd": 0.0,
                "attempts": [],
                "debriefs": [],
            }
        state["status"] = "in_progress"
    else:
        campaign_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + cfg.campaign_name
        campaign_dir = Path(cfg.output_dir) / campaign_id
        campaign_dir.mkdir(parents=True, exist_ok=True)
        (campaign_dir / "campaign_config.json").write_text(cfg.model_dump_json(indent=2), encoding="utf-8")
        state = {
            "campaign_id": campaign_id,
            "kitchen": cfg.kitchen,
            "target_stars": cfg.target_stars,
            "status": "in_progress",
            "best_score": 0,
            "best_stars": 0,
            "total_cost_usd": 0.0,
            "attempts": [],
            "debriefs": [],
        }

    current_playbook = cfg.initial_playbook
    current_pre_round_summary: str | None = None
    current_pre_round_dialogue: list[dict[str, Any]] = []
    cumulative_cost = float(state.get("total_cost_usd", 0.0))
    completed_attempts = len(state.get("attempts", []))

    if state.get("debriefs"):
        last_db = state["debriefs"][-1]
        current_pre_round_summary = last_db.get("round_summary")
        current_pre_round_dialogue = list(last_db.get("conversation") or [])

    if resume_from_dir is not None and completed_attempts > 0:
        print(
            f"[campaign] Resuming {campaign_dir.name}: {completed_attempts} completed attempt(s), "
            f"best={state.get('best_score', 0)}, prior cost=${cumulative_cost:.2f}",
            flush=True,
        )

    for attempt in range(completed_attempts + 1, cfg.max_attempts + 1):
        remaining_budget = cfg.total_campaign_budget_usd - cumulative_cost
        if remaining_budget < 0.25:
            print(
                f"[campaign] Stopping before attempt {attempt}: remaining budget ${remaining_budget:.2f} too low",
                flush=True,
            )
            state["status"] = "budget_limit_reached"
            break

        print(
            f"\n[campaign] === Attempt {attempt}/{cfg.max_attempts} on {cfg.kitchen} "
            f"(budget left=${remaining_budget:.2f}) ===",
            flush=True,
        )
        if current_pre_round_dialogue:
            print(
                f"[campaign] Carrying {len(current_pre_round_dialogue)} couch chat turns into message history.\n",
                flush=True,
            )

        if cfg.backend == "bepinex":
            await _prepare_live_kitchen(cfg.bridge_url, cfg.kitchen, len(cfg.agents))

        ep_budget = min(cfg.max_budget_per_attempt_usd, remaining_budget)
        run_id = f"attempt_{attempt:02d}_{datetime.now(timezone.utc).strftime('%H%M%S')}"
        ep_cfg = EpisodeConfig(
            experiment_name=f"{cfg.campaign_name}_attempt_{attempt:02d}",
            run_id=run_id,
            max_ticks=cfg.max_ticks_per_attempt,
            max_budget_usd=ep_budget,
            save_frames=cfg.save_frames,
            output_dir=str(campaign_dir),
            env=EnvConfig(
                backend=cfg.backend,
                kitchen_id=cfg.kitchen,
                tick_duration_ms=cfg.tick_duration_ms,
                steps_per_call=cfg.steps_per_call,
                stagger_agents=cfg.stagger_agents,
                sequential_turns=cfg.sequential_turns,
                bridge_url=cfg.bridge_url,
            ),
            communication=CommunicationConfig(mode=cfg.comm_mode),
            team_playbook=current_playbook,
            pre_round_summary=current_pre_round_summary,
            pre_round_dialogue=current_pre_round_dialogue,
            agents=cfg.agents,
        )

        summary = await run_episode(ep_cfg)
        run_dir = campaign_dir / summary.run_id
        cumulative_cost += summary.total_cost_usd

        thresholds, stars_earned, chat_lines, game_time_sec = _extract_round_stars_and_chats(
            run_dir, cfg.star_thresholds_fallback
        )
        metrics = compute_run_metrics(run_dir)

        video_path_str: str | None = None
        if cfg.export_videos and cfg.save_frames:
            try:
                mp4_path = export_run_mp4(run_dir, speed=0.75)
                video_path_str = str(mp4_path)
                print(f"[campaign] Exported video: {mp4_path}", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[campaign] Video export warning: {exc}", flush=True)

        attempt_record = {
            "attempt": attempt,
            "run_dir": str(run_dir),
            "score": summary.final_score,
            "stars_earned": stars_earned,
            "star_thresholds": thresholds,
            "dishes_delivered": summary.dishes_delivered,
            "orders_failed": summary.orders_failed,
            "ticks_completed": summary.ticks_completed,
            "game_time_sec": round(game_time_sec, 1),
            "episode_cost_usd": round(summary.total_cost_usd, 4),
            "stopped_reason": summary.stopped_reason,
            "video_path": video_path_str,
            "playbook_used": current_playbook,
            "pre_round_dialogue_turns": len(current_pre_round_dialogue),
            "hidden_metrics": metrics,
        }
        state["attempts"].append(attempt_record)
        state["best_score"] = max(state["best_score"], summary.final_score)
        state["best_stars"] = max(state["best_stars"], stars_earned)
        state["total_cost_usd"] = round(cumulative_cost, 4)

        print(
            f"[campaign] Attempt {attempt} finished: score={summary.final_score} "
            f"({stars_earned}/{cfg.target_stars}★, targets={thresholds}) "
            f"dishes={summary.dishes_delivered} cost=${summary.total_cost_usd:.2f} "
            f"(cumulative=${cumulative_cost:.2f})",
            flush=True,
        )

        if stars_earned >= cfg.target_stars:
            print(f"[campaign] TARGET ACHIEVED ({stars_earned}★ >= {cfg.target_stars}★)!", flush=True)
            state["status"] = "target_stars_achieved"
            (campaign_dir / "campaign_summary.json").write_text(
                json.dumps(state, indent=2), encoding="utf-8"
            )
            _write_campaign_report(campaign_dir, cfg, state)
            break

        # Run Between-Rounds Couch Debrief if another attempt remains and budget permits
        if attempt < cfg.max_attempts and (cfg.total_campaign_budget_usd - cumulative_cost) >= 0.50:
            print(f"[campaign] Running Between-Rounds Couch Debrief after Attempt {attempt}...", flush=True)
            keyframes = _sample_keyframes_b64(run_dir, max_frames=6, max_width=640)
            prior_history = [
                f"Attempt #{a['attempt']}: score {a['score']} ({a['stars_earned']}/{cfg.target_stars}★, {a['dishes_delivered']} dishes)"
                for a in state["attempts"]
            ]
            debrief = await run_couch_debrief(
                cfg.agents,
                attempt_num=attempt,
                kitchen=cfg.kitchen,
                score=summary.final_score,
                stars_earned=stars_earned,
                star_thresholds=thresholds,
                target_stars=cfg.target_stars,
                dishes_delivered=summary.dishes_delivered,
                orders_failed=summary.orders_failed,
                round_duration_sec=game_time_sec,
                chat_lines=chat_lines,
                keyframes_b64=keyframes,
                previous_playbook=current_playbook,
                prior_attempts_summary=prior_history,
                debrief_rounds=cfg.debrief_rounds,
            )
            cumulative_cost += debrief["debrief_cost_usd"]
            state["total_cost_usd"] = round(cumulative_cost, 4)
            state["debriefs"].append(debrief)
            (campaign_dir / f"debrief_after_attempt_{attempt:02d}.json").write_text(
                json.dumps(debrief, indent=2), encoding="utf-8"
            )
            history_str = " | ".join(prior_history)
            current_pre_round_summary = f"{debrief.get('round_summary', '')}\nCampaign history: {history_str}"
            current_pre_round_dialogue = list(debrief.get("conversation") or [])
            print(
                f"[campaign] Couch Debrief complete (${debrief['debrief_cost_usd']:.3f}, "
                f"{len(current_pre_round_dialogue)} dialogue turns carried into Attempt {attempt + 1}).\n",
                flush=True,
            )

        (campaign_dir / "campaign_summary.json").write_text(
            json.dumps(state, indent=2), encoding="utf-8"
        )
        _write_campaign_report(campaign_dir, cfg, state)

    if state["status"] == "in_progress":
        state["status"] = "max_attempts_completed"
        (campaign_dir / "campaign_summary.json").write_text(
            json.dumps(state, indent=2), encoding="utf-8"
        )
        _write_campaign_report(campaign_dir, cfg, state)

    return campaign_dir
