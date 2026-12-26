"""Tiny interactive bridge driver for testing menu navigation, stepping, and screenshots."""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:17420"


def client() -> httpx.Client:
    return httpx.Client(
        base_url=BASE,
        timeout=20.0,
        headers={"Connection": "close"},
        limits=httpx.Limits(max_keepalive_connections=0),
    )


def save_frame(data: dict, out_path: str) -> None:
    if "frame_png_b64" in data:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(data["frame_png_b64"]))
        print(f"Saved {data.get('frame_width')}x{data.get('frame_height')} -> {p}")


def main() -> None:
    cmd = sys.argv[1]
    with client() as c:
        if cmd == "health":
            print(json.dumps(c.get("/health").json(), indent=2))
        elif cmd == "unpause":
            print(json.dumps(c.post("/unpause").json(), indent=2))
        elif cmd == "engage":
            n = int(sys.argv[2]) if len(sys.argv) > 2 else 1
            print(json.dumps(c.post("/engage", json={"num_players": n}).json(), indent=2))
        elif cmd == "buttons":
            print(json.dumps(c.get("/ui-buttons").json(), indent=2))
        elif cmd == "click":
            text = sys.argv[2]
            print(json.dumps(c.post("/click-button", json={"text": text}).json(), indent=2))
        elif cmd == "resume-freeze":
            print("click:", json.dumps(c.post("/click-button", json={"text": "RESUME"}).json()))
            time.sleep(0.5)
            data = c.post("/reset", json={}).json()
            save_frame(data, "runs/after_resume.png")
            print("telemetry:", json.dumps(data.get("telemetry", {})))
        elif cmd == "enter-arcade":
            print("engage:", c.post("/engage", json={"num_players": 1}).json().get("scene"))
            time.sleep(1.0)
            # Tap RIGHT briefly to move STORY -> ARCADE
            c.post("/step", json={"tick_ms": 100, "actions": [{"player_index": 0, "move_x": 1.0, "move_y": 0.0, "pickup_drop": False, "chop_throw": False, "dash": False}]})
            c.post("/unpause")
            time.sleep(0.5)
            data = c.post("/reset", json={}).json()
            save_frame(data, "runs/check_arcade.png")
            c.post("/unpause")
            print("buttons:", [b["label"] for b in c.get("/ui-buttons").json().get("buttons", [])])
        elif cmd == "snap":
            out = sys.argv[2] if len(sys.argv) > 2 else "runs/drive.png"
            data = c.post("/reset", json={}).json()
            save_frame(data, out)
            c.post("/unpause")
            print("telemetry:", json.dumps(data.get("telemetry", {})))
        elif cmd == "step":
            # step <move_x> <move_y> <pickup:0|1> <chop:0|1> <dash:0|1> <ms> <out_png>
            mx = float(sys.argv[2])
            my = float(sys.argv[3])
            pu = sys.argv[4] == "1"
            ch = sys.argv[5] == "1"
            da = sys.argv[6] == "1"
            ms = int(sys.argv[7])
            out = sys.argv[8] if len(sys.argv) > 8 else "runs/drive.png"
            payload = {
                "tick_ms": ms,
                "actions": [
                    {
                        "player_index": 0,
                        "move_x": mx,
                        "move_y": my,
                        "pickup_drop": pu,
                        "chop_throw": ch,
                        "dash": da,
                    }
                ],
            }
            data = c.post("/step", json=payload).json()
            save_frame(data, out)
            c.post("/unpause")
            print("telemetry:", json.dumps(data.get("telemetry", {})))
        else:
            raise SystemExit(f"Unknown command: {cmd}")


if __name__ == "__main__":
    main()
