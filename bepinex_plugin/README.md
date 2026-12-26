# BepInEx 5 Bridge Plugin for Overcooked! 2 (macOS Steam)

This C# plugin runs inside *Overcooked! 2*'s Unity Mono runtime and exposes a local HTTP bridge (`http://127.0.0.1:17420`) that the Python harness uses for:

1. **Exact 500 ms simulation steps** (`Time.timeScale = 0` while LLM agents think; `Time.timeScale = 1` for 500 ms of game time).
2. **Clean screenshots** via `ScreenCapture.CaptureScreenshotAsTexture()` (no pause-menu overlay).
3. **4 independent virtual controllers** via Harmony patches on *Overcooked! 2*'s input provider (no macOS HID driver signing required).

## One-time setup after installing Overcooked! 2 on Steam

1. **Install .NET SDK** (needed once to compile the DLL):
   ```bash
   brew install --cask dotnet-sdk
   ```
2. **Install BepInEx 5 (macOS Universal)** from https://github.com/BepInEx/BepInEx/releases:
   - Extract `BepInEx_macos_universal_5.x.x.zip` into:
     `~/Library/Application Support/Steam/steamapps/common/Overcooked! 2/`
   - Make the wrapper executable:
     ```bash
     chmod +x "$HOME/Library/Application Support/Steam/steamapps/common/Overcooked! 2/run_bepinex.sh"
     ```
   - In Steam → *Overcooked! 2* → **Properties → Launch Options**:
     ```bash
     "$HOME/Library/Application Support/Steam/steamapps/common/Overcooked! 2/run_bepinex.sh" %command%
     ```
   - Launch once so BepInEx initializes `BepInEx/plugins/` (allow `libdoorstop.dylib` in macOS Privacy & Security if prompted).
3. **Bind Assembly-CSharp input & telemetry hooks** in `Plugin.cs`:
   - Once `Assembly-CSharp.dll` is on disk, we will inspect the exact method signatures of `PCPadInputProvider` and `ClientKitchenFlowControllerBase` and drop the Harmony patches into `Plugin.cs`.
4. **Build & deploy**:
   ```bash
   dotnet build OvercookedBenchBridge.csproj -c Release
   cp bin/Release/net472/OvercookedBenchBridge.dll \
     "$HOME/Library/Application Support/Steam/steamapps/common/Overcooked! 2/BepInEx/plugins/"
   ```
5. **Verify the bridge from Python**:
   ```bash
   PYTHONPATH=src python3 -m overcooked_bench.cli check-bridge
   ```
