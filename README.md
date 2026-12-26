# overcooked-bench

Open-source multi-agent emergent cooperation benchmark harness for **real *Overcooked! 2*** (Unity Mono + BepInEx 5).

> **Research question:** Can independently reasoning multimodal AI agents discover, maintain, and repair cooperative strategies through shared experience when every layer of coordination — perception, movement, planning, and communication — must emerge from the models themselves?

## Highlights

- **Strict "Claude Plays Pokémon" perception boundary:** Agents receive *only* the current game screenshot and optional team chat messages, and output low-level controller timelines (`move`, `move_ms`, `pickup_drop`, `chop_throw`, `dash`) plus an optional chat message. Zero game-state coordinates or strategy hints are ever leaked into prompts.
- **Deterministic atomic simulation freeze (`OvercookedBenchBridge` v0.9.1):** Uses *Overcooked! 2*'s own `TimeManager.SetPaused(PauseLayer.Main)` so round timers, cooking pots, fires, and order timers pause with `0.000 s` drift while models think.
- **True 1–4 player local virtual controllers:** Hooks `PCPlayerManager`, `ServerUserSystem`, and `PlayerControls.ControlSchemeData` to spawn distinct **Blue / Red / Green / Yellow** ringed chefs under independent control (works even in background windows).
- **2-step action chunking + half-cycle staggered turns:** Full 250 ms controller precision at 500 ms API call frequency (`steps_per_call: 2`, `stagger_agents: true`), eliminating tick-0 talk-over and cutting API cost in half.
- **Efficiency & reliability built in:** Automatic skipping of uncontrollable/respawning chefs (`ClientPlayerRespawnBehaviour.IsRespawning`), automatic 720 px agent frame downscaling (~35% fewer vision tokens while keeping recorded video full-res), 3× exponential-backoff retries, per-tick checkpoint/resume (`--resume`), and hard per-episode USD budget caps.
- **Hidden evaluation telemetry (never shown to agents):** Logs per-tick score, dishes delivered, failed orders, active fires, burning pots, chef `(x, z)` trajectories, and carried items into `ticks.jsonl` and `sweep_results.csv`.
- **Synchronized replays & broadcast MP4 exporter:** Generates standalone interactive `replay.html` viewers and H.264 `demo.mp4` videos with live team chat sidebar, score/cost HUD, and color-coded per-chef controller overlays.

## Quickstart

```bash
# Install in editable mode (plus optional video exporter & dev tools)
pip install -e ".[video,dev]"

# Copy .env.example and add OPENROUTER_API_KEY (or ANTHROPIC_API_KEY / OPENAI_API_KEY)
cp .env.example .env

# Run unit tests (zero API cost)
pytest -q

# Run a zero-cost mock kitchen episode + interactive replay.html
overcooked-bench run configs/study_4agent_chat.json
```

## CLI Commands

```bash
# Run a single episode (supports resuming an interrupted run directory)
overcooked-bench run configs/live_2agent_astra_neon_250ms.json
overcooked-bench run --resume runs/<run_id> --max-ticks 360

# Run an unattended multi-condition sweep (kitchens x silent/chat x reps)
overcooked-bench sweep configs/sweep_sushi_1_3_ab.json

# Export any recorded run to a broadcast H.264 MP4 with chat + controller HUD
overcooked-bench export-video runs/<run_id>

# Rebuild interactive replay.html
overcooked-bench replay runs/<run_id>

# Bridge diagnostics & controls (with Overcooked! 2 running)
overcooked-bench check-bridge
overcooked-bench engage-players --players 4
overcooked-bench restart-level --scene s_wizard_3_1
overcooked-bench snap --out runs/snap.jpg
```

## Connecting Real *Overcooked! 2* (BepInEx 5)

See [bepinex_plugin/README.md](bepinex_plugin/README.md) for installing BepInEx 5 (macOS or Linux x64) and building `OvercookedBenchBridge.dll` against your local *Overcooked! 2* `Managed/` assemblies.

## Recommended Staggered Benchmark Ladder

1. **Rung 1 — Open Kitchen (`s_sushi_1_2`):** Baseline competence & optional specialization.
2. **Rung 2 — Split Counter + Dishwashing (`s_sushi_1_3`):** Static forced counter handoffs with zero RNG hazards.
3. **Rung 3 — Sealed-Room Pizza (`s_wizard_3_1`):** Two physically sealed rooms requiring two-way ingredient handoffs across center cutting boards.
4. **Rung 4 — Dynamic Hazards (`s_rapids_4_2A`, `s_space_6_2`):** Drifting bamboo rafts and sinking alien acid bridges across 3 islands.
