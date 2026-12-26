"""Export any overcooked-bench run directory into a shareable MP4 demo video.

Composites each tick's gameplay frame alongside:
  - Top bar: experiment title, kitchen scene, score, dishes delivered, game clock, API cost
  - Bottom strip: per-chef color-coded controller HUD (direction, move_ms, P/C/D buttons, thought)
  - Right sidebar: synchronized live team chat feed (with speaker badges and timestamps)

Encodes to web/QuickTime-compatible H.264 MP4 via imageio-ffmpeg's bundled ffmpeg binary.
"""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

COLOR_MAP: dict[str, tuple[int, int, int]] = {
    "blue": (56, 189, 248),
    "red": (248, 113, 113),
    "green": (74, 222, 128),
    "yellow": (250, 204, 21),
}

DIR_LABELS: dict[str, str] = {
    "none": "HOLD",
    "up": "UP",
    "down": "DOWN",
    "left": "LEFT",
    "right": "RIGHT",
    "up_left": "UP-L",
    "up_right": "UP-R",
    "down_left": "DN-L",
    "down_right": "DN-R",
}


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _load_run(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    cfg = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    summary_path = run_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    ticks: list[dict[str, Any]] = []
    with (run_dir / "ticks.jsonl").open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                ticks.append(json.loads(line))
    return cfg, summary, ticks


def _render_frame(
    *,
    run_dir: Path,
    cfg: dict[str, Any],
    tick_rec: dict[str, Any],
    tick_idx: int,
    total_ticks: int,
    chat_so_far: list[dict[str, Any]],
    fonts: dict[str, Any],
) -> Image.Image:
    W, H = 1440, 740
    TOP_H = 54
    GAME_W, GAME_H = 1024, 576
    BOT_Y = TOP_H + GAME_H
    BOT_H = H - BOT_Y
    SIDE_X = GAME_W
    SIDE_W = W - GAME_W

    canvas = Image.new("RGB", (W, H), (11, 16, 30))
    draw = ImageDraw.Draw(canvas)

    # --- Top HUD bar ---
    draw.rectangle([0, 0, W, TOP_H], fill=(15, 23, 42))
    draw.line([0, TOP_H - 1, W, TOP_H - 1], fill=(51, 65, 85), width=2)

    tel = tick_rec.get("telemetry", {})
    extra = tel.get("extra", {})
    scene = extra.get("scene") or cfg.get("env", {}).get("kitchen_id", "overcooked2")
    comm_mode = cfg.get("communication", {}).get("mode", "unrestricted")
    tick_ms = int(cfg.get("env", {}).get("tick_duration_ms", 500))

    draw.text((18, 14), "OVERCOOKED-BENCH", fill=(248, 250, 252), font=fonts["title"])
    draw.rounded_rectangle([248, 12, 392, 40], radius=6, fill=(30, 41, 59))
    draw.text((258, 17), f"{scene}  {tick_ms}ms", fill=(148, 163, 184), font=fonts["small_b"])

    comm_bg = (20, 83, 45) if comm_mode != "silent" else (127, 29, 29)
    comm_fg = (134, 239, 172) if comm_mode != "silent" else (252, 165, 165)
    comm_lbl = "CHAT" if comm_mode == "unrestricted" else comm_mode.upper()[:8]
    draw.rounded_rectangle([404, 12, 488, 40], radius=6, fill=comm_bg)
    draw.text((422, 17), comm_lbl, fill=comm_fg, font=fonts["small_b"])

    score = int(tel.get("score", 0))
    dishes = int(tel.get("dishes_delivered", 0))
    gtime = float(tel.get("game_time_sec", tick_rec.get("game_time_sec", 0.0)))
    cost = float(tick_rec.get("cumulative_cost_usd", 0.0))

    stats_text = (
        f"SCORE: {score}    |    DISHES: {dishes}    |    "
        f"T={gtime:5.1f}s    |    TICK {tick_idx + 1}/{total_ticks}    |    ${cost:.2f}"
    )
    draw.text((540, 16), stats_text, fill=(226, 232, 240), font=fonts["med_b"])

    # --- Gameplay frame ---
    frame_rel = tick_rec.get("frame_path")
    if frame_rel:
        fp = run_dir / frame_rel
        if fp.exists():
            with Image.open(fp) as im:
                game_im = im.convert("RGB").resize((GAME_W, GAME_H), Image.Resampling.LANCZOS)
                canvas.paste(game_im, (0, TOP_H))

    # --- Bottom per-chef controller HUD ---
    draw.rectangle([0, BOT_Y, GAME_W, H], fill=(15, 23, 42))
    draw.line([0, BOT_Y, GAME_W, BOT_Y], fill=(51, 65, 85), width=2)

    agents_by_id = {a["agent_id"]: a for a in cfg.get("agents", [])}
    decisions = tick_rec.get("decisions", [])
    n_agents = max(1, len(decisions))
    card_w = (GAME_W - 12 * (n_agents + 1)) // n_agents

    for idx, dec in enumerate(decisions):
        cx = 12 + idx * (card_w + 12)
        cy = BOT_Y + 10
        ch = BOT_H - 20
        spec = agents_by_id.get(dec.get("agent_id", ""), {})
        color_name = str(spec.get("chef_color", "blue")).lower()
        accent = COLOR_MAP.get(color_name, (56, 189, 248))

        draw.rounded_rectangle([cx, cy, cx + card_w, cy + ch], radius=8, fill=(30, 41, 59), outline=accent, width=2)
        # Left color bar
        draw.rectangle([cx + 2, cy + 8, cx + 7, cy + ch - 8], fill=accent)

        model_short = str(spec.get("model", "")).split("/")[-1]
        header = f"{dec.get('agent_id', 'chef')} ({color_name.upper()})  ·  {model_short}"
        draw.text((cx + 16, cy + 7), header[:44], fill=accent, font=fonts["small_b"])

        act = dec.get("action", {})
        move_lbl = DIR_LABELS.get(str(act.get("move", "none")), "HOLD")
        move_ms = act.get("move_ms")
        ms_str = f" {move_ms}ms" if move_ms is not None and move_lbl != "HOLD" else ""
        draw.rounded_rectangle([cx + 16, cy + 30, cx + 132, cy + 54], radius=5, fill=(15, 23, 42))
        draw.text((cx + 24, cy + 35), f"{move_lbl}{ms_str}", fill=(248, 250, 252), font=fonts["small_b"])

        bx = cx + 142
        for btn_lbl, key, active_col in (
            ("PICK/DROP", "pickup_drop", (34, 197, 94)),
            ("CHOP", "chop_throw", (249, 115, 22)),
            ("DASH", "dash", (168, 85, 247)),
        ):
            on = bool(act.get(key, False))
            bw = 78 if btn_lbl == "PICK/DROP" else 52
            if bx + bw < cx + card_w - 8:
                draw.rounded_rectangle(
                    [bx, cy + 30, bx + bw, cy + 54],
                    radius=5,
                    fill=active_col if on else (51, 65, 85),
                )
                draw.text(
                    (bx + 8, cy + 35),
                    btn_lbl,
                    fill=(15, 23, 42) if on else (148, 163, 184),
                    font=fonts["tiny_b"],
                )
                bx += bw + 6

        thought = str(dec.get("thought") or "").replace("\n", " ").strip()
        if thought:
            max_chars = max(32, card_w // 7)
            snippet = thought if len(thought) <= max_chars else thought[: max_chars - 1] + "..."
            draw.text((cx + 16, cy + 62), snippet, fill=(203, 213, 225), font=fonts["tiny"])

    # --- Right sidebar: Live Team Chat ---
    draw.rectangle([SIDE_X, TOP_H, W, H], fill=(15, 23, 42))
    draw.line([SIDE_X, TOP_H, SIDE_X, H], fill=(51, 65, 85), width=2)
    draw.text((SIDE_X + 16, TOP_H + 12), "LIVE TEAM CHAT", fill=(248, 250, 252), font=fonts["med_b"])
    draw.line([SIDE_X + 14, TOP_H + 40, W - 14, TOP_H + 40], fill=(51, 65, 85), width=1)

    if comm_mode == "silent":
        draw.text(
            (SIDE_X + 16, TOP_H + 56),
            "Chat disabled (silent condition).",
            fill=(148, 163, 184),
            font=fonts["small"],
        )
    elif not chat_so_far:
        draw.text(
            (SIDE_X + 16, TOP_H + 56),
            "Waiting for first message...",
            fill=(148, 163, 184),
            font=fonts["small"],
        )
    else:
        # Render most recent messages that fit cleanly from bottom up
        visible_msgs = chat_so_far[-10:]
        y_cursor = TOP_H + 52
        rendered_blocks: list[tuple[dict[str, Any], list[str], int]] = []
        for m in visible_msgs:
            lines = textwrap.wrap(str(m.get("text", "")), width=40) or [""]
            bh = 28 + len(lines) * 18 + 10
            rendered_blocks.append((m, lines, bh))

        # Keep only as many trailing messages as fit in the sidebar
        avail_h = H - y_cursor - 14
        kept: list[tuple[dict[str, Any], list[str], int]] = []
        used = 0
        for block in reversed(rendered_blocks):
            if used + block[2] + 8 > avail_h and kept:
                break
            kept.append(block)
            used += block[2] + 8
        kept.reverse()

        for m, lines, bh in kept:
            scolor = COLOR_MAP.get(str(m.get("sender_color", "blue")).lower(), (56, 189, 248))
            is_new = m.get("tick") == tick_rec.get("tick")
            bg = (30, 58, 95) if is_new else (30, 41, 59)
            draw.rounded_rectangle(
                [SIDE_X + 14, y_cursor, W - 14, y_cursor + bh],
                radius=8,
                fill=bg,
                outline=scolor if is_new else (51, 65, 85),
                width=2 if is_new else 1,
            )
            draw.rectangle([SIDE_X + 16, y_cursor + 6, SIDE_X + 20, y_cursor + bh - 6], fill=scolor)
            hdr = f"{m.get('sender_id', 'chef')}  ·  t={float(m.get('game_time_sec', 0.0)):.1f}s"
            draw.text((SIDE_X + 28, y_cursor + 6), hdr, fill=scolor, font=fonts["tiny_b"])
            ly = y_cursor + 24
            for ln in lines:
                draw.text((SIDE_X + 28, ly), ln, fill=(241, 245, 249), font=fonts["small"])
                ly += 18
            y_cursor += bh + 8

    return canvas


def export_run_mp4(
    run_dir: Path,
    *,
    output_path: Path | None = None,
    speed: float = 0.75,
    hold_end_sec: float = 2.0,
) -> Path:
    """Export `run_dir` to an H.264 MP4 with synchronized chat & controller HUD.

    `speed=1.0` matches exact real-time game speed (e.g. 4 fps for 250 ms ticks);
    `speed=0.75` (default) plays slightly slower so viewers can read chat bubbles comfortably.
    """
    import imageio_ffmpeg

    cfg, _summary, ticks = _load_run(run_dir)
    if not ticks:
        raise ValueError(f"No ticks found in {run_dir / 'ticks.jsonl'}")

    tick_ms = max(50, int(cfg.get("env", {}).get("tick_duration_ms", 500)))
    base_fps = 1000.0 / tick_ms
    target_fps = max(1.0, round(base_fps * speed, 2))
    out_fps = 24
    # Repeat each tick frame to hit clean 24fps H.264 playback in all players
    repeats_per_tick = max(1, int(round(out_fps / target_fps)))

    out_path = output_path or (run_dir / "demo.mp4")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    fonts = {
        "title": _load_font(20, bold=True),
        "med_b": _load_font(16, bold=True),
        "small": _load_font(14, bold=False),
        "small_b": _load_font(14, bold=True),
        "tiny": _load_font(12, bold=False),
        "tiny_b": _load_font(12, bold=True),
    }

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg_exe,
        "-y",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-s",
        "1440x740",
        "-pix_fmt",
        "rgb24",
        "-r",
        str(out_fps),
        "-i",
        "-",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "21",
        "-preset",
        "veryfast",
        "-movflags",
        "+faststart",
        str(out_path),
    ]

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None

    chat_so_far: list[dict[str, Any]] = []
    last_raw: bytes | None = None
    try:
        for idx, rec in enumerate(ticks):
            for msg in rec.get("messages_sent", []):
                if msg.get("delivered", True):
                    chat_so_far.append(msg)
            frame = _render_frame(
                run_dir=run_dir,
                cfg=cfg,
                tick_rec=rec,
                tick_idx=idx,
                total_ticks=len(ticks),
                chat_so_far=chat_so_far,
                fonts=fonts,
            )
            raw = frame.tobytes()
            last_raw = raw
            for _ in range(repeats_per_tick):
                proc.stdin.write(raw)

        if last_raw is not None and hold_end_sec > 0:
            for _ in range(int(round(hold_end_sec * out_fps))):
                proc.stdin.write(last_raw)
    finally:
        proc.stdin.close()

    stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    ret = proc.wait()
    if ret != 0:
        raise RuntimeError(f"ffmpeg failed (exit {ret}): {stderr_out[-600:]}")
    return out_path
