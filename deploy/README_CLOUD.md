# Parallel Cloud Fleet Deployment Guide (`overcooked-bench`)

Run **6–20 independent teams of multimodal LLMs in parallel** on real *Overcooked! 2* (native Linux x86_64 build) with zero manual UI clicks and 100% deterministic `Time.captureFramerate = 20` physics stepping (`OvercookedBenchBridge v0.9.5`).

## Recommended Cloud Box
- **1× 16 vCPU / 32 GB RAM Ubuntu 22.04/24.04 VM** (e.g., GCP `c3-standard-16` / `e2-standard-16`, AWS `c7i.4xlarge`, or Hetzner `CCX43` — ~$0.40–$0.70/hr, or ~$1.50 total for a 3-hour 6-team study!).
- Optional GPU (L4/T4) speeds up software rendering, **not required** because `OvercookedBenchBridge v0.9.5` pauses `TimeManager` between ticks and steps via `Time.captureFramerate = 20` (exact 50 ms per frame regardless of real FPS).
- Attach a small persistent disk (50 GB) for the game install + recorded `runs/fleet/` MP4s and JSONL logs.

## Quickstart (10 minutes)

1. **Clone repo & copy built bridge DLL** (or build on-box):
   ```bash
   git clone <your-repo-url> overcooked-bench && cd overcooked-bench
   ```
   Copy `bepinex_plugin/bin/Release/net35/OvercookedBenchBridge.dll` (`v0.9.5+`) into place if not building on the VM.

2. **Bootstrap SteamCMD, Overcooked! 2 Linux, BepInEx 5, and 6 Docker workers:**
   ```bash
   STEAM_USER=<your_steam_username> bash deploy/setup_linux_vm.sh
   ```
   *(Steam prompts once for password + Steam Guard to download your licensed copy of Overcooked! 2 AppID `728880`. Containers share the read-only game mount with isolated writable logs/saves.)*

3. **Configure API keys in `.env`:**
   ```bash
   cp .env.example .env
   # Set OPENROUTER_API_KEY=... (or direct ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY)
   ```

4. **Launch the 6-team parallel study:**
   ```bash
   source .venv/bin/activate
   overcooked-bench fleet configs/fleet_sushi_1_2_6teams.json
   ```

## What Happens Automatically
- Each worker boots *Overcooked! 2* on its own headless `Xvfb :99` display (`1280×720`) and listens on `127.0.0.1:17421..17426`.
- `overcooked-bench fleet` dispatches one team per worker, auto-boots each container straight from `StartScreen` → Arcade Couch → `s_sushi_1_2` (`POST /auto-boot`), runs full multi-attempt campaigns with **2-round conversational Couch Debriefs**, and exports `demo.mp4` + `replay.html`.
- **Self-healing:** If any container hangs, `fleet.py` runs `docker restart oc2-worker-N`, waits for `/health`, and resumes that job from its last completed attempt (`campaign --resume`).
- **Live leaderboard:** Watch `runs/fleet/<fleet_id>/fleet_report.md` and `fleet_leaderboard.csv` update as each team finishes.
