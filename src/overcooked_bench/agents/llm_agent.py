"""Async multimodal LLM agent supporting Anthropic (Claude) and OpenAI (GPT-6.3 Astra)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import random
import re
import time
from collections import deque

import httpx

from ..pricing import estimate_call_cost
from ..schemas import (
    AgentDecision,
    AgentSpec,
    ChatMessage,
    ControllerAction,
    Direction,
    TokenUsage,
)
from .base import AgentPolicy
from .prompts import build_system_prompt, build_user_text

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _detect_image_mime(b64_data: str) -> str:
    # JPEG base64 starts with '/9j/', PNG starts with 'iVBOR'
    if b64_data.startswith("/9j/"):
        return "image/jpeg"
    return "image/png"


def _parse_single_action(obj: dict) -> ControllerAction:
    raw_move = str(obj.get("move", "none")).strip().lower()
    try:
        move = Direction(raw_move)
    except ValueError:
        move = Direction.NONE

    raw_move_ms = obj.get("move_ms")
    move_ms: int | None = None
    if raw_move_ms is not None:
        try:
            move_ms = max(0, min(1000, int(round(float(raw_move_ms)))))
        except (TypeError, ValueError):
            move_ms = None

    return ControllerAction(
        move=move,
        move_ms=move_ms,
        pickup_drop=bool(obj.get("pickup_drop", False)),
        chop_throw=bool(obj.get("chop_throw", False)),
        dash=bool(obj.get("dash", False)),
    )


def _downscale_frame_b64(frame_b64: str, max_width: int) -> str:
    """Downscale base64 image for compact previous-frame visual memory."""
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
            resized.save(buf, format="JPEG", quality=72)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:  # noqa: BLE001
        return frame_b64


def parse_decision_chunk_json(
    raw_text: str, *, steps_per_call: int = 1
) -> tuple[list[ControllerAction], str | None, str | None, str | None, str | None]:
    """Extract 1..N sequential ControllerActions, message, thought, notes, and optional parse_error."""
    text = raw_text.strip()
    match = _JSON_BLOCK_RE.search(text)
    candidate = match.group(1) if match else text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            candidate = candidate[start : end + 1]

    try:
        data = json.loads(candidate)
    except json.JSONDecodeError as exc:
        return (
            [ControllerAction() for _ in range(max(1, steps_per_call))],
            None,
            None,
            None,
            f"json_decode_error: {exc}",
        )

    raw_steps = data.get("steps")
    actions: list[ControllerAction] = []
    if isinstance(raw_steps, list) and raw_steps:
        for item in raw_steps[: max(1, steps_per_call)]:
            if isinstance(item, dict):
                actions.append(_parse_single_action(item))
    if not actions:
        actions = [_parse_single_action(data)]
    while len(actions) < max(1, steps_per_call):
        actions.append(ControllerAction())

    msg = data.get("message")
    if msg is not None:
        msg = str(msg).strip() or None
    thought = data.get("thought")
    if thought is not None:
        thought = str(thought).strip() or None
    notes = data.get("notes")
    if notes is not None:
        notes = str(notes).strip()[:200] or None
    return actions, msg, thought, notes, None


def parse_decision_json(raw_text: str) -> tuple[ControllerAction, str | None, str | None, str | None]:
    """Extract single ControllerAction, message, thought, and optional parse_error from LLM output."""
    actions, msg, thought, _notes, err = parse_decision_chunk_json(raw_text, steps_per_call=1)
    return actions[0], msg, thought, err


class LLMAgent(AgentPolicy):
    """Independent multimodal agent calling Anthropic or OpenAI APIs over httpx."""

    def __init__(
        self,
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
        timeout_sec: float = 45.0,
    ) -> None:
        super().__init__(spec)
        self.num_agents = num_agents
        self.tick_duration_ms = tick_duration_ms
        self.steps_per_call = max(1, steps_per_call)
        self.team_playbook = team_playbook
        self.pre_round_summary = pre_round_summary
        self.pre_round_dialogue = list(pre_round_dialogue or [])
        self.include_prev_frame = include_prev_frame
        self.prev_frame_width = prev_frame_width
        self._prev_frame_b64: str | None = None
        self._personal_notes: str | None = None
        self._recent_actions: deque[str] = deque(maxlen=max(0, spec.memory_turns))
        self._client = httpx.AsyncClient(timeout=timeout_sec)

    def build_pre_round_turns(self) -> tuple[list[tuple[str, str]], str]:
        """Build strictly alternating (role, text) couch dialogue prefix + trailing context for current user turn.

        Each chef sees its own couch messages as `assistant` turns and teammates' messages as `user` turns,
        keeping the system prompt completely free of rigid role rules.
        """
        if not self.pre_round_dialogue:
            return [], ""

        turns: list[tuple[str, str]] = []
        pending_user: list[str] = []
        if self.pre_round_summary:
            pending_user.append(self.pre_round_summary.strip())
        pending_user.append("Between-rounds couch chat with your teammates:")

        for entry in self.pre_round_dialogue:
            msg = str(entry.get("message") or "").strip()
            if not msg:
                continue
            aid = str(entry.get("agent_id") or "")
            color = str(entry.get("chef_color") or "")
            rnd = entry.get("round", 1)
            if aid == self.spec.agent_id:
                if not pending_user:
                    pending_user.append("(continuing couch chat)")
                turns.append(("user", "\n".join(pending_user)))
                pending_user = []
                turns.append(("assistant", msg))
            else:
                pending_user.append(f"  [Couch R{rnd}] {aid} ({color}): {msg}")

        trailing_parts = list(pending_user)
        trailing_parts.append(
            "The new round is now live! Treat your couch chat above as a flexible starting plan—"
            "adapt freely, move anything blocking crates, and use team chat if anything goes off-plan."
        )
        return turns, "\n".join(trailing_parts) + "\n\n"

    async def close(self) -> None:
        await self._client.aclose()

    async def decide(
        self,
        *,
        tick: int,
        frame_png_b64: str,
        chat_history: list[ChatMessage],
        chat_enabled: bool,
    ) -> AgentDecision:
        system_prompt = build_system_prompt(
            self.spec,
            chat_enabled=chat_enabled,
            num_agents=self.num_agents,
            tick_duration_ms=self.tick_duration_ms,
            steps_per_call=self.steps_per_call,
            team_playbook=self.team_playbook,
        )
        prev_frame = self._prev_frame_b64 if self.include_prev_frame else None
        user_text = build_user_text(
            tick=tick,
            chat_history=chat_history,
            chat_enabled=chat_enabled,
            recent_self_actions=list(self._recent_actions),
            tick_duration_ms=self.tick_duration_ms,
            steps_per_call=self.steps_per_call,
            personal_notes=self._personal_notes,
            has_prev_frame=prev_frame is not None,
        )

        prefix_turns, trailing_ctx = self.build_pre_round_turns()
        full_user_text = f"{trailing_ctx}{user_text}" if trailing_ctx else user_text

        t0 = time.perf_counter()
        last_exc: Exception | None = None
        raw_text, in_tok, out_tok = "", 0, 0
        for attempt in range(3):
            try:
                if self.spec.provider == "anthropic":
                    raw_text, in_tok, out_tok = await self._call_anthropic(
                        system_prompt,
                        full_user_text,
                        frame_png_b64,
                        prev_frame_b64=prev_frame,
                        prefix_turns=prefix_turns,
                    )
                elif self.spec.provider == "openai":
                    raw_text, in_tok, out_tok = await self._call_openai_compat(
                        url="https://api.openai.com/v1/chat/completions",
                        api_key_env="OPENAI_API_KEY",
                        system_prompt=system_prompt,
                        user_text=full_user_text,
                        frame_png_b64=frame_png_b64,
                        prev_frame_b64=prev_frame,
                        prefix_turns=prefix_turns,
                    )
                elif self.spec.provider == "gemini":
                    raw_text, in_tok, out_tok = await self._call_gemini(
                        system_prompt,
                        full_user_text,
                        frame_png_b64,
                        prev_frame_b64=prev_frame,
                        prefix_turns=prefix_turns,
                    )
                elif self.spec.provider == "openrouter":
                    raw_text, in_tok, out_tok = await self._call_openai_compat(
                        url="https://openrouter.ai/api/v1/chat/completions",
                        api_key_env="OPENROUTER_API_KEY",
                        system_prompt=system_prompt,
                        user_text=full_user_text,
                        frame_png_b64=frame_png_b64,
                        prev_frame_b64=prev_frame,
                        prefix_turns=prefix_turns,
                        extra_headers={
                            "HTTP-Referer": "https://github.com/overcooked-bench",
                            "X-Title": "overcooked-bench",
                        },
                    )
                else:
                    raise ValueError(f"Unsupported LLM provider: {self.spec.provider}")
                last_exc = None
                break
            except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                retryable = status in (None, 408, 429, 500, 502, 503, 504)
                if not retryable or attempt == 2:
                    break
                delay = (0.75 * (2**attempt)) + random.uniform(0.0, 0.35)
                await asyncio.sleep(delay)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                break

        if last_exc is not None:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return AgentDecision(
                agent_id=self.spec.agent_id,
                player_index=self.spec.player_index,
                latency_ms=round(elapsed_ms, 2),
                parse_error=f"api_error: {last_exc}",
            )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        actions, message, thought, notes, parse_error = parse_decision_chunk_json(
            raw_text, steps_per_call=self.steps_per_call
        )
        action = actions[0]
        queued_actions = actions[1:]
        cost = estimate_call_cost(self.spec.model, in_tok, out_tok)

        if self.include_prev_frame:
            self._prev_frame_b64 = _downscale_frame_b64(frame_png_b64, self.prev_frame_width)
        if notes:
            self._personal_notes = notes

        if self.spec.memory_turns > 0:
            step_strs = []
            for a in actions:
                ms_str = f"({a.move_ms}ms)" if a.move_ms is not None and a.move != Direction.NONE else ""
                s = f"{a.move.value}{ms_str}"
                if a.pickup_drop:
                    s += "+P"
                if a.chop_throw:
                    s += "+C"
                if a.dash:
                    s += "+D"
                step_strs.append(s)
            summary = f"t{tick}: {' -> '.join(step_strs)}"
            if thought:
                summary += f" ({thought[:90]})"
            self._recent_actions.append(summary)

        return AgentDecision(
            agent_id=self.spec.agent_id,
            player_index=self.spec.player_index,
            action=action,
            queued_actions=queued_actions,
            message=message if chat_enabled else None,
            thought=thought,
            notes=notes,
            latency_ms=round(elapsed_ms, 2),
            usage=TokenUsage(
                input_tokens=in_tok,
                output_tokens=out_tok,
                estimated_cost_usd=round(cost, 6),
            ),
            raw_response=raw_text,
            parse_error=parse_error,
        )

    async def _call_anthropic(
        self,
        system_prompt: str,
        user_text: str,
        frame_png_b64: str,
        *,
        prev_frame_b64: str | None = None,
        prefix_turns: list[tuple[str, str]] | None = None,
    ) -> tuple[str, int, int]:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        messages: list[dict] = [
            {"role": role, "content": text} for role, text in (prefix_turns or [])
        ]
        user_content: list[dict] = []
        if prev_frame_b64:
            user_content.append({"type": "text", "text": "[1] Previous frame:"})
            user_content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": _detect_image_mime(prev_frame_b64),
                        "data": prev_frame_b64,
                    },
                }
            )
            user_content.append({"type": "text", "text": "[2] CURRENT frame now:"})
        user_content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": _detect_image_mime(frame_png_b64),
                    "data": frame_png_b64,
                },
            }
        )
        user_content.append({"type": "text", "text": user_text})
        messages.append({"role": "user", "content": user_content})
        resp = await self._client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": self.spec.model,
                "max_tokens": self.spec.max_output_tokens,
                "temperature": self.spec.temperature,
                "system": system_prompt,
                "messages": messages,
            },
        )
        resp.raise_for_status()
        body = resp.json()
        text_parts = [
            block.get("text", "")
            for block in body.get("content", [])
            if block.get("type") == "text"
        ]
        usage = body.get("usage", {})
        return (
            "\n".join(text_parts),
            int(usage.get("input_tokens", 0)),
            int(usage.get("output_tokens", 0)),
        )

    async def _call_gemini(
        self,
        system_prompt: str,
        user_text: str,
        frame_png_b64: str,
        *,
        prev_frame_b64: str | None = None,
        prefix_turns: list[tuple[str, str]] | None = None,
    ) -> tuple[str, int, int]:
        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY (or GOOGLE_API_KEY) is not set")

        model_id = self.spec.model.removeprefix("google/").removeprefix("models/")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"

        thinking_budgets = {
            "none": 0,
            "minimal": 128,
            "low": 512,
            "medium": 2048,
            "high": 4096,
        }
        gen_cfg: dict = {
            "temperature": self.spec.temperature,
            "maxOutputTokens": self.spec.max_output_tokens,
            "responseMimeType": "application/json",
            "thinkingConfig": {
                "thinkingBudget": thinking_budgets.get(self.spec.reasoning_effort, 512)
            },
        }
        contents: list[dict] = [
            {
                "role": "model" if role == "assistant" else "user",
                "parts": [{"text": text}],
            }
            for role, text in (prefix_turns or [])
        ]
        user_parts: list[dict] = []
        if prev_frame_b64:
            user_parts.append({"text": "[1] Previous frame:"})
            user_parts.append(
                {
                    "inlineData": {
                        "mimeType": _detect_image_mime(prev_frame_b64),
                        "data": prev_frame_b64,
                    }
                }
            )
            user_parts.append({"text": "[2] CURRENT frame now:"})
        user_parts.append(
            {
                "inlineData": {
                    "mimeType": _detect_image_mime(frame_png_b64),
                    "data": frame_png_b64,
                }
            }
        )
        user_parts.append({"text": user_text})
        contents.append({"role": "user", "parts": user_parts})
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        resp = await self._client.post(
            url,
            headers={
                "x-goog-api-key": api_key,
                "content-type": "application/json",
            },
            json=payload,
        )
        resp.raise_for_status()
        body = resp.json()
        candidates = body.get("candidates") or []
        text_parts: list[str] = []
        if candidates:
            for part in (candidates[0].get("content") or {}).get("parts") or []:
                if not part.get("thought") and "text" in part:
                    text_parts.append(str(part["text"]))
        usage = body.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount", 0))
        out_tok = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
        return "\n".join(text_parts), in_tok, out_tok

    async def _call_openai_compat(
        self,
        *,
        url: str,
        api_key_env: str,
        system_prompt: str,
        user_text: str,
        frame_png_b64: str,
        prev_frame_b64: str | None = None,
        prefix_turns: list[tuple[str, str]] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[str, int, int]:
        api_key = os.environ.get(api_key_env)
        if not api_key:
            raise RuntimeError(f"{api_key_env} is not set")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        messages: list[dict] = [{"role": "system", "content": system_prompt}]
        for role, text in (prefix_turns or []):
            messages.append({"role": role, "content": text})
        user_content: list[dict] = [{"type": "text", "text": user_text}]
        if prev_frame_b64:
            user_content.append({"type": "text", "text": "[1] Previous frame:"})
            user_content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{_detect_image_mime(prev_frame_b64)};base64,{prev_frame_b64}"
                    },
                }
            )
            user_content.append({"type": "text", "text": "[2] CURRENT frame now:"})
        user_content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{_detect_image_mime(frame_png_b64)};base64,{frame_png_b64}"
                },
            }
        )
        messages.append({"role": "user", "content": user_content})
        payload: dict = {
            "model": self.spec.model,
            "temperature": self.spec.temperature,
            "messages": messages,
        }
        if api_key_env == "OPENROUTER_API_KEY":
            payload["max_tokens"] = self.spec.max_output_tokens
            if self.spec.reasoning_effort == "none":
                payload["reasoning"] = {"enabled": False}
            else:
                payload["reasoning"] = {"effort": self.spec.reasoning_effort}
        else:
            payload["max_completion_tokens"] = self.spec.max_output_tokens
            payload["response_format"] = {"type": "json_object"}

        resp = await self._client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        content = body["choices"][0]["message"]["content"]
        usage = body.get("usage", {})
        return (
            str(content),
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
        )
