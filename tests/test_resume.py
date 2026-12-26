"""Tests for per-tick checkpoint/resume and agent frame downscaling."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path

from PIL import Image

from overcooked_bench.runner import _downscale_b64_frame, run_episode
from overcooked_bench.schemas import (
    AgentSpec,
    CommunicationConfig,
    CommunicationMode,
    EnvConfig,
    EpisodeConfig,
)


def test_checkpoint_resume_preserves_ticks_and_recovers_partial_line(tmp_path: Path) -> None:
    cfg_part1 = EpisodeConfig(
        experiment_name="resume_test",
        run_id="run_resume_01",
        max_ticks=4,
        save_frames=True,
        output_dir=str(tmp_path),
        env=EnvConfig(backend="mock", tick_duration_ms=250),
        communication=CommunicationConfig(mode=CommunicationMode.UNRESTRICTED),
        agents=[
            AgentSpec(agent_id="p1", player_index=0, chef_color="blue"),
            AgentSpec(agent_id="p2", player_index=1, chef_color="red"),
        ],
    )
    summary1 = asyncio.run(run_episode(cfg_part1))
    assert summary1.ticks_completed == 4

    run_dir = tmp_path / "run_resume_01"
    ticks_file = run_dir / "ticks.jsonl"
    # Simulate a crash that left a truncated trailing JSON line
    with ticks_file.open("a", encoding="utf-8") as fh:
        fh.write('{"tick": 4, "truncated": ')

    cfg_part2 = cfg_part1.model_copy(update={"max_ticks": 8})
    summary2 = asyncio.run(run_episode(cfg_part2, resume_from_dir=run_dir))
    assert summary2.ticks_completed == 8

    rows = [json.loads(ln) for ln in ticks_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [r["tick"] for r in rows] == list(range(8))
    assert (run_dir / "replay.html").exists()


def test_agent_frame_downscale() -> None:
    im = Image.new("RGB", (1024, 576), (20, 40, 80))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    small_b64 = _downscale_b64_frame(b64, 720)
    with Image.open(io.BytesIO(base64.b64decode(small_b64))) as out:
        assert out.size == (720, 405)

    # Already <= 720px should remain untouched
    unchanged = _downscale_b64_frame(small_b64, 720)
    assert unchanged == small_b64


def test_direct_gemini_provider_request_and_parsing(monkeypatch) -> None:
    import httpx
    from overcooked_bench.agents.llm_agent import LLMAgent
    from overcooked_bench.schemas import Direction

    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "internal thought", "thought": True},
                                {
                                    "text": json.dumps(
                                        {
                                            "thought": "Move right to rice.",
                                            "move": "right",
                                            "move_ms": 200,
                                            "pickup_drop": True,
                                            "chop_throw": False,
                                            "dash": False,
                                            "message": "On rice!",
                                        }
                                    )
                                },
                            ]
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 900,
                    "candidatesTokenCount": 55,
                    "thoughtsTokenCount": 25,
                },
            },
        )

    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    spec = AgentSpec(
        agent_id="gem_direct",
        player_index=0,
        chef_color="blue",
        provider="gemini",
        model="google/gemini-3.8-flash",
        reasoning_effort="none",
    )
    agent = LLMAgent(spec, num_agents=2, tick_duration_ms=250)
    agent._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    async def _run():
        try:
            return await agent.decide(
                tick=0,
                frame_png_b64="/9j/fake",
                chat_history=[],
                chat_enabled=True,
            )
        finally:
            await agent.close()

    dec = asyncio.run(_run())
    assert captured["url"].endswith("/models/gemini-3.8-flash:generateContent")
    assert captured["api_key"] == "test-gemini-key"
    assert captured["body"]["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 0
    assert dec.parse_error is None
    assert dec.action.move == Direction.RIGHT
    assert dec.action.move_ms == 200
    assert dec.action.pickup_drop is True
    assert dec.message == "On rice!"
    assert dec.usage.input_tokens == 900
    assert dec.usage.output_tokens == 80
