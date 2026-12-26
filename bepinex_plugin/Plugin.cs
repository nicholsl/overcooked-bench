using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using BepInEx;
using HarmonyLib;
using InControl;
using Team17.Online;
using UnityEngine;
using UnityEngine.SceneManagement;
using UnityEngine.UI;

namespace OvercookedBenchBridge
{
    /// <summary>
    /// Local HTTP bridge running inside Overcooked! 2 (Unity Mono / BepInEx 5).
    ///
    /// v0.6.0 features:
    ///   - Forces windowed 1280x720 mode so Overcooked! 2 doesn't hijack fullscreen macOS Spaces.
    ///   - True atomic gameplay pause via Overcooked! 2's TimeManager.SetPaused(PauseLayer.Main)
    ///     (freezes chefs, round timer, cooking pots, fires, and order timers with 0.000s drift).
    ///   - 1-call clean level restart / switch via ServerMessenger.LoadLevel.
    ///   - Independent virtual controllers for up to 4 chefs + background menu focus patch.
    ///   - Fast 1024px JPEG screenshot encoding (~70-90 KB per frame vs ~800 KB PNG).
    ///
    /// Endpoints on http://127.0.0.1:17420/:
    ///   GET  /health        -> bridge status, scene, pause state, bound chefs, eval telemetry
    ///   GET  /ui-buttons    -> list active Unity UI buttons
    ///   POST /click-button  -> invoke onClick on matching UI button
    ///   POST /windowed      -> switch to windowed WxH (default 1280x720)
    ///   POST /engage        -> register 4 virtual pads & pulse engagement
    ///   POST /restart-level -> restart current (or specified) kitchen cleanly via MultiplayerController
    ///   POST /reset         -> freeze gameplay via TimeManager and return initial frame
    ///   POST /step          -> unpause gameplay for exact tick_ms, re-freeze, return frame
    ///   POST /unpause       -> release virtual override and unpause gameplay
    /// </summary>
    [BepInPlugin("ai.overcookedbench.bridge", "OvercookedBenchBridge", "0.9.5")]
    public class Plugin : BaseUnityPlugin
    {
        private string _listenPrefix = "http://127.0.0.1:17420/";
        private int _listenPort = 17420;

        public static Plugin Instance { get; private set; }

        private HttpListener _listener;
        private Thread _httpThread;
        private readonly object _queueLock = new object();
        private readonly Queue<Action> _mainThreadQueue = new Queue<Action>();
        private readonly object _pauseToken = new object();
        private Harmony _harmony;

        // Up to 4 independent virtual controllers (player indices 0..3)
        public static readonly VirtualPadState[] VirtualPads = new VirtualPadState[4]
        {
            new VirtualPadState(),
            new VirtualPadState(),
            new VirtualPadState(),
            new VirtualPadState(),
        };

        public static volatile bool OverrideInputs = false;
        public static volatile bool ExposeVirtualPads = false;
        public static volatile bool GameplayPaused = false;
        public static readonly bool[] EngagePulse = new bool[4];

        private static bool _virtualActionSetsInjected = false;
        private bool _harmonyPatched = false;
        private int _harmonyFailCount = 0;
        private bool _windowedApplied = false;

        public static long InputHookHits = 0;
        public static long VirtualValueHits = 0;
        public static int BoundChefCount = 0;
        public static string LastStepBody = "";
        public static string LastAppliedPad0 = "";
        private static readonly List<VirtualLogicalButton> _boundButtons = new List<VirtualLogicalButton>();

        private float _nextWindowCheck;
        private string _lastCoroutineResult;
        private string _cachedStarKey = "";
        private int _cachedStar1, _cachedStar2, _cachedStar3, _cachedStar4;

        private void Awake()
        {
            Instance = this;
            gameObject.hideFlags = HideFlags.HideAndDontSave;
            Application.runInBackground = true;
            try
            {
                Screen.SetResolution(1280, 720, false);
                _windowedApplied = true;
            }
            catch (Exception ex)
            {
                Logger.LogWarning($"Initial windowed SetResolution failed: {ex.Message}");
            }

            try
            {
                string host = Environment.GetEnvironmentVariable("OVERCOOKED_BRIDGE_HOST");
                if (string.IsNullOrEmpty(host)) host = "127.0.0.1";
                string portEnv = Environment.GetEnvironmentVariable("OVERCOOKED_BRIDGE_PORT");
                if (!int.TryParse(portEnv, out _listenPort) || _listenPort <= 0 || _listenPort > 65535)
                    _listenPort = 17420;
                _listenPrefix = $"http://{host}:{_listenPort}/";

                StartHttpServer();
                Logger.LogInfo($"OvercookedBenchBridge v0.9.5 listening on {_listenPrefix}");
            }
            catch (Exception ex)
            {
                Logger.LogError($"Failed to start HTTP server: {ex}");
            }
        }

        private void TryApplyDeferredPatches()
        {
            if (_harmonyPatched || _harmonyFailCount >= 5) return;
            try
            {
                if (!PlayerInputLookup.IsAwake())
                    return;

                try
                {
                    if (GameUtils.GetDebugConfig() == null)
                        return;
                }
                catch
                {
                    return;
                }

                // Re-apply windowed 1280x720 once Unity finishes loading user graphics prefs
                if (Screen.fullScreen)
                {
                    Screen.SetResolution(1280, 720, false);
                }

                _harmony = new Harmony("ai.overcookedbench.bridge");
                _harmony.PatchAll();

                var padValCanProcess = AccessTools.Method(
                    typeof(LogicalPadValue<PCPadInputProvider>),
                    "CanProcessInput"
                );
                var prefix = new HarmonyMethod(typeof(Patch_CanProcessInput), nameof(Patch_CanProcessInput.Prefix));
                if (padValCanProcess != null)
                    _harmony.Patch(padValCanProcess, prefix: prefix);

                _harmonyPatched = true;
                Logger.LogInfo("Harmony patches applied cleanly (PCPadInputProvider + CanProcessInput + BackgroundUI).");
            }
            catch (Exception ex)
            {
                _harmonyFailCount++;
                Logger.LogError($"Deferred Harmony patch attempt {_harmonyFailCount} failed: {ex}");
            }
        }

        private void Update()
        {
            TryApplyDeferredPatches();

            if (Screen.fullScreen && Time.realtimeSinceStartup >= _nextWindowCheck)
            {
                Screen.SetResolution(1280, 720, false);
                _nextWindowCheck = Time.realtimeSinceStartup + 1.0f;
            }

            while (true)
            {
                Action work = null;
                lock (_queueLock)
                {
                    if (_mainThreadQueue.Count > 0)
                        work = _mainThreadQueue.Dequeue();
                }
                if (work == null) break;

                try
                {
                    work();
                }
                catch (Exception ex)
                {
                    Logger.LogError($"Main-thread bridge error: {ex}");
                }
            }
        }

        private void OnDestroy()
        {
            SetGameplayPaused(false);
            OverrideInputs = false;
            ExposeVirtualPads = false;
            try
            {
                _listener?.Stop();
                _listener?.Close();
            }
            catch
            {
                // Ignore shutdown exceptions
            }
            _harmony?.UnpatchSelf();
        }

        /// <summary>
        /// Uses Overcooked! 2's native TimeManager arbitration pause so chefs, stoves,
        /// fires, order timers, and round timers all freeze cleanly with zero drift
        /// (without opening the pause menu UI).
        /// </summary>
        private void SetGameplayPaused(bool paused)
        {
            GameplayPaused = paused;
            try
            {
                var tm = GameUtils.RequestManager<TimeManager>();
                if (tm != null)
                {
                    tm.SetPaused(TimeManager.PauseLayer.Main, paused, _pauseToken);
                }
            }
            catch (Exception ex)
            {
                Logger.LogWarning($"TimeManager.SetPaused({paused}) failed: {ex.Message}");
            }
        }

        private void StartHttpServer()
        {
            _listener = new HttpListener();
            _listener.Prefixes.Add(_listenPrefix);
            _listener.Start();

            _httpThread = new Thread(HttpLoop) { IsBackground = true };
            _httpThread.Start();
        }

        private void HttpLoop()
        {
            while (_listener != null && _listener.IsListening)
            {
                try
                {
                    var ctx = _listener.GetContext();
                    ThreadPool.QueueUserWorkItem(_ => HandleRequest(ctx));
                }
                catch (HttpListenerException)
                {
                    break;
                }
                catch (Exception ex)
                {
                    Logger.LogError($"HTTP loop error: {ex}");
                }
            }
        }

        private void HandleRequest(HttpListenerContext ctx)
        {
            try
            {
                var path = (ctx.Request.Url.AbsolutePath ?? "").TrimEnd('/').ToLowerInvariant();
                var body = "";
                if (ctx.Request.HasEntityBody)
                {
                    using (var reader = new StreamReader(ctx.Request.InputStream, Encoding.UTF8))
                    {
                        body = reader.ReadToEnd();
                    }
                }

                string responseJson;
                if (path == "/health")
                {
                    responseJson = RunOnMainThreadSync(BuildHealthJson);
                }
                else if (path == "/unpause")
                {
                    responseJson = RunOnMainThreadSync(() =>
                    {
                        OverrideInputs = false;
                        ClearVirtualPads();
                        SetGameplayPaused(false);
                        return "{\"status\":\"unpaused\"}";
                    });
                }
                else if (path == "/windowed")
                {
                    responseJson = RunOnMainThreadSync(() =>
                    {
                        int w = MiniJson.ReadInt(body, "width", 1280);
                        int h = MiniJson.ReadInt(body, "height", 720);
                        Screen.SetResolution(w, h, false);
                        return $"{{\"status\":\"windowed\",\"width\":{w},\"height\":{h},\"fullscreen\":{(Screen.fullScreen ? "true" : "false")}}}";
                    });
                }
                else if (path == "/engage")
                {
                    responseJson = RunCoroutineSync(EngageVirtualPlayersCoroutine(body));
                }
                else if (path == "/auto-boot")
                {
                    responseJson = RunCoroutineSync(AutoBootCoroutine(body), 60000);
                }
                else if (path == "/ui-buttons")
                {
                    responseJson = RunOnMainThreadSync(ListUiButtonsJson);
                }
                else if (path == "/click-button")
                {
                    responseJson = RunOnMainThreadSync(() => ClickUiButtonJson(body));
                }
                else if (path == "/restart-level")
                {
                    responseJson = RunOnMainThreadSync(() => RestartLevelJson(body));
                }
                else if (path == "/reset")
                {
                    responseJson = RunCoroutineSync(ResetAndCaptureCoroutine());
                }
                else if (path == "/step")
                {
                    responseJson = RunCoroutineSync(StepAndCaptureCoroutine(body));
                }
                else
                {
                    ctx.Response.StatusCode = 404;
                    WriteJson(ctx.Response, "{\"error\":\"not_found\"}");
                    return;
                }

                ctx.Response.StatusCode = 200;
                WriteJson(ctx.Response, responseJson);
            }
            catch (Exception ex)
            {
                Logger.LogError($"HTTP {ctx.Request.Url?.AbsolutePath} error: {ex.Message}");
                ctx.Response.StatusCode = 500;
                WriteJson(ctx.Response, $"{{\"error\":\"{Escape(ex.ToString())}\"}}");
            }
        }

        private void EnsureGameSessionPersistence(string targetScene)
        {
            try
            {
                var gameSession = GameUtils.GetGameSession();
                if (gameSession != null)
                {
                    var persist = gameSession.gameObject.GetComponent<PersistentObject>();
                    if (persist != null)
                    {
                        persist.AddPersistingLevel("Lobbies");
                        persist.AddPersistingLevel("Loading");
                        if (!string.IsNullOrEmpty(targetScene))
                            persist.AddPersistingLevel(targetScene);
                    }
                    if (gameSession.TypeSettings != null && string.IsNullOrEmpty(gameSession.TypeSettings.WorldMapScene))
                    {
                        gameSession.TypeSettings.WorldMapScene = "Lobbies";
                    }
                }
            }
            catch (Exception ex)
            {
                Logger.LogWarning($"EnsureGameSessionPersistence (GameSession) warning: {ex.Message}");
            }

            try
            {
                var lobbyCtrl = UnityEngine.Object.FindObjectOfType<ServerLobbyFlowController>();
                if (lobbyCtrl != null)
                {
                    var lobbyInfoField = AccessTools.Field(typeof(ServerLobbyFlowController), "m_lobbyInfo");
                    var lobbyInfo = lobbyInfoField?.GetValue(lobbyCtrl) as Component;
                    if (lobbyInfo != null)
                    {
                        var lp = lobbyInfo.gameObject.GetComponent<PersistentObject>();
                        if (lp != null && !string.IsNullOrEmpty(targetScene))
                            lp.AddPersistingLevel(targetScene);
                    }
                }
            }
            catch (Exception ex)
            {
                Logger.LogWarning($"EnsureGameSessionPersistence (LobbyInfo) warning: {ex.Message}");
            }
        }

        private string RestartLevelJson(string body)
        {
            OverrideInputs = false;
            ClearVirtualPads();
            SetGameplayPaused(false);

            string currentScene = SceneManager.GetActiveScene().name;
            string target = MiniJson.ReadString(body, "scene", currentScene);
            if (string.IsNullOrEmpty(target)) target = currentScene;

            EnsureGameSessionPersistence(target);

            var mc = GameUtils.RequestManager<MultiplayerController>();
            if (mc != null)
            {
                mc.StopSynchronisation();
            }
            var smType = AccessTools.TypeByName("ServerMessenger");
            var loadLevel = smType != null
                ? AccessTools.Method(smType, "LoadLevel", new[] { typeof(string), typeof(GameState), typeof(bool), typeof(GameState) })
                : null;
            if (loadLevel != null)
            {
                loadLevel.Invoke(null, new object[] { target, GameState.LoadKitchen, true, GameState.RunLevelIntro });
                return $"{{\"status\":\"restarting\",\"scene\":\"{Escape(target)}\"}}";
            }
            return "{\"status\":\"restart_method_not_found\"}";
        }

        private IEnumerator AutoBootCoroutine(string body)
        {
            string targetScene = MiniJson.ReadString(body, "scene", "s_wizard_3_1");
            int numPlayers = MiniJson.ReadInt(body, "num_players", 4);
            if (numPlayers < 1) numPlayers = 1;
            if (numPlayers > 4) numPlayers = 4;

            OverrideInputs = false;
            ClearVirtualPads();
            SetGameplayPaused(false);
            ExposeVirtualPads = true;
            EnsureVirtualActionSets();

            Logger.LogInfo($"AutoBoot starting: scene={targetScene}, num_players={numPlayers}, current_scene={SceneManager.GetActiveScene().name}");

            // Stage 1: If on StartScreen, pulse engagement on Pad 0, then click Arcade -> Couch Play
            if (SceneManager.GetActiveScene().name == "StartScreen")
            {
                var pm = UnityEngine.Object.FindObjectOfType<PCPlayerManager>();
                if (!IsSlotEngaged(pm, EngagementSlot.One))
                {
                    float engDeadline = Time.realtimeSinceStartup + 12.0f;
                    int pulseCount = 0;
                    while (Time.realtimeSinceStartup < engDeadline && !IsSlotEngaged(pm, EngagementSlot.One))
                    {
                        pulseCount++;
                        Logger.LogInfo($"AutoBoot: pulsing Pad 0 engagement (attempt {pulseCount})");
                        EngagePulse[0] = true;
                        yield return new WaitForSecondsRealtime(0.35f);
                        EngagePulse[0] = false;

                        float waitUntil = Time.realtimeSinceStartup + 2.5f;
                        while (Time.realtimeSinceStartup < waitUntil && !IsSlotEngaged(pm, EngagementSlot.One))
                        {
                            yield return new WaitForSecondsRealtime(0.15f);
                            pm = pm ?? UnityEngine.Object.FindObjectOfType<PCPlayerManager>();
                        }
                    }
                }

                // Wait for profile load & FrontendCoopTabOptions + T17FrontendFlow to initialize
                FrontendCoopTabOptions coopTab = null;
                float menuDeadline = Time.realtimeSinceStartup + 14.0f;
                while (Time.realtimeSinceStartup < menuDeadline)
                {
                    if (T17FrontendFlow.Instance != null)
                    {
                        var tabs = Resources.FindObjectsOfTypeAll<FrontendCoopTabOptions>();
                        if (tabs != null)
                        {
                            foreach (var t in tabs)
                            {
                                if (t != null && t.gameObject != null && t.gameObject.scene.IsValid())
                                {
                                    coopTab = t;
                                    break;
                                }
                            }
                        }
                    }
                    if (coopTab != null && IsSlotEngaged(pm, EngagementSlot.One))
                        break;
                    yield return new WaitForSecondsRealtime(0.25f);
                    pm = pm ?? UnityEngine.Object.FindObjectOfType<PCPlayerManager>();
                }

                // Small settle for profile/shutter startup before entering Arcade Couch Play
                yield return new WaitForSecondsRealtime(1.2f);

                if (coopTab != null)
                {
                    Logger.LogInfo("AutoBoot: invoking FrontendCoopTabOptions.OnCouchPlayClicked()");
                    var onCouch = AccessTools.Method(typeof(FrontendCoopTabOptions), "OnCouchPlayClicked");
                    onCouch?.Invoke(coopTab, null);

                    float lobbyDeadline = Time.realtimeSinceStartup + 15.0f;
                    while (Time.realtimeSinceStartup < lobbyDeadline && SceneManager.GetActiveScene().name != "Lobbies")
                    {
                        yield return new WaitForSecondsRealtime(0.25f);
                    }
                    Logger.LogInfo($"AutoBoot: post-CouchPlay scene={SceneManager.GetActiveScene().name}");
                }
                else
                {
                    Logger.LogWarning("AutoBoot: FrontendCoopTabOptions not found on StartScreen.");
                }
            }

            // Stage 2: Settle in Lobbies / current scene, then engage target player count
            if (SceneManager.GetActiveScene().name == "Lobbies")
            {
                float lobbyReadyDeadline = Time.realtimeSinceStartup + 8.0f;
                while (Time.realtimeSinceStartup < lobbyReadyDeadline && UnityEngine.Object.FindObjectOfType<ServerLobbyFlowController>() == null)
                {
                    yield return new WaitForSecondsRealtime(0.2f);
                }
                yield return new WaitForSecondsRealtime(0.6f);
            }

            var engageRoutine = EngageVirtualPlayersCoroutine($"{{\"num_players\":{numPlayers},\"include_slot_one\":false}}");
            while (engageRoutine.MoveNext())
            {
                yield return engageRoutine.Current;
            }

            // Stage 3: Load the requested kitchen scene and wait for chefs to become controllable
            if (!string.IsNullOrEmpty(targetScene))
            {
                bool alreadyInTarget = SceneManager.GetActiveScene().name == targetScene
                    && UnityEngine.Object.FindObjectOfType<ClientKitchenFlowControllerBase>() != null
                    && UnityEngine.Object.FindObjectsOfType<PlayerControls>().Length == numPlayers;

                if (!alreadyInTarget)
                {
                    Logger.LogInfo($"AutoBoot: loading kitchen scene '{targetScene}' for {numPlayers} chefs");
                    RestartLevelJson($"{{\"scene\":\"{Escape(targetScene)}\"}}");

                    float loadDeadline = Time.realtimeSinceStartup + 20.0f;
                    while (Time.realtimeSinceStartup < loadDeadline)
                    {
                        if (SceneManager.GetActiveScene().name == targetScene
                            && UnityEngine.Object.FindObjectOfType<ClientKitchenFlowControllerBase>() != null
                            && UnityEngine.Object.FindObjectsOfType<PlayerControls>().Length >= numPlayers)
                        {
                            break;
                        }
                        yield return new WaitForSecondsRealtime(0.25f);
                    }
                }

                // Wait for 3-2-1-GO intro to finish so chefs are directly controllable
                float readyDeadline = Time.realtimeSinceStartup + 14.0f;
                while (Time.realtimeSinceStartup < readyDeadline)
                {
                    var pcs = UnityEngine.Object.FindObjectsOfType<PlayerControls>();
                    if (pcs != null && pcs.Length >= numPlayers)
                    {
                        bool anyDirect = false;
                        for (int i = 0; i < pcs.Length; i++)
                        {
                            if (pcs[i] != null && pcs[i].GetDirectlyUnderPlayerControl())
                            {
                                anyDirect = true;
                                break;
                            }
                        }
                        if (anyDirect) break;
                    }
                    yield return new WaitForSecondsRealtime(0.25f);
                }
            }

            BindAllChefsInScene();
            _lastCoroutineResult = BuildHealthJson();
        }

        public static void EnsureVirtualActionSets()
        {
            if (_virtualActionSetsInjected) return;
            try
            {
                var field = AccessTools.Field(typeof(PCPadInputProvider), "m_allDevices");
                var devices = field?.GetValue(null) as List<StandardActionSet>;
                if (devices == null) return;

                while (devices.Count < 4)
                {
                    var dummy = StandardActionSet.CreateForJoystick(InputDevice.Null);
                    devices.Add(dummy);
                }
                _virtualActionSetsInjected = true;
                Instance?.Logger.LogInfo($"Virtual action sets ready (total devices: {devices.Count})");
            }
            catch (Exception ex)
            {
                Instance?.Logger.LogWarning($"EnsureVirtualActionSets failed: {ex.Message}");
            }
        }

        public static int ResolvePlayerIndexForPad(ControlPadInput.PadNum pad)
        {
            try
            {
                if (PlayerInputLookup.IsAwake())
                {
                    for (int i = 0; i < 4; i++)
                    {
                        var assigned = PlayerInputLookup.GetPadForPlayer((PlayerInputLookup.Player)i);
                        if (assigned == pad)
                            return i;
                    }
                }
            }
            catch { }

            int raw = (int)pad;
            return (raw >= 0 && raw < 4) ? raw : -1;
        }

        private static bool IsSlotEngaged(PCPlayerManager pm, EngagementSlot slot)
        {
            if (pm == null) return false;
            try
            {
                if (pm.GetUser(slot) != null) return true;
            }
            catch { }
            try
            {
                var m = AccessTools.Method(typeof(PCPlayerManager), "IsEngaged", new[] { typeof(EngagementSlot) });
                if (m != null)
                    return (bool)m.Invoke(pm, new object[] { slot });
            }
            catch { }
            return false;
        }

        private IEnumerator EngageVirtualPlayersCoroutine(string body)
        {
            int numPlayers = MiniJson.ReadInt(body, "num_players", 4);
            bool includeSlotOne = MiniJson.ReadBool(body, "include_slot_one", false);
            int count = numPlayers > 0 ? Math.Min(4, numPlayers) : 4;
            ExposeVirtualPads = true;
            EnsureVirtualActionSets();
            SetGameplayPaused(false);

            bool wasLocked = false;
            try
            {
                wasLocked = ServerUserSystem.EngagementsLocked;
                if (wasLocked)
                {
                    ServerUserSystem.UnlockEngagement();
                    Logger.LogInfo("Temporarily unlocked ServerUserSystem engagements.");
                }
            }
            catch (Exception ex)
            {
                Logger.LogWarning($"UnlockEngagement check failed: {ex.Message}");
            }

            int startSlot = includeSlotOne ? 0 : 1;
            var pm = UnityEngine.Object.FindObjectOfType<PCPlayerManager>();
            if (pm != null)
            {
                var engageMethod = AccessTools.Method(
                    typeof(PCPlayerManager),
                    "EngagePadToSlot",
                    new[] { typeof(ControlPadInput.PadNum), typeof(EngagementSlot) }
                );
                for (int i = startSlot; i < count; i++)
                {
                    var slot = (EngagementSlot)i;
                    if (!IsSlotEngaged(pm, slot) && engageMethod != null)
                    {
                        try
                        {
                            engageMethod.Invoke(pm, new object[] { (ControlPadInput.PadNum)i, slot });
                            Logger.LogInfo($"Engaged virtual pad {i} into slot {slot}.");
                        }
                        catch (Exception ex)
                        {
                            Logger.LogWarning($"EngagePadToSlot({i}) failed: {ex.Message}");
                        }
                        yield return new WaitForSecondsRealtime(0.2f);
                    }
                }
            }
            else
            {
                for (int i = startSlot; i < count; i++)
                {
                    EngagePulse[i] = true;
                    yield return new WaitForSecondsRealtime(0.2f);
                    EngagePulse[i] = false;
                    yield return new WaitForSecondsRealtime(0.15f);
                }
            }

            // Ensure every slot 0..count-1 is registered in ServerUserSystem.m_Users
            try
            {
                if (ServerUserSystem.m_Users != null)
                {
                    for (int i = 0; i < count; i++)
                    {
                        var slot = (EngagementSlot)i;
                        bool exists = false;
                        for (int u = 0; u < ServerUserSystem.m_Users.Count; u++)
                        {
                            if (ServerUserSystem.m_Users._items[u].Engagement == slot)
                            {
                                exists = true;
                                break;
                            }
                        }
                        if (!exists)
                        {
                            TeamID team = ServerUserSystem.m_Users.Count > 0
                                ? ServerUserSystem.m_Users._items[0].Team
                                : (TeamID)2;
                            ServerUserSystem.AddUser(
                                true,
                                ServerUserSystem.s_LocalMachineId,
                                null,
                                0u,
                                0u,
                                slot,
                                (PadSide)2,
                                team,
                                (User.PartyPersistance)1,
                                null,
                                127u,
                                $"Chef {i + 1}",
                                (User.SplitStatus)2
                            );
                            Logger.LogInfo($"Added local user for slot {slot} to ServerUserSystem.");
                        }
                    }
                    // Remove excess local users if scaling down (e.g. 4 players -> 2 players)
                    for (int u = ServerUserSystem.m_Users.Count - 1; u >= 0; u--)
                    {
                        var usr = ServerUserSystem.m_Users._items[u];
                        if ((int)usr.Engagement >= count)
                        {
                            ServerUserSystem.RemoveUser(usr, true);
                            Logger.LogInfo($"Removed excess local user for slot {usr.Engagement}.");
                        }
                    }
                    AccessTools.Method(typeof(ServerUserSystem), "UpdatePlayersColourAssignments")?.Invoke(null, null);
                }
            }
            catch (Exception ex)
            {
                Logger.LogWarning($"ServerUserSystem sync failed: {ex.Message}");
            }

            try
            {
                if (wasLocked)
                    ServerUserSystem.LockEngagement();
            }
            catch { }

            _lastCoroutineResult = BuildHealthJson();
        }

        private IEnumerator ResetAndCaptureCoroutine()
        {
            ClearVirtualPads();
            BindAllChefsInScene();
            OverrideInputs = true;
            SetGameplayPaused(true);
            yield return new WaitForEndOfFrame();
            _lastCoroutineResult = BuildObservationJson();
        }

        private static void ApplyActionTimeline(ActionPayload[] actions, float elapsed, float targetSec)
        {
            for (int i = 0; i < VirtualPads.Length; i++)
                VirtualPads[i].Reset();

            if (actions == null) return;
            foreach (var act in actions)
            {
                if (act.player_index < 0 || act.player_index >= VirtualPads.Length)
                    continue;

                var pad = VirtualPads[act.player_index];
                bool hasDir = Mathf.Abs(act.move_x) > 0.01f || Mathf.Abs(act.move_y) > 0.01f;
                float rawMoveSec = act.move_ms >= 0
                    ? Mathf.Clamp(act.move_ms / 1000f, 0f, targetSec)
                    : targetSec;

                float moveSec = hasDir ? rawMoveSec : 0f;
                if (hasDir && moveSec > 0f)
                {
                    if (act.pickup_drop)
                        moveSec = Mathf.Min(moveSec, Mathf.Max(0.06f, targetSec - 0.08f));
                    else if (act.chop_throw)
                        moveSec = Mathf.Min(moveSec, Mathf.Max(0.06f, targetSec - 0.10f));
                }

                if (hasDir && elapsed < moveSec)
                {
                    pad.MoveX = Mathf.Clamp(act.move_x, -1f, 1f);
                    pad.MoveY = Mathf.Clamp(act.move_y, -1f, 1f);
                }

                if (act.pickup_drop)
                {
                    if (moveSec > 0f)
                        pad.PickupDrop = elapsed >= moveSec && elapsed < (moveSec + 0.10f);
                    else
                        pad.PickupDrop = elapsed < Mathf.Min(0.11f, targetSec * 0.65f);
                }

                if (act.chop_throw)
                {
                    pad.ChopThrow = moveSec > 0f ? (elapsed >= moveSec) : true;
                }

                if (act.dash)
                {
                    pad.Dash = elapsed < 0.09f;
                }
            }
        }

        private IEnumerator StepAndCaptureCoroutine(string body)
        {
            LastStepBody = body ?? "";
            var req = MiniJson.ParseStepRequest(body);
            BindAllChefsInScene();
            ClearVirtualPads();

            float targetSec = Mathf.Max(0.05f, (req.tick_ms > 0 ? req.tick_ms : 500) / 1000f);
            const int stepFps = 20; // Deterministic 50 ms per frame — immune to lag, sleep, or software rendering FPS
            float dt = 1f / stepFps;
            int framesToRun = Mathf.Max(1, Mathf.RoundToInt(targetSec * stepFps));

            ApplyActionTimeline(req.actions, 0f, targetSec);
            LastAppliedPad0 = $"x={F(VirtualPads[0].MoveX)},y={F(VirtualPads[0].MoveY)},p={VirtualPads[0].PickupDrop},n={(req.actions != null ? req.actions.Length : -1)}";

            int prevCaptureRate = Time.captureFramerate;
            OverrideInputs = true;
            try
            {
                Time.captureFramerate = stepFps;
                SetGameplayPaused(false);

                for (int frame = 0; frame < framesToRun; frame++)
                {
                    ApplyActionTimeline(req.actions, frame * dt, targetSec);
                    yield return null;
                }
            }
            finally
            {
                Time.captureFramerate = prevCaptureRate;
                SetGameplayPaused(true);
                ClearVirtualPads();
            }

            yield return new WaitForEndOfFrame();
            _lastCoroutineResult = BuildObservationJson();
        }

        private string ListUiButtonsJson()
        {
            var sb = new StringBuilder("{\"buttons\":[");
            var buttons = UnityEngine.Object.FindObjectsOfType<Button>();
            bool first = true;
            foreach (var b in buttons)
            {
                if (b == null || !b.gameObject.activeInHierarchy || !b.interactable) continue;
                string label = GetButtonLabel(b);
                if (!first) sb.Append(",");
                first = false;
                sb.Append($"{{\"name\":\"{Escape(b.gameObject.name)}\",\"label\":\"{Escape(label)}\"}}");
            }
            sb.Append("]}");
            return sb.ToString();
        }

        private string ClickUiButtonJson(string body)
        {
            string target = MiniJson.ReadString(body, "text", "");
            var buttons = UnityEngine.Object.FindObjectsOfType<Button>();
            foreach (var b in buttons)
            {
                if (b == null || !b.gameObject.activeInHierarchy || !b.interactable) continue;
                string label = GetButtonLabel(b);
                if (!string.IsNullOrEmpty(target) &&
                    (label.IndexOf(target, StringComparison.OrdinalIgnoreCase) >= 0 ||
                     b.gameObject.name.IndexOf(target, StringComparison.OrdinalIgnoreCase) >= 0))
                {
                    b.onClick.Invoke();
                    return $"{{\"clicked\":true,\"name\":\"{Escape(b.gameObject.name)}\",\"label\":\"{Escape(label)}\"}}";
                }
            }
            return $"{{\"clicked\":false,\"target\":\"{Escape(target)}\"}}";
        }

        private static string GetButtonLabel(Button b)
        {
            var txt = b.GetComponentInChildren<Text>();
            if (txt != null && !string.IsNullOrEmpty(txt.text)) return txt.text.Trim();
            return b.gameObject.name;
        }

        public static void BindAllChefsInScene()
        {
            try
            {
                var controls = UnityEngine.Object.FindObjectsOfType<PlayerControls>();
                if (controls == null || controls.Length == 0)
                {
                    BoundChefCount = 0;
                    return;
                }

                var active = new List<PlayerControls>();
                foreach (var pc in controls)
                {
                    if (pc != null && pc.ControlScheme != null)
                        active.Add(pc);
                }

                active.Sort((a, b) =>
                {
                    int pCmp = ((int)a.ControlScheme.Player).CompareTo((int)b.ControlScheme.Player);
                    if (pCmp != 0) return pCmp;
                    int cmp = string.Compare(a.name, b.name, StringComparison.Ordinal);
                    if (cmp != 0) return cmp;
                    return a.GetInstanceID().CompareTo(b.GetInstanceID());
                });

                var seenPlayers = new HashSet<int>();
                bool distinctPlayers = active.Count > 0;
                foreach (var pc in active)
                {
                    int pIdx = (int)pc.ControlScheme.Player;
                    if (pIdx < 0 || pIdx >= 4 || !seenPlayers.Add(pIdx))
                    {
                        distinctPlayers = false;
                        break;
                    }
                }

                int bound = 0;
                for (int i = 0; i < active.Count && i < 4; i++)
                {
                    var scheme = active[i].ControlScheme;
                    if (scheme == null) continue;

                    int slot = distinctPlayers ? (int)scheme.Player : i;

                    if (!(scheme.m_moveX is VirtualLogicalValue))
                        scheme.m_moveX = new VirtualLogicalValue(scheme.m_moveX, slot, isYAxis: false);
                    if (!(scheme.m_moveY is VirtualLogicalValue))
                        scheme.m_moveY = new VirtualLogicalValue(scheme.m_moveY, slot, isYAxis: true);
                    if (!(scheme.m_pickupButton is VirtualLogicalButton))
                    {
                        var btn = new VirtualLogicalButton(scheme.m_pickupButton, slot, VirtualButtonKind.PickupDrop);
                        scheme.m_pickupButton = btn;
                        _boundButtons.Add(btn);
                    }
                    if (!(scheme.m_worksurfaceUseButton is VirtualLogicalButton))
                    {
                        var btn = new VirtualLogicalButton(scheme.m_worksurfaceUseButton, slot, VirtualButtonKind.ChopThrow);
                        scheme.m_worksurfaceUseButton = btn;
                        _boundButtons.Add(btn);
                    }
                    if (!(scheme.m_dashButton is VirtualLogicalButton))
                    {
                        var btn = new VirtualLogicalButton(scheme.m_dashButton, slot, VirtualButtonKind.Dash);
                        scheme.m_dashButton = btn;
                        _boundButtons.Add(btn);
                    }
                    bound++;
                }

                BoundChefCount = bound;
            }
            catch (Exception ex)
            {
                Instance?.Logger.LogWarning($"BindAllChefsInScene error: {ex.Message}");
            }
        }

        private string RunOnMainThreadSync(Func<string> fn)
        {
            string result = null;
            Exception caught = null;
            var done = new ManualResetEvent(false);

            lock (_queueLock)
            {
                _mainThreadQueue.Enqueue(() =>
                {
                    try { result = fn(); }
                    catch (Exception ex) { caught = ex; }
                    finally { done.Set(); }
                });
            }

            if (!done.WaitOne(15000))
                throw new TimeoutException("Main-thread bridge action timed out");
            if (caught != null)
                throw caught;
            return result;
        }

        private string RunCoroutineSync(IEnumerator routine, int timeoutMs = 60000)
        {
            string result = null;
            Exception caught = null;
            var done = new ManualResetEvent(false);

            lock (_queueLock)
            {
                _mainThreadQueue.Enqueue(() =>
                {
                    StartCoroutine(WrapCoroutine(routine, r => { result = r; done.Set(); }, ex => { caught = ex; done.Set(); }));
                });
            }

            if (!done.WaitOne(timeoutMs))
                throw new TimeoutException("Coroutine bridge action timed out");
            if (caught != null)
                throw caught;
            return result;
        }

        private IEnumerator WrapCoroutine(IEnumerator inner, Action<string> onSuccess, Action<Exception> onError)
        {
            Exception caught = null;
            while (true)
            {
                object current = null;
                try
                {
                    if (!inner.MoveNext()) break;
                    current = inner.Current;
                }
                catch (Exception ex)
                {
                    caught = ex;
                    break;
                }
                yield return current;
            }
            if (caught != null) onError(caught);
            else onSuccess(_lastCoroutineResult ?? "{}");
        }

        private string BuildHealthJson()
        {
            BindAllChefsInScene();
            var scene = SceneManager.GetActiveScene().name;
            var pads = new StringBuilder("[");
            for (int i = 0; i < 4; i++)
            {
                if (i > 0) pads.Append(",");
                string padName = "Unassigned";
                try
                {
                    if (PlayerInputLookup.IsAwake())
                        padName = PlayerInputLookup.GetPadForPlayer((PlayerInputLookup.Player)i).ToString();
                }
                catch { }
                pads.Append($"\"{Escape(padName)}\"");
            }
            pads.Append("]");

            var chefsJson = new StringBuilder("[");
            try
            {
                var pcs = UnityEngine.Object.FindObjectsOfType<PlayerControls>();
                for (int i = 0; i < pcs.Length; i++)
                {
                    if (i > 0) chefsJson.Append(",");
                    var pc = pcs[i];
                    var pos = pc.transform.position;
                    string pl = pc.ControlScheme != null ? pc.ControlScheme.Player.ToString() : "null";
                    bool paused = TimeManager.IsPaused(pc.gameObject);
                    bool direct = pc.GetDirectlyUnderPlayerControl();
                    chefsJson.Append($"{{\"name\":\"{Escape(pc.name)}\",\"player\":\"{pl}\",\"paused\":{(paused ? "true" : "false")},\"direct\":{(direct ? "true" : "false")},\"x\":{F(pos.x)},\"z\":{F(pos.z)}}}");
                }
            }
            catch { }
            chefsJson.Append("]");

            var engagedJson = new StringBuilder("[");
            try
            {
                var pm = UnityEngine.Object.FindObjectOfType<PCPlayerManager>();
                for (int i = 0; i < 4; i++)
                {
                    if (i > 0) engagedJson.Append(",");
                    bool eng = IsSlotEngaged(pm, (EngagementSlot)i);
                    engagedJson.Append(eng ? "true" : "false");
                }
            }
            catch
            {
                engagedJson = new StringBuilder("[false,false,false,false");
            }
            engagedJson.Append("]");

            int serverUsers = 0;
            try
            {
                if (ServerUserSystem.m_Users != null)
                    serverUsers = ServerUserSystem.m_Users.Count;
            }
            catch { }

            var tel = ReadEvalTelemetry();
            bool mainPaused = TimeManager.IsPaused(TimeManager.PauseLayer.Main);
            return "{"
                + "\"status\":\"ok\","
                + "\"version\":\"0.9.5\","
                + $"\"port\":{_listenPort},"
                + $"\"scene\":\"{Escape(scene)}\","
                + $"\"fullscreen\":{(Screen.fullScreen ? "true" : "false")},"
                + $"\"screen_width\":{Screen.width},"
                + $"\"screen_height\":{Screen.height},"
                + $"\"main_paused\":{(mainPaused ? "true" : "false")},"
                + $"\"harmony_patched\":{(_harmonyPatched ? "true" : "false")},"
                + $"\"engaged_slots\":{engagedJson},"
                + $"\"server_users\":{serverUsers},"
                + $"\"bound_chefs\":{BoundChefCount},"
                + $"\"input_hook_hits\":{InputHookHits},"
                + $"\"virtual_value_hits\":{VirtualValueHits},"
                + $"\"last_applied_pad0\":\"{Escape(LastAppliedPad0)}\","
                + $"\"chefs\":{chefsJson},"
                + $"\"override_inputs\":{(OverrideInputs ? "true" : "false")},"
                + $"\"player_pads\":{pads},"
                + $"\"telemetry\":{tel.ToJson()}"
                + "}";
        }

        private string BuildObservationJson()
        {
            Texture2D rawTex = ScreenCapture.CaptureScreenshotAsTexture();
            Texture2D outTex = DownscaleTexture(rawTex, 896);
            if (outTex != rawTex)
                Destroy(rawTex);

            int w = outTex.width;
            int h = outTex.height;
            // JPEG @ quality 78 keeps ingredient icons crisp at ~50 KB/frame for faster VLM upload
            byte[] jpg = outTex.EncodeToJPG(78);
            Destroy(outTex);

            string b64 = Convert.ToBase64String(jpg);
            var tel = ReadEvalTelemetry();

            return "{"
                + $"\"frame_png_b64\":\"{b64}\","
                + "\"frame_mime\":\"image/jpeg\","
                + $"\"frame_width\":{w},"
                + $"\"frame_height\":{h},"
                + $"\"telemetry\":{tel.ToJson()}"
                + "}";
        }

        private static Texture2D DownscaleTexture(Texture2D src, int maxWidth)
        {
            if (src.width <= maxWidth)
                return src;

            int newW = maxWidth;
            int newH = Mathf.Max(1, Mathf.RoundToInt(src.height * ((float)maxWidth / src.width)));
            RenderTexture rt = RenderTexture.GetTemporary(newW, newH, 0, RenderTextureFormat.ARGB32);
            rt.filterMode = FilterMode.Bilinear;
            RenderTexture prev = RenderTexture.active;
            Graphics.Blit(src, rt);
            RenderTexture.active = rt;
            Texture2D dst = new Texture2D(newW, newH, TextureFormat.RGB24, false);
            dst.ReadPixels(new Rect(0, 0, newW, newH), 0, 0);
            dst.Apply();
            RenderTexture.active = prev;
            RenderTexture.ReleaseTemporary(rt);
            return dst;
        }

        private EvalTelemetry ReadEvalTelemetry()
        {
            var tel = new EvalTelemetry
            {
                GameTimeSec = Time.time,
                TimeRemainingSec = 0f,
                Scene = SceneManager.GetActiveScene().name,
            };

            try
            {
                var flow = UnityEngine.Object.FindObjectOfType<ClientKitchenFlowControllerBase>();
                if (flow != null)
                {
                    tel.InKitchen = true;
                    var monitor = flow.GetMonitorForTeam(TeamID.One);
                    if (monitor != null && monitor.Score != null)
                    {
                        tel.Score = monitor.Score.GetTotalScore();
                        tel.DishesDelivered = monitor.Score.TotalSuccessfulDeliveries;
                        tel.OrdersFailed = monitor.Score.TotalTimeExpireDeductions;
                    }

                    var timer = flow.RoundTimer;
                    if (timer != null)
                    {
                        tel.GameTimeSec = timer.TimeElapsed;
                        var crt = timer as ClientRoundTimer;
                        if (crt != null)
                        {
                            var timeLeftField = AccessTools.Field(typeof(ClientRoundTimer), "m_timeLeft");
                            var timeLimitField = AccessTools.Field(typeof(ClientRoundTimer), "m_timeLimit");
                            int timeLeft = timeLeftField != null ? (int)timeLeftField.GetValue(crt) : 0;
                            float timeLimit = timeLimitField != null ? (float)timeLimitField.GetValue(crt) : 180f;
                            tel.TimeRemainingSec = Mathf.Max(0f, timeLimit - crt.TimeElapsed);
                            tel.Done = timeLeft <= 0 && crt.TimeElapsed > 1f;
                        }
                    }

                    // Hidden evaluation telemetry (never shown to agents): fires, burning pots, chef positions & held items
                    try
                    {
                        int fires = 0;
                        foreach (var fl in ClientFlammable.GetAllOnFire())
                        {
                            if (fl != null) fires++;
                        }
                        tel.FiresActive = fires;
                    }
                    catch { }

                    try
                    {
                        int burning = 0;
                        var cookers = UnityEngine.Object.FindObjectsOfType<ClientCookingHandler>();
                        foreach (var ck in cookers)
                        {
                            if (ck != null && ck.IsBurning()) burning++;
                        }
                        tel.BurningPots = burning;
                    }
                    catch { }

                    try
                    {
                        var pcs = UnityEngine.Object.FindObjectsOfType<PlayerControls>();
                        var active = new List<PlayerControls>();
                        foreach (var pc in pcs)
                        {
                            if (pc != null && pc.ControlScheme != null)
                                active.Add(pc);
                        }
                        active.Sort((a, b) =>
                        {
                            int pCmp = ((int)a.ControlScheme.Player).CompareTo((int)b.ControlScheme.Player);
                            if (pCmp != 0) return pCmp;
                            return string.Compare(a.name, b.name, StringComparison.Ordinal);
                        });

                        var sb = new StringBuilder("[");
                        for (int i = 0; i < active.Count && i < 4; i++)
                        {
                            if (i > 0) sb.Append(",");
                            var pc = active[i];
                            var pos = pc.transform.position;
                            string held = "";
                            bool controllable = true;
                            try
                            {
                                var carrier = pc.GetComponent<ClientPlayerAttachmentCarrier>();
                                var item = carrier != null ? carrier.InspectCarriedItem() : null;
                                if (item != null)
                                    held = item.name.Replace("(Clone)", "").Trim();
                            }
                            catch { }
                            try
                            {
                                var respawn = pc.GetComponent<ClientPlayerRespawnBehaviour>();
                                bool respawning = respawn != null && respawn.IsRespawning;
                                controllable = pc.GetDirectlyUnderPlayerControl() && !respawning;
                            }
                            catch { }
                            sb.Append(
                                $"{{\"slot\":{i},\"player\":\"{pc.ControlScheme.Player}\","
                                + $"\"x\":{F(pos.x)},\"z\":{F(pos.z)},\"held\":\"{Escape(held)}\","
                                + $"\"controllable\":{(controllable ? "true" : "false")}}}"
                            );
                        }
                        sb.Append("]");
                        tel.ChefsJson = sb.ToString();
                    }
                    catch { }

                    // Read exact 1/2/3/4-star score thresholds for this scene & player count (cached per scene)
                    try
                    {
                        int pCount = BoundChefCount > 0 ? BoundChefCount : (ServerUserSystem.m_Users != null ? ServerUserSystem.m_Users.Count : 4);
                        string starKey = $"{tel.Scene}:{pCount}";
                        if (_cachedStarKey != starKey)
                        {
                            _cachedStarKey = starKey;
                            _cachedStar1 = _cachedStar2 = _cachedStar3 = _cachedStar4 = 0;
                            var pcBoundsField = AccessTools.Field(typeof(SceneDirectoryData.PerPlayerCountDirectoryEntry), "m_PCStarBoundaries");
                            SceneDirectoryData.StarBoundaries bounds = default(SceneDirectoryData.StarBoundaries);
                            bool foundBounds = false;

                            if (pcBoundsField != null)
                            {
                                var gs = GameUtils.GetGameSession();
                                var entry = gs != null && gs.LevelSettings != null ? gs.LevelSettings.SceneDirectoryVarientEntry : null;
                                if (entry != null && string.Equals(entry.SceneName, tel.Scene, StringComparison.OrdinalIgnoreCase))
                                {
                                    bounds = (SceneDirectoryData.StarBoundaries)pcBoundsField.GetValue(entry);
                                    foundBounds = bounds.m_ThreeStarScore > 0;
                                }

                                if (!foundBounds)
                                {
                                    var dirs = Resources.FindObjectsOfTypeAll<SceneDirectoryData>();
                                    SceneDirectoryData.StarBoundaries fallbackBounds = default(SceneDirectoryData.StarBoundaries);
                                    bool hasFallback = false;
                                    if (dirs != null)
                                    {
                                        foreach (var dir in dirs)
                                        {
                                            if (dir == null || dir.Scenes == null) continue;
                                            foreach (var sc in dir.Scenes)
                                            {
                                                if (sc == null || sc.SceneVarients == null) continue;
                                                foreach (var v in sc.SceneVarients)
                                                {
                                                    if (v == null || !string.Equals(v.SceneName, tel.Scene, StringComparison.OrdinalIgnoreCase))
                                                        continue;
                                                    var vb = (SceneDirectoryData.StarBoundaries)pcBoundsField.GetValue(v);
                                                    if (vb.m_ThreeStarScore <= 0)
                                                        continue;
                                                    if (v.PlayerCount == pCount)
                                                    {
                                                        bounds = vb;
                                                        foundBounds = true;
                                                        break;
                                                    }
                                                    if (!hasFallback)
                                                    {
                                                        fallbackBounds = vb;
                                                        hasFallback = true;
                                                    }
                                                }
                                                if (foundBounds) break;
                                            }
                                            if (foundBounds) break;
                                        }
                                    }
                                    if (!foundBounds && hasFallback)
                                    {
                                        bounds = fallbackBounds;
                                        foundBounds = true;
                                    }
                                }
                            }

                            if (foundBounds)
                            {
                                _cachedStar1 = bounds.m_OneStarScore;
                                _cachedStar2 = bounds.m_TwoStarScore;
                                _cachedStar3 = bounds.m_ThreeStarScore;
                                _cachedStar4 = bounds.m_FourStarScore;
                            }
                        }

                        if (_cachedStar3 > 0)
                        {
                            tel.Star1 = _cachedStar1;
                            tel.Star2 = _cachedStar2;
                            tel.Star3 = _cachedStar3;
                            tel.Star4 = _cachedStar4;
                            int stars = 0;
                            if (tel.Star1 > 0 && tel.Score >= tel.Star1) stars = 1;
                            if (tel.Star2 > 0 && tel.Score >= tel.Star2) stars = 2;
                            if (tel.Star3 > 0 && tel.Score >= tel.Star3) stars = 3;
                            if (tel.Star4 > 0 && tel.Score >= tel.Star4) stars = 4;
                            tel.StarsEarned = stars;
                        }
                    }
                    catch { }
                }
            }
            catch (Exception ex)
            {
                Logger.LogWarning($"Telemetry read error: {ex.Message}");
            }

            return tel;
        }

        private static void ClearVirtualPads()
        {
            for (int i = 0; i < VirtualPads.Length; i++)
                VirtualPads[i].Reset();
            for (int i = 0; i < _boundButtons.Count; i++)
                _boundButtons[i]?.ForceRelease();
        }

        private static void WriteJson(HttpListenerResponse resp, string json)
        {
            byte[] bytes = Encoding.UTF8.GetBytes(json);
            resp.KeepAlive = false;
            resp.ContentType = "application/json";
            resp.ContentLength64 = bytes.Length;
            resp.OutputStream.Write(bytes, 0, bytes.Length);
            resp.OutputStream.Close();
        }

        public static string Escape(string s)
        {
            return (s ?? "").Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\n", "\\n").Replace("\r", "");
        }

        public static string F(float value)
        {
            return value.ToString("0.###", CultureInfo.InvariantCulture);
        }
    }

    internal struct EvalTelemetry
    {
        public int Score;
        public int DishesDelivered;
        public int OrdersFailed;
        public float GameTimeSec;
        public float TimeRemainingSec;
        public bool Done;
        public bool InKitchen;
        public string Scene;
        public int FiresActive;
        public int BurningPots;
        public int Star1;
        public int Star2;
        public int Star3;
        public int Star4;
        public int StarsEarned;
        public string ChefsJson;

        public string ToJson()
        {
            string chefsArr = string.IsNullOrEmpty(ChefsJson) ? "[]" : ChefsJson;
            string starArr = Star3 > 0 ? $"[{Star1},{Star2},{Star3},{Star4}]" : "[]";
            return "{"
                + $"\"score\":{Score},"
                + $"\"dishes_delivered\":{DishesDelivered},"
                + $"\"orders_failed\":{OrdersFailed},"
                + $"\"game_time_sec\":{Plugin.F(GameTimeSec)},"
                + $"\"time_remaining_sec\":{Plugin.F(TimeRemainingSec)},"
                + $"\"done\":{(Done ? "true" : "false")},"
                + "\"extra\":{"
                + $"\"in_kitchen\":{(InKitchen ? "true" : "false")},"
                + $"\"scene\":\"{Plugin.Escape(Scene)}\","
                + $"\"fires_active\":{FiresActive},"
                + $"\"burning_pots\":{BurningPots},"
                + $"\"star_thresholds\":{starArr},"
                + $"\"stars_earned\":{StarsEarned},"
                + $"\"chefs\":{chefsArr}"
                + "}}";
        }
    }

    internal static class MiniJson
    {
        public static int ReadInt(string json, string key, int fallback)
        {
            if (string.IsNullOrEmpty(json)) return fallback;
            var m = Regex.Match(json, $"\"{Regex.Escape(key)}\"\\s*:\\s*(-?\\d+)");
            if (m.Success && int.TryParse(m.Groups[1].Value, NumberStyles.Integer, CultureInfo.InvariantCulture, out int v))
                return v;
            return fallback;
        }

        public static float ReadFloat(string json, string key, float fallback)
        {
            if (string.IsNullOrEmpty(json)) return fallback;
            var m = Regex.Match(json, $"\"{Regex.Escape(key)}\"\\s*:\\s*(-?\\d+(?:\\.\\d+)?)");
            if (m.Success && float.TryParse(m.Groups[1].Value, NumberStyles.Float, CultureInfo.InvariantCulture, out float v))
                return v;
            return fallback;
        }

        public static bool ReadBool(string json, string key, bool fallback)
        {
            if (string.IsNullOrEmpty(json)) return fallback;
            var m = Regex.Match(json, $"\"{Regex.Escape(key)}\"\\s*:\\s*(true|false)", RegexOptions.IgnoreCase);
            if (m.Success)
                return string.Equals(m.Groups[1].Value, "true", StringComparison.OrdinalIgnoreCase);
            return fallback;
        }

        public static string ReadString(string json, string key, string fallback)
        {
            if (string.IsNullOrEmpty(json)) return fallback;
            var m = Regex.Match(json, $"\"{Regex.Escape(key)}\"\\s*:\\s*\"([^\"]*)\"");
            return m.Success ? m.Groups[1].Value : fallback;
        }

        public static StepRequest ParseStepRequest(string json)
        {
            var req = new StepRequest
            {
                tick_ms = ReadInt(json, "tick_ms", 500),
                actions = new ActionPayload[0],
            };
            if (string.IsNullOrEmpty(json)) return req;

            var arrMatch = Regex.Match(json, "\"actions\"\\s*:\\s*\\[(.*)\\]", RegexOptions.Singleline);
            if (!arrMatch.Success) return req;

            var list = new List<ActionPayload>();
            var objMatches = Regex.Matches(arrMatch.Groups[1].Value, "\\{[^{}]*\\}");
            foreach (Match om in objMatches)
            {
                string obj = om.Value;
                list.Add(new ActionPayload
                {
                    player_index = ReadInt(obj, "player_index", 0),
                    move_x = ReadFloat(obj, "move_x", 0f),
                    move_y = ReadFloat(obj, "move_y", 0f),
                    move_ms = ReadInt(obj, "move_ms", -1),
                    pickup_drop = ReadBool(obj, "pickup_drop", false),
                    chop_throw = ReadBool(obj, "chop_throw", false),
                    dash = ReadBool(obj, "dash", false),
                });
            }
            req.actions = list.ToArray();
            return req;
        }
    }

    public class StepRequest
    {
        public int tick_ms = 500;
        public ActionPayload[] actions;
    }

    public class ActionPayload
    {
        public int player_index;
        public float move_x;
        public float move_y;
        public int move_ms = -1;
        public bool pickup_drop;
        public bool chop_throw;
        public bool dash;
    }

    public class VirtualPadState
    {
        public float MoveX;
        public float MoveY;
        public bool PickupDrop;
        public bool ChopThrow;
        public bool Dash;

        public void Apply(ActionPayload p)
        {
            MoveX = Mathf.Clamp(p.move_x, -1f, 1f);
            MoveY = Mathf.Clamp(p.move_y, -1f, 1f);
            PickupDrop = p.pickup_drop;
            ChopThrow = p.chop_throw;
            Dash = p.dash;
        }

        public void Reset()
        {
            MoveX = 0f;
            MoveY = 0f;
            PickupDrop = false;
            ChopThrow = false;
            Dash = false;
        }
    }

    internal enum VirtualButtonKind
    {
        PickupDrop,
        ChopThrow,
        Dash,
    }

    internal sealed class VirtualLogicalValue : ILogicalValue
    {
        private readonly ILogicalValue _inner;
        private readonly int _playerIndex;
        private readonly bool _isYAxis;

        public VirtualLogicalValue(ILogicalValue inner, int playerIndex, bool isYAxis)
        {
            _inner = inner;
            _playerIndex = playerIndex;
            _isYAxis = isYAxis;
        }

        public float GetValue()
        {
            if (Plugin.OverrideInputs && _playerIndex >= 0 && _playerIndex < Plugin.VirtualPads.Length)
            {
                Plugin.InputHookHits++;
                Plugin.VirtualValueHits++;
                var pad = Plugin.VirtualPads[_playerIndex];
                // PlayerControlsHelper.GetControlAxis negates MoveY, so negate here so +1 = UP on screen
                return _isYAxis ? -pad.MoveY : pad.MoveX;
            }
            return _inner != null ? _inner.GetValue() : 0f;
        }

        public void GetLogicTreeData(
            out AcyclicGraph<ILogicalElement, LogicalLinkInfo> _graph,
            out AcyclicGraph<ILogicalElement, LogicalLinkInfo>.Node _head)
        {
            if (_inner != null)
            {
                _inner.GetLogicTreeData(out _graph, out _head);
                return;
            }
            _graph = null;
            _head = null;
        }
    }

    internal sealed class VirtualLogicalButton : LogicalButtonBase
    {
        private readonly ILogicalButton _inner;
        private readonly int _playerIndex;
        private readonly VirtualButtonKind _kind;

        public VirtualLogicalButton(ILogicalButton inner, int playerIndex, VirtualButtonKind kind)
        {
            _inner = inner;
            _playerIndex = playerIndex;
            _kind = kind;
        }

        public void ForceRelease()
        {
            Update(false);
        }

        protected override bool CanProcessInput()
        {
            if (Plugin.OverrideInputs) return true;
            return base.CanProcessInput();
        }

        public override void GetLogicTreeData(
            out AcyclicGraph<ILogicalElement, LogicalLinkInfo> _graph,
            out AcyclicGraph<ILogicalElement, LogicalLinkInfo>.Node _head)
        {
            if (_inner != null)
            {
                _inner.GetLogicTreeData(out _graph, out _head);
                return;
            }
            _graph = null;
            _head = null;
        }

        public override bool IsDown()
        {
            bool down;
            if (Plugin.OverrideInputs && _playerIndex >= 0 && _playerIndex < Plugin.VirtualPads.Length)
            {
                Plugin.InputHookHits++;
                var pad = Plugin.VirtualPads[_playerIndex];
                switch (_kind)
                {
                    case VirtualButtonKind.PickupDrop:
                        down = pad.PickupDrop;
                        break;
                    case VirtualButtonKind.ChopThrow:
                        down = pad.ChopThrow;
                        break;
                    case VirtualButtonKind.Dash:
                        down = pad.Dash;
                        break;
                    default:
                        down = false;
                        break;
                }
            }
            else
            {
                down = _inner != null && _inner.IsDown();
            }

            Update(down);
            return down;
        }
    }

    // -------------------------------------------------------------------------
    // Harmony Patches on focus checks, background UI, & PCPadInputProvider
    // -------------------------------------------------------------------------

    [HarmonyPatch(typeof(LogicalButtonBase), "CanProcessInput")]
    internal static class Patch_CanProcessInput
    {
        public static bool Prefix(ref bool __result)
        {
            if (Plugin.OverrideInputs || Plugin.ExposeVirtualPads)
            {
                __result = true;
                return false;
            }
            return true;
        }
    }

    [HarmonyPatch(typeof(T17StandaloneInputModule), "OnApplicationFocus")]
    internal static class Patch_BackgroundMenuFocus
    {
        private static void Prefix(ref bool focus)
        {
            // Keep UI menu navigation active even while Overcooked! 2 runs in the background
            focus = true;
        }
    }

    [HarmonyPatch(typeof(PCPadInputProvider), nameof(PCPadInputProvider.IsKeyboard))]
    internal static class Patch_IsKeyboard
    {
        private static bool Prefix(ControlPadInput.PadNum _padNum, ref bool __result)
        {
            if (Plugin.ExposeVirtualPads && (int)_padNum >= 1 && (int)_padNum < 4)
            {
                __result = false;
                return false;
            }
            return true;
        }
    }

    [HarmonyPatch(typeof(PCPadInputProvider), nameof(PCPadInputProvider.IsPadAttached))]
    internal static class Patch_IsPadAttached
    {
        private static bool Prefix(ControlPadInput.PadNum _pad, ref bool __result)
        {
            if (Plugin.ExposeVirtualPads && (int)_pad >= 1 && (int)_pad < 4)
            {
                Plugin.EnsureVirtualActionSets();
                __result = true;
                return false;
            }
            return true;
        }
    }

    [HarmonyPatch(typeof(PCPadInputProvider), nameof(PCPadInputProvider.IsEngagementDown))]
    internal static class Patch_IsEngagementDown
    {
        private static bool Prefix(ControlPadInput.PadNum _pad, ref bool __result)
        {
            int idx = (int)_pad;
            if (Plugin.ExposeVirtualPads && idx >= 0 && idx < 4 && Plugin.EngagePulse[idx])
            {
                __result = true;
                return false;
            }
            return true;
        }
    }

    [HarmonyPatch(typeof(PCPadInputProvider), nameof(PCPadInputProvider.IsDown))]
    internal static class Patch_IsDown
    {
        private static bool Prefix(ControlPadInput.PadNum _pad, ControlPadInput.Button _button, ref bool __result)
        {
            if (!Plugin.OverrideInputs) return true;
            Plugin.InputHookHits++;

            int idx = Plugin.ResolvePlayerIndexForPad(_pad);
            if (idx < 0 || idx >= Plugin.VirtualPads.Length)
            {
                __result = false;
                return false;
            }

            var pad = Plugin.VirtualPads[idx];
            switch (_button)
            {
                case ControlPadInput.Button.A:
                    __result = pad.PickupDrop;
                    return false;
                case ControlPadInput.Button.X:
                    __result = pad.ChopThrow;
                    return false;
                case ControlPadInput.Button.B:
                    __result = pad.Dash;
                    return false;
                default:
                    __result = false;
                    return false;
            }
        }
    }

    [HarmonyPatch(typeof(PCPadInputProvider), nameof(PCPadInputProvider.GetValue))]
    internal static class Patch_GetValue
    {
        private static bool Prefix(ControlPadInput.PadNum _pad, ControlPadInput.Value _value, ref float __result)
        {
            if (!Plugin.OverrideInputs) return true;
            Plugin.InputHookHits++;

            int idx = Plugin.ResolvePlayerIndexForPad(_pad);
            if (idx < 0 || idx >= Plugin.VirtualPads.Length)
            {
                __result = 0f;
                return false;
            }

            var pad = Plugin.VirtualPads[idx];
            switch (_value)
            {
                case ControlPadInput.Value.LStickX:
                case ControlPadInput.Value.DPadX:
                    __result = pad.MoveX;
                    return false;
                case ControlPadInput.Value.LStickY:
                case ControlPadInput.Value.DPadY:
                    __result = pad.MoveY;
                    return false;
                default:
                    __result = 0f;
                    return false;
            }
        }
    }
}
