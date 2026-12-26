"""Synchronized trajectory logger and standalone HTML replay viewer generator."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from .schemas import EpisodeConfig, EpisodeSummary, TickRecord


class RunRecorder:
    """Writes episode config, frames, ticks.jsonl, summary.json, and replay.html."""

    def __init__(self, run_dir: Path, config: EpisodeConfig, *, resume: bool = False) -> None:
        self.run_dir = run_dir
        self.frames_dir = run_dir / "frames"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        if config.save_frames:
            self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.ticks_path = run_dir / "ticks.jsonl"
        self.config_path = run_dir / "config.json"
        self.summary_path = run_dir / "summary.json"
        if not (resume and self.config_path.exists()):
            self.config_path.write_text(config.model_dump_json(indent=2), encoding="utf-8")
        self._save_frames = config.save_frames

    def load_existing_ticks(self) -> list[TickRecord]:
        if not self.ticks_path.exists():
            return []
        records: list[TickRecord] = []
        valid_lines: list[str] = []
        had_corrupt_tail = False
        for raw in self.ticks_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                records.append(TickRecord.model_validate_json(line))
                valid_lines.append(line)
            except Exception:  # noqa: BLE001
                had_corrupt_tail = True
                break
        if had_corrupt_tail:
            self.ticks_path.write_text(
                ("\n".join(valid_lines) + "\n") if valid_lines else "",
                encoding="utf-8",
            )
        return records

    def save_frame(self, tick: int, frame_png_b64: str) -> str | None:
        if not self._save_frames:
            return None
        ext = "jpg" if frame_png_b64.startswith("/9j/") else "png"
        rel = f"frames/tick_{tick:04d}.{ext}"
        (self.run_dir / rel).write_bytes(base64.b64decode(frame_png_b64))
        return rel

    def append_tick(self, record: TickRecord) -> None:
        with self.ticks_path.open("a", encoding="utf-8") as fh:
            fh.write(record.model_dump_json() + "\n")

    def finalize(self, summary: EpisodeSummary) -> Path:
        replay_path = build_replay_html(self.run_dir)
        summary.replay_html_path = str(replay_path)
        self.summary_path.write_text(summary.model_dump_json(indent=2), encoding="utf-8")
        return replay_path


def build_replay_html(run_dir: Path) -> Path:
    """Generate a self-contained HTML replay viewer with synchronized frames, chat, and buttons."""
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    ticks: list[dict] = []
    ticks_file = run_dir / "ticks.jsonl"
    if ticks_file.exists():
        for line in ticks_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            frame_rel = item.get("frame_path")
            if frame_rel:
                fpath = run_dir / frame_rel
                if fpath.exists():
                    mime = "image/jpeg" if fpath.suffix.lower() in (".jpg", ".jpeg") else "image/png"
                    item["frame_data_uri"] = (
                        f"data:{mime};base64,"
                        + base64.b64encode(fpath.read_bytes()).decode("ascii")
                    )
            ticks.append(item)

    payload_json = json.dumps({"config": config, "ticks": ticks})
    html = _REPLAY_HTML_TEMPLATE.replace("__PAYLOAD_JSON__", payload_json)
    out_path = run_dir / "replay.html"
    out_path.write_text(html, encoding="utf-8")
    return out_path


_REPLAY_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Overcooked Bench — Synchronized Replay</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --green: #22c55e;
    --amber: #f59e0b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 20px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 16px;
  }
  h1 { margin: 0; font-size: 20px; }
  .meta { color: var(--muted); font-size: 13px; }
  .grid {
    display: grid;
    grid-template-columns: minmax(420px, 1.35fr) minmax(320px, 1fr);
    gap: 16px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
  }
  .stage {
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  #frameImg {
    width: 100%;
    border-radius: 8px;
    image-rendering: pixelated;
    background: #020617;
    border: 1px solid var(--border);
  }
  .controls {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  button {
    background: var(--accent);
    color: #020617;
    border: none;
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 600;
    cursor: pointer;
  }
  button.secondary { background: #334155; color: var(--text); }
  input[type=range] { flex: 1; }
  .stats {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 8px;
    font-size: 13px;
  }
  .stat {
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px;
  }
  .stat .k { color: var(--muted); font-size: 11px; text-transform: uppercase; }
  .stat .v { font-size: 16px; font-weight: 700; margin-top: 2px; }
  .chefs {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 10px;
    margin-top: 12px;
  }
  .chef {
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px;
    font-size: 12px;
  }
  .chef-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 6px;
    font-weight: 700;
  }
  .pills { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 6px; }
  .pill {
    padding: 2px 6px;
    border-radius: 4px;
    background: #1e293b;
    border: 1px solid var(--border);
    font-family: ui-monospace, SFMono-Regular, monospace;
    font-size: 11px;
  }
  .pill.on { background: var(--green); color: #020617; border-color: var(--green); font-weight: 700; }
  .thought { color: var(--muted); line-height: 1.35; }
  .chat-log {
    height: 520px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 8px;
    font-size: 13px;
  }
  .msg {
    background: #0f172a;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 10px;
  }
  .msg.current { border-color: var(--accent); }
  .msg .who { font-weight: 700; margin-right: 6px; }
  .msg .time { color: var(--muted); font-size: 11px; }
  .msg.dropped { opacity: 0.55; border-style: dashed; }
</style>
</head>
<body>
<header>
  <div>
    <h1 id="title">Overcooked Bench Replay</h1>
    <div class="meta" id="subtitle"></div>
  </div>
  <div class="meta" id="costBadge"></div>
</header>

<div class="grid">
  <div class="card stage">
    <img id="frameImg" alt="Game frame" />
    <div class="controls">
      <button id="playBtn">Play</button>
      <button id="prevBtn" class="secondary">-1</button>
      <button id="nextBtn" class="secondary">+1</button>
      <input id="scrubber" type="range" min="0" max="0" value="0" />
      <span id="tickLabel" class="meta">0 / 0</span>
    </div>
    <div class="stats">
      <div class="stat"><div class="k">Game Time</div><div class="v" id="stTime">0.0s</div></div>
      <div class="stat"><div class="k">Score</div><div class="v" id="stScore">0</div></div>
      <div class="stat"><div class="k">Dishes</div><div class="v" id="stDishes">0</div></div>
      <div class="stat"><div class="k">Cum. Cost</div><div class="v" id="stCost">$0.00</div></div>
    </div>
    <div class="chefs" id="chefsPanel"></div>
  </div>

  <div class="card">
    <h3 style="margin-top:0;font-size:15px;">Synchronized Team Chat</h3>
    <div class="chat-log" id="chatLog"></div>
  </div>
</div>

<script>
const DATA = __PAYLOAD_JSON__;
const ticks = DATA.ticks || [];
const cfg = DATA.config || {};
let idx = 0;
let timer = null;

document.getElementById("title").textContent = `Overcooked Bench — ${cfg.experiment_name || "Replay"}`;
document.getElementById("subtitle").textContent =
  `Backend: ${cfg.env?.backend || "?"} | Kitchen: ${cfg.env?.kitchen_id || "?"} | Comm: ${cfg.communication?.mode || "?"} | Agents: ${(cfg.agents || []).length}`;

const scrubber = document.getElementById("scrubber");
scrubber.max = Math.max(0, ticks.length - 1);

function render(i) {
  if (!ticks.length) return;
  idx = Math.max(0, Math.min(ticks.length - 1, i));
  scrubber.value = idx;
  const t = ticks[idx];
  document.getElementById("tickLabel").textContent = `Tick ${t.tick} (${idx + 1}/${ticks.length})`;
  if (t.frame_data_uri) {
    document.getElementById("frameImg").src = t.frame_data_uri;
  }
  document.getElementById("stTime").textContent = `${Number(t.game_time_sec || 0).toFixed(1)}s`;
  document.getElementById("stScore").textContent = t.telemetry?.score ?? 0;
  document.getElementById("stDishes").textContent = t.telemetry?.dishes_delivered ?? 0;
  document.getElementById("stCost").textContent = `$${Number(t.cumulative_cost_usd || 0).toFixed(4)}`;

  // Chefs panel
  const chefsEl = document.getElementById("chefsPanel");
  chefsEl.innerHTML = (t.decisions || []).map(d => {
    const a = d.action || {};
    return `
      <div class="chef">
        <div class="chef-head">
          <span>${d.agent_id} (P${d.player_index + 1})</span>
          <span class="meta">${Number(d.latency_ms || 0).toFixed(0)} ms</span>
        </div>
        <div class="pills">
          <span class="pill on">MOVE: ${a.move || "none"}</span>
          <span class="pill ${a.pickup_drop ? "on" : ""}">PICKUP</span>
          <span class="pill ${a.chop_throw ? "on" : ""}">CHOP</span>
          <span class="pill ${a.dash ? "on" : ""}">DASH</span>
        </div>
        <div class="thought">${(d.thought || "").replace(/</g, "&lt;")}</div>
      </div>
    `;
  }).join("");

  // Cumulative chat up to current tick
  const msgs = [];
  for (let k = 0; k <= idx; k++) {
    for (const m of (ticks[k].messages_sent || [])) {
      msgs.push({ ...m, isCurrent: k === idx });
    }
  }
  const chatEl = document.getElementById("chatLog");
  if (!msgs.length) {
    chatEl.innerHTML = `<div class="meta">No messages up to tick ${t.tick}.</div>`;
  } else {
    chatEl.innerHTML = msgs.map(m => `
      <div class="msg ${m.isCurrent ? "current" : ""} ${m.delivered ? "" : "dropped"}">
        <div>
          <span class="who">${m.sender_id} (${m.sender_color})</span>
          <span class="time">t=${Number(m.game_time_sec || 0).toFixed(1)}s${m.delivered ? "" : " [dropped: " + m.rejection_reason + "]"}</span>
        </div>
        <div style="margin-top:4px;">${(m.text || "").replace(/</g, "&lt;")}</div>
      </div>
    `).join("");
    chatEl.scrollTop = chatEl.scrollHeight;
  }
}

document.getElementById("playBtn").onclick = () => {
  if (timer) {
    clearInterval(timer);
    timer = null;
    document.getElementById("playBtn").textContent = "Play";
  } else {
    document.getElementById("playBtn").textContent = "Pause";
    timer = setInterval(() => {
      if (idx + 1 >= ticks.length) {
        clearInterval(timer);
        timer = null;
        document.getElementById("playBtn").textContent = "Play";
      } else {
        render(idx + 1);
      }
    }, 450);
  }
};
document.getElementById("prevBtn").onclick = () => render(idx - 1);
document.getElementById("nextBtn").onclick = () => render(idx + 1);
scrubber.oninput = (e) => render(Number(e.target.value));

render(0);
</script>
</body>
</html>
"""
