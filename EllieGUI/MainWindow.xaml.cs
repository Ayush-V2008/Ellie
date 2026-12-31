using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Shapes;
using System.Windows.Threading;
using System.Threading;
using IOPath = System.IO.Path;
using MediaColor = System.Windows.Media.Color;

namespace EllieGUI;

public partial class MainWindow : Window
{
    private static readonly string[] BootSteps =
    [
        "Starting Python runtime", "Loading voice and brain",
        "Starting wake-word listener", "Attaching Ellie popup"
    ];
    private const string BackendMutexName = @"Local\EllieAssistantSingleInstance";
    private const uint WmCommand = 0x0111;
    private const uint WmGuiStatus = 0x8016;
    private const uint WmCopyData = 0x004A;
    private const uint WmChatState = 0x8017;
    private const int ChatCommandDataTag = 0x454C4C49;
    private const int ToggleListeningCommand = 1001;
    private const int QuitBackendCommand = 1003;
    private const int FocusHudCommand = 1004;
    private const int ReloadPopupPositionCommand = 1005;
    private const int ToggleScreenAwarenessCommand = 1006;
    private const int RestartBackendCommand = 1007;
    private const int BackendPausedFlag = 1;
    private const int BackendReadyFlag = 2;
    private const int BackendStartupCompleteFlag = 4;
    private const int BackendStartupFailedFlag = 8;
    private const int BackendScreenAwarenessFlag = 16;
    private const int BackendRestartPendingFlag = 32;
    private const int MaxAutomaticRestarts = 4;
    private const double BackendStartupTimeoutSeconds = 180;
    private const double BackendRestartHandoffTimeoutSeconds = 300;
    private readonly DispatcherTimer _bootTimer;
    private readonly DispatcherTimer _backendTimer;
    private readonly DispatcherTimer _controlStateTimer;
    private readonly DispatcherTimer _chatStateTimer;
    private readonly DispatcherTimer _windowSettingsTimer;
    private readonly Stopwatch _bootClock = new();
    private readonly Stopwatch _restartHandoffClock = new();
    private readonly List<Line> _waveLines = [];
    private readonly string _repositoryRoot;
    private readonly ControlStateStore _controlStateStore;
    private readonly WindowSettingsStore _windowSettingsStore;
    private Process? _backendProcess;
    private ControlState _controlState = ControlStateStore.Disabled;
    private int _backendPid;
    private int _healthFailures;
    private int _restartAttempts;
    private DateTime _nextRestartAt;
    private DateTime _healthySince;
    private string _pendingRestartReason = "";
    private bool _watchdogEnabled;
    private string _visualState = "Offline";
    private bool _ready;
    private bool _paused;
    private bool _stopping;
    private bool _restartHandoffPending;
    private int _restartHandoffSourcePid;

    [StructLayout(LayoutKind.Sequential)]
    private struct CopyDataStruct
    {
        public IntPtr Data;
        public uint ByteCount;
        public IntPtr Buffer;
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindowW(string? className, string? windowName);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr SendMessageTimeoutW(
        IntPtr window, uint message, IntPtr wParam, IntPtr lParam,
        uint flags, uint timeout, out IntPtr result);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out int processId);

    [DllImport("user32.dll")]
    private static extern bool PostMessageW(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    public MainWindow(bool startEllieOnLoad = false)
    {
        InitializeComponent();
        DarkTitleBar.Attach(this);
        Loaded += (_, _) => DarkTitleBar.Apply(this);
        _repositoryRoot = FindRepositoryRoot();
        HistoryView.HistoryFilePath = IOPath.Combine(_repositoryRoot, "data", "chat_history.jsonl");
        ChatView.HistoryFilePath = HistoryView.HistoryFilePath;
        ChatView.LogFilePath = IOPath.Combine(_repositoryRoot, "logs", "ellie.log");
        ChatView.SubmitCommand = SubmitChatCommand;
        _controlStateStore = new ControlStateStore(
            IOPath.Combine(_repositoryRoot, "data", "control_state.json"));
        _windowSettingsStore = new WindowSettingsStore(
            IOPath.Combine(_repositoryRoot, "data", "gui_window_settings.json"));
        RestoreWindowBounds();
        PanelPositionSelector.SelectedItem = PanelPositionSelector.Items
            .Cast<ComboBoxItem>()
            .First(item => string.Equals(
                item.Content?.ToString(),
                PopupPlacementSettings.ReadPanelSide(IOPath.Combine(_repositoryRoot, "config.json")).ToString(),
                StringComparison.OrdinalIgnoreCase));
        PanelPositionSelector.SelectionChanged += PanelPositionSelector_SelectionChanged;
        _bootTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(500) };
        _bootTimer.Tick += BootTimer_Tick;
        _backendTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(2) };
        _backendTimer.Tick += BackendTimer_Tick;
        _controlStateTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        _controlStateTimer.Tick += ControlStateTimer_Tick;
        _chatStateTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(500) };
        _chatStateTimer.Tick += ChatStateTimer_Tick;
        _windowSettingsTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(350) };
        _windowSettingsTimer.Tick += WindowSettingsTimer_Tick;
        LocationChanged += (_, _) => QueueWindowSettingsSave();
        SizeChanged += (_, _) => QueueWindowSettingsSave();
        Loaded += (_, _) =>
        {
            RefreshControlState();
            _controlStateTimer.Start();
            _chatStateTimer.Start();
            _backendTimer.Start();
            StartBoot(startEllieOnLoad);
        };
        Closed += (_, _) =>
        {
            _bootTimer.Stop();
            _backendTimer.Stop();
            _controlStateTimer.Stop();
            _chatStateTimer.Stop();
            _windowSettingsTimer.Stop();
            SaveWindowBounds();
            _backendProcess?.Dispose();
        };
        CreateWaveLines();
        ApplyState("Offline");
        SetStatus("Offline", StateBrushColor("Offline"));
        CenterHeadline.Text = "ELLIE IS OFFLINE";
        CenterDetail.Text = "Start Ellie to enable wake word and F9 push-to-talk.";
    }

    private static string FindRepositoryRoot()
    {
        foreach (var start in new[] { AppContext.BaseDirectory, Directory.GetCurrentDirectory() })
        {
            var directory = new DirectoryInfo(start);
            while (directory is not null)
            {
                if (File.Exists(IOPath.Combine(directory.FullName, "ellie.py")))
                    return directory.FullName;
                directory = directory.Parent;
            }
        }
        throw new DirectoryNotFoundException("Could not locate ellie.py above the GUI executable or from the working directory.");
    }

    private void RestoreWindowBounds()
    {
        var workArea = SystemParameters.WorkArea;
        SavedWindowBounds? saved;
        try
        {
            saved = _windowSettingsStore.Read();
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            Console.Error.WriteLine($"Could not read GUI window settings: {ex.Message}");
            saved = null;
        }

        if (saved is null)
        {
            Left = workArea.Left + (workArea.Width - Width) / 2;
            Top = workArea.Top + (workArea.Height - Height) / 2;
            return;
        }

        Width = Math.Clamp(saved.Width, MinWidth, Math.Max(MinWidth, workArea.Width));
        Height = Math.Clamp(saved.Height, MinHeight, Math.Max(MinHeight, workArea.Height));
        Left = Math.Clamp(saved.Left, workArea.Left - Width + 160, workArea.Right - 160);
        Top = Math.Clamp(saved.Top, workArea.Top, workArea.Bottom - 80);
    }

    private void QueueWindowSettingsSave()
    {
        if (IsLoaded && WindowState == WindowState.Normal)
            _windowSettingsTimer.Start();
    }

    private void WindowSettingsTimer_Tick(object? sender, EventArgs e)
    {
        _windowSettingsTimer.Stop();
        SaveWindowBounds();
    }

    private void SaveWindowBounds()
    {
        if (WindowState != WindowState.Normal
            || !double.IsFinite(Left) || !double.IsFinite(Top)
            || !double.IsFinite(Width) || !double.IsFinite(Height))
            return;

        try
        {
            _windowSettingsStore.Write(new SavedWindowBounds(Left, Top, Width, Height));
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            Console.Error.WriteLine($"Could not save GUI window settings: {ex.Message}");
        }
    }

    private void CreateWaveLines()
    {
        for (var index = 0; index < 9; index++)
        {
            var x = 5 + index * 9;
            var line = new Line
            {
                X1 = x,
                X2 = x,
                Y1 = 18,
                Y2 = 18,
                Stroke = new SolidColorBrush(MediaColor.FromRgb(88, 184, 255)),
                StrokeThickness = 2,
                StrokeStartLineCap = PenLineCap.Round,
                StrokeEndLineCap = PenLineCap.Round
            };
            _waveLines.Add(line);
            SpeakingWave.Children.Add(line);
        }
    }

    private void Boot_Click(object sender, RoutedEventArgs e) => StartBoot();

    private void PcControlToggle_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            ApplyControlState(_controlStateStore.WriteFromUi(PcControlToggle.IsChecked == true));
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            ApplyControlState(_controlState);
            PcControlStatus.Text = $"Could not save PC Control state: {ex.Message}";
        }
    }

    private void ControlStateTimer_Tick(object? sender, EventArgs e) => RefreshControlState();

    private void ChatStateTimer_Tick(object? sender, EventArgs e)
    {
        var trayWindow = FindTrayWindow();
        if (trayWindow == IntPtr.Zero
            || SendMessageTimeoutW(
                trayWindow, WmChatState, IntPtr.Zero, IntPtr.Zero,
                0x0002, 800, out var result) == IntPtr.Zero)
        {
            ChatView.SetStatus("Offline");
            return;
        }

        ChatView.SetStatus(result.ToInt32() switch
        {
            1 => "Listening",
            2 => "Thinking",
            3 => "Speaking",
            4 => "Paused",
            5 => "Error",
            _ => "Offline"
        });
    }

    private bool SubmitChatCommand(string text)
    {
        if (string.IsNullOrWhiteSpace(text))
            return false;
        var trayWindow = FindTrayWindow();
        if (trayWindow == IntPtr.Zero)
            return false;

        var commandBytes = Encoding.Unicode.GetBytes(text + '\0');
        if (commandBytes.Length > 32768)
            return false;

        var buffer = IntPtr.Zero;
        var dataPointer = IntPtr.Zero;
        try
        {
            buffer = Marshal.AllocHGlobal(commandBytes.Length);
            dataPointer = Marshal.AllocHGlobal(Marshal.SizeOf<CopyDataStruct>());
            Marshal.Copy(commandBytes, 0, buffer, commandBytes.Length);
            var payload = new CopyDataStruct
            {
                Data = new IntPtr(ChatCommandDataTag),
                ByteCount = (uint)commandBytes.Length,
                Buffer = buffer
            };
            Marshal.StructureToPtr(payload, dataPointer, false);
            return SendMessageTimeoutW(
                    trayWindow, WmCopyData, IntPtr.Zero, dataPointer,
                    0x0002, 1500, out var result) != IntPtr.Zero
                && result.ToInt64() == 1;
        }
        finally
        {
            if (dataPointer != IntPtr.Zero)
                Marshal.FreeHGlobal(dataPointer);
            if (buffer != IntPtr.Zero)
                Marshal.FreeHGlobal(buffer);
        }
    }

    private void RefreshControlState()
    {
        try
        {
            ApplyControlState(_controlStateStore.Read());
        }
        catch (Exception ex) when (
            ex is IOException or UnauthorizedAccessException or JsonException)
        {
            PcControlStatus.Text = $"Could not read PC Control state: {ex.Message}";
        }
    }

    private void ApplyControlState(ControlState state)
    {
        _controlState = state;
        PcControlToggle.IsChecked = state.Enabled;
        PcControlToggle.Content = state.Enabled ? "PC CONTROL · ON" : "PC CONTROL · OFF";
        PcControlStatus.Text = state.Enabled
            ? state.ChangedBy == "voice" ? "Enabled by voice" : "Enabled"
            : state.ChangedBy == "voice" ? "Disabled by voice" : "Off · UI and voice actions disabled";
    }

    private void StartBoot(bool explicitStartup = false)
    {
        if (_bootTimer.IsEnabled || _stopping)
            return;

        _watchdogEnabled = true;
        _restartAttempts = 0;
        _healthFailures = 0;
        _nextRestartAt = default;
        _pendingRestartReason = "";
        LogBackendHealth(explicitStartup
            ? "Explicit startup health check requested."
            : "Startup health check requested.");
        BeginBackendStartup();
    }

    private void BeginBackendStartup()
    {
        if (_stopping || !_watchdogEnabled)
            return;

        _ready = false;
        _paused = false;
        _healthySince = default;
        _healthFailures = 0;
        BootButton.IsEnabled = false;
        BootButton.Foreground = new SolidColorBrush(MediaColor.FromRgb(156, 170, 163));
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = true;
        BootPanel.Visibility = Visibility.Visible;
        _bootClock.Restart();
        ApplyState("Restarting");
        SetStatus("Backend restarting", StateBrushColor("Restarting"));

        try
        {
            if (!BackendMutexExists())
            {
                StartBackendProcess();
            }
        }
        catch (Exception ex) when (ex is IOException or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            LogBackendHealth($"Backend launch failed: {ex.Message}");
            ScheduleAutomaticRestart($"Backend launch failed: {ex.Message}");
            return;
        }

        UpdateBootProgress();
        _bootTimer.Start();
    }

    private void BootTimer_Tick(object? sender, EventArgs e)
    {
        var responding = TryGetBackendState(
            out var processId, out var paused, out var screenAwarenessEnabled,
            out var ready, out var startupComplete,
            out var startupFailed, out var restartPending,
            out var trayFound, out var failureReason);

        if (_restartHandoffPending)
        {
            if (responding && processId != _restartHandoffSourcePid && ready)
            {
                _restartHandoffPending = false;
                _restartHandoffClock.Reset();
                _backendPid = processId;
                SetReadyState(paused, screenAwarenessEnabled);
                return;
            }
            if (responding && processId == _restartHandoffSourcePid && ready && !restartPending)
            {
                _restartHandoffPending = false;
                _restartHandoffClock.Reset();
                SetReadyState(paused, screenAwarenessEnabled);
                return;
            }
            if (responding && processId != _restartHandoffSourcePid
                && startupComplete && startupFailed)
            {
                _restartHandoffPending = false;
                _restartHandoffClock.Reset();
                SetBackendDownState("Ellie could not finish the restart. Click BOOT ELLIE to try again.");
                return;
            }
            if (!responding && !BackendMutexExists()
                && _restartHandoffClock.Elapsed.TotalSeconds >= 30)
            {
                _restartHandoffPending = false;
                _restartHandoffClock.Reset();
                SetBackendDownState("Replacement Ellie did not acquire the instance lock. Click BOOT ELLIE to try again.");
                return;
            }
            if (_restartHandoffClock.Elapsed.TotalSeconds >= BackendRestartHandoffTimeoutSeconds)
            {
                _restartHandoffPending = false;
                _restartHandoffClock.Reset();
                SetBackendDownState("Restart timed out before Ellie reported ready. Click BOOT ELLIE to try again.");
                return;
            }
            BootPanel.Visibility = Visibility.Visible;
            BootCountdown.Text = "Ellie is restarting · Releasing voice and graphics resources...";
            UpdateBootProgress();
            return;
        }

        if (responding && restartPending)
        {
            BeginRestartHandoff(processId);
            return;
        }

        if (responding)
        {
            _backendPid = processId;
            _healthFailures = 0;
            if (ready)
            {
                SetReadyState(paused, screenAwarenessEnabled);
                return;
            }
            if (startupComplete
                && (startupFailed || _bootClock.Elapsed.TotalSeconds >= 15))
            {
                _bootTimer.Stop();
                ScheduleAutomaticRestart(
                    startupFailed
                        ? "Audio listener reported a startup failure."
                        : "Audio listener did not produce a healthy audio heartbeat after initialization.");
                return;
            }
        }
        else
        {
            _healthFailures++;
            var processExited = TrackedBackendHasExited();
            var mutexMissingAfterLaunch = !BackendMutexExists() && _bootClock.Elapsed.TotalSeconds >= 5;
            if (processExited || mutexMissingAfterLaunch || (trayFound && _healthFailures >= 2))
            {
                _bootTimer.Stop();
                ScheduleAutomaticRestart(
                    processExited ? "Backend process exited during startup." : failureReason);
                return;
            }
        }

        if (_bootClock.Elapsed.TotalSeconds >= BackendStartupTimeoutSeconds)
        {
            _bootTimer.Stop();
            ScheduleAutomaticRestart(
                "Backend did not report a healthy microphone and wake/PTT loop before startup timed out.");
            return;
        }
        UpdateBootProgress();
    }

    private void BeginRestartHandoff(int processId)
    {
        if (_restartHandoffPending)
            return;

        _restartHandoffPending = true;
        _restartHandoffSourcePid = processId;
        _restartHandoffClock.Restart();
        _bootClock.Restart();
        SetRestartingState("Ellie is preparing a clean restart.");
        BootPanel.Visibility = Visibility.Visible;
        BootCountdown.Text = "Ellie is restarting · Waiting for a fresh instance...";
        UpdateBootProgress();
        _bootTimer.Start();
    }

    private void BackendTimer_Tick(object? sender, EventArgs e)
    {
        if (_bootTimer.IsEnabled)
            return;

        if (_stopping)
        {
            if (!BackendMutexExists())
            {
                _stopping = false;
                SetOfflineState();
            }
            return;
        }

        if (!_watchdogEnabled || _bootTimer.IsEnabled)
            return;

        if (_nextRestartAt != default)
        {
            if (DateTime.Now >= _nextRestartAt)
                PerformScheduledRestart();
            else
            {
                var countdown =
                    $"Backend restarting in {Math.Max(1, (int)Math.Ceiling((_nextRestartAt - DateTime.Now).TotalSeconds))} seconds.";
                if (_visualState == "Restarting")
                    CenterDetail.Text = countdown;
                else
                    SetRestartingState(countdown);
            }
            return;
        }

        var responding = TryGetBackendState(
            out var processId, out var paused, out var screenAwarenessEnabled,
            out var ready, out var startupComplete,
            out var startupFailed, out var restartPending,
            out _, out var failureReason);
        if (responding && restartPending)
        {
            BeginRestartHandoff(processId);
            return;
        }
        if (responding && ready)
        {
            _backendPid = processId;
            _healthFailures = 0;
            SetReadyState(paused, screenAwarenessEnabled);
            return;
        }

        _healthFailures++;
        if (_healthFailures == 1)
        {
            SetRestartingState("Backend health check failed. Confirming the voice loop status.");
        }
        if (_healthFailures >= 2)
        {
            var reason = responding
                ? startupComplete
                    ? startupFailed
                        ? "Backend audio listener exited unexpectedly."
                        : "Backend audio listener is no longer healthy."
                    : "Backend stopped reporting startup readiness."
                : failureReason;
            ScheduleAutomaticRestart(reason);
        }
    }

    private void StartBackendProcess()
    {
        var pythonw = IOPath.Combine(_repositoryRoot, ".venv", "Scripts", "pythonw.exe");
        if (!File.Exists(pythonw))
            throw new FileNotFoundException("Ellie's virtual-environment launcher was not found.", pythonw);
        if (_backendProcess is not null)
        {
            if (!_backendProcess.HasExited)
            {
                if (!IsBackendProcess(_backendProcess))
                    throw new InvalidOperationException("Refusing to replace an unverified backend process.");
                _backendProcess.Kill(entireProcessTree: true);
                if (!_backendProcess.WaitForExit(5000))
                    throw new InvalidOperationException("The previous backend process tree did not exit.");
            }
            _backendProcess.Dispose();
            _backendProcess = null;
        }
        var startInfo = new ProcessStartInfo
        {
            FileName = pythonw,
            Arguments = "\"ellie.py\"",
            WorkingDirectory = _repositoryRoot,
            UseShellExecute = false,
            CreateNoWindow = true
        };
        startInfo.Environment["ELLIE_XTTS_ROOT"] = _repositoryRoot;
        _backendProcess = Process.Start(startInfo)
            ?? throw new InvalidOperationException("Windows did not start ellie.py.");
        _backendPid = _backendProcess.Id;
    }

    private void ScheduleAutomaticRestart(string reason)
    {
        if (!_watchdogEnabled || _stopping)
            return;

        LogBackendHealth($"Health failure: {reason}");
        if (_restartAttempts >= MaxAutomaticRestarts)
        {
            if (!TryStopBackendTree(out var limitStopReason))
                LogBackendHealth($"Backend remained running after restart limit: {limitStopReason}");
            SetBackendDownState(
                "Automatic restart limit reached. Click START ELLIE to try again.");
            return;
        }

        _restartAttempts++;
        _pendingRestartReason = reason;
        var delaySeconds = _restartAttempts == 1
            ? 0
            : Math.Min(60, 5 * Math.Pow(2, _restartAttempts - 2));
        LogBackendHealth(
            $"Scheduling automatic restart {_restartAttempts}/{MaxAutomaticRestarts} in {delaySeconds:0} seconds.");

        if (!TryStopBackendTree(out var stopReason))
        {
            LogBackendHealth($"Could not safely stop backend process tree: {stopReason}");
            delaySeconds = Math.Max(delaySeconds, 5);
        }

        if (delaySeconds <= 0)
        {
            PerformScheduledRestart();
            return;
        }

        _nextRestartAt = DateTime.Now.AddSeconds(delaySeconds);
        SetRestartingState($"Backend restarting in {delaySeconds:0} seconds.");
    }

    private void PerformScheduledRestart()
    {
        if (!_watchdogEnabled || _stopping)
            return;

        _nextRestartAt = default;
        if (!TryStopBackendTree(out var stopReason))
        {
            LogBackendHealth($"Restart deferred; backend process tree was not stopped: {stopReason}");
            _nextRestartAt = DateTime.Now.AddSeconds(5);
            SetRestartingState("Backend is unresponsive; retrying safe shutdown before restart.");
            return;
        }

        LogBackendHealth($"Restarting backend: {_pendingRestartReason}");
        _pendingRestartReason = "";
        BeginBackendStartup();
    }

    private bool TryStopBackendTree(out string reason)
    {
        reason = "";
        if (!BackendMutexExists())
        {
            if (_backendProcess is not null)
            {
                try
                {
                    if (!_backendProcess.HasExited)
                    {
                        if (!IsBackendProcess(_backendProcess))
                        {
                            reason = "The tracked process is not the configured Ellie backend.";
                            return false;
                        }
                        _backendProcess.Kill(entireProcessTree: true);
                        if (!_backendProcess.WaitForExit(5000))
                        {
                            reason = "The tracked backend launcher did not exit.";
                            return false;
                        }
                    }
                }
                catch (InvalidOperationException ex)
                {
                    reason = ex.Message;
                    return false;
                }
                catch (System.ComponentModel.Win32Exception ex)
                {
                    reason = ex.Message;
                    return false;
                }
            }
            DisposeExitedBackendProcess();
            return true;
        }

        var processId = ResolveBackendProcessId();
        if (processId <= 0)
        {
            reason = "The backend owner could not be identified from its tray window or PID marker.";
            return false;
        }

        try
        {
            using var process = Process.GetProcessById(processId);
            if (process.HasExited)
            {
                if (!BackendMutexExists())
                    return true;
                reason = "The identified backend PID exited but the single-instance mutex remains held.";
                return false;
            }
            if (!IsBackendProcess(process))
            {
                reason = "The identified process is not the configured Ellie virtual-environment pythonw.exe.";
                return false;
            }

            process.Kill(entireProcessTree: true);
            if (!process.WaitForExit(5000))
            {
                reason = $"Backend process {processId} did not exit after the tree kill.";
                return false;
            }

            var waitClock = Stopwatch.StartNew();
            while (BackendMutexExists() && waitClock.Elapsed < TimeSpan.FromSeconds(5))
                Thread.Sleep(100);
            if (BackendMutexExists())
            {
                reason = "The backend single-instance mutex remained held after stopping its process tree.";
                return false;
            }

            if (_backendProcess?.Id == processId)
            {
                _backendProcess.Dispose();
                _backendProcess = null;
            }
            _backendPid = 0;
            return true;
        }
        catch (ArgumentException)
        {
            if (!BackendMutexExists())
                return true;
            reason = "The identified backend PID exited but the single-instance mutex remains held.";
            return false;
        }
        catch (InvalidOperationException ex)
        {
            reason = ex.Message;
            return false;
        }
        catch (System.ComponentModel.Win32Exception ex)
        {
            reason = ex.Message;
            return false;
        }
    }

    private int ResolveBackendProcessId()
    {
        if (_backendProcess is not null)
        {
            try
            {
                if (!_backendProcess.HasExited && IsBackendProcess(_backendProcess))
                    return _backendProcess.Id;
            }
            catch (InvalidOperationException)
            {
            }
        }

        var trayWindow = FindTrayWindow();
        if (trayWindow != IntPtr.Zero
            && GetWindowThreadProcessId(trayWindow, out var trayProcessId) != 0
            && trayProcessId > 0)
        {
            try
            {
                using var process = Process.GetProcessById(trayProcessId);
                if (!process.HasExited && IsBackendProcess(process))
                    return trayProcessId;
            }
            catch (Exception ex) when (ex is ArgumentException or InvalidOperationException)
            {
            }
        }

        var markerPath = IOPath.Combine(_repositoryRoot, "logs", "ellie.pid");
        try
        {
            var parts = File.ReadAllText(markerPath).Split(' ', StringSplitOptions.RemoveEmptyEntries);
            if (parts.Length != 2
                || !int.TryParse(parts[0], out var markerPid)
                || !double.TryParse(parts[1], System.Globalization.NumberStyles.Float,
                    System.Globalization.CultureInfo.InvariantCulture, out var markerStartTime))
                return 0;

            using var process = Process.GetProcessById(markerPid);
            var actualStartTime = process.StartTime.ToUniversalTime()
                .Subtract(DateTime.UnixEpoch).TotalSeconds;
            return Math.Abs(actualStartTime - markerStartTime) <= 5.0
                && IsBackendProcess(process)
                    ? markerPid
                    : 0;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException
            or ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            return 0;
        }
    }

    private bool IsBackendProcess(Process process)
    {
        try
        {
            var actualPath = process.MainModule?.FileName;
            var expectedPath = IOPath.Combine(_repositoryRoot, ".venv", "Scripts", "pythonw.exe");
            if (!string.IsNullOrEmpty(actualPath)
                && string.Equals(actualPath, expectedPath, StringComparison.OrdinalIgnoreCase))
                return true;

            if (string.Equals(IOPath.GetFileName(actualPath), "pythonw.exe", StringComparison.OrdinalIgnoreCase))
            {
                var trayWindow = FindTrayWindow();
                if (trayWindow != IntPtr.Zero
                    && GetWindowThreadProcessId(trayWindow, out var trayProcessId) != 0
                    && trayProcessId == process.Id)
                    return true;
            }

            var markerPath = IOPath.Combine(_repositoryRoot, "logs", "ellie.pid");
            var parts = File.ReadAllText(markerPath).Split(' ', StringSplitOptions.RemoveEmptyEntries);
            if (parts.Length != 2
                || !int.TryParse(parts[0], out var markerPid)
                || markerPid != process.Id
                || !double.TryParse(parts[1], System.Globalization.NumberStyles.Float,
                    System.Globalization.CultureInfo.InvariantCulture, out var markerStartTime))
                return false;
            var actualStartTime = process.StartTime.ToUniversalTime()
                .Subtract(DateTime.UnixEpoch).TotalSeconds;
            return Math.Abs(actualStartTime - markerStartTime) <= 5.0;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException
            or ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            return false;
        }
    }

    private bool TrackedBackendHasExited()
    {
        try
        {
            return _backendProcess?.HasExited == true;
        }
        catch (InvalidOperationException)
        {
            return true;
        }
    }

    private void DisposeExitedBackendProcess()
    {
        if (!TrackedBackendHasExited())
            return;
        _backendProcess?.Dispose();
        _backendProcess = null;
        _backendPid = 0;
    }

    private void UpdateBootProgress()
    {
        var elapsed = _bootClock.Elapsed.TotalSeconds;
        var step = Math.Min(BootSteps.Length - 1, (int)(elapsed / 3.0));
        BootCountdown.Text = $"Backend restarting · {BootSteps[step]}...";
        BootProgress.Value = Math.Min(92, elapsed / BackendStartupTimeoutSeconds * 100);
        CenterHeadline.Text = $"ELLIE IS {BootSteps[step].ToUpperInvariant()}";
        CenterDetail.Text = "Waiting for the real voice, wake-word, and tray services.";
        SetStatus("Backend restarting", StateBrushColor("Restarting"));
    }

    private bool BackendMutexExists()
    {
        try
        {
            using var mutex = Mutex.OpenExisting(BackendMutexName);
            return true;
        }
        catch (WaitHandleCannotBeOpenedException)
        {
            return false;
        }
    }

    private static IntPtr FindTrayWindow() =>
        FindWindowW("EllieTrayWindowClass", "Ellie Tray");

    private static bool TryGetBackendState(
        out int processId,
        out bool paused,
        out bool screenAwarenessEnabled,
        out bool ready,
        out bool startupComplete,
        out bool startupFailed,
        out bool restartPending,
        out bool trayFound,
        out string failureReason)
    {
        var trayWindow = FindTrayWindow();
        trayFound = trayWindow != IntPtr.Zero;
        processId = 0;
        paused = false;
        screenAwarenessEnabled = false;
        ready = false;
        startupComplete = false;
        startupFailed = false;
        restartPending = false;
        failureReason = "Backend tray IPC window was not found.";
        if (trayWindow == IntPtr.Zero)
            return false;

        if (GetWindowThreadProcessId(trayWindow, out processId) == 0 || processId <= 0)
        {
            failureReason = "Could not resolve the backend process that owns the tray IPC window.";
            return false;
        }

        try
        {
            using var process = Process.GetProcessById(processId);
            if (process.HasExited)
            {
                failureReason = "The process that owns the backend tray IPC window has exited.";
                return false;
            }
        }
        catch (ArgumentException)
        {
            failureReason = "The backend process no longer exists.";
            return false;
        }

        if (SendMessageTimeoutW(
                trayWindow, WmGuiStatus, IntPtr.Zero, IntPtr.Zero,
                0x0002, 800, out var result) == IntPtr.Zero)
        {
            failureReason = "Backend tray IPC did not respond before the timeout.";
            return false;
        }

        var flags = result.ToInt64();
        paused = (flags & BackendPausedFlag) != 0;
        screenAwarenessEnabled = (flags & BackendScreenAwarenessFlag) != 0;
        ready = (flags & BackendReadyFlag) != 0;
        startupComplete = (flags & BackendStartupCompleteFlag) != 0;
        startupFailed = (flags & BackendStartupFailedFlag) != 0;
        restartPending = (flags & BackendRestartPendingFlag) != 0;
        failureReason = ready
            ? ""
            : startupComplete
                ? startupFailed
                    ? "Backend audio listener startup failed."
                    : "Backend audio listener is not healthy."
                : "Backend startup has not completed.";
        return true;
    }

    private void SetReadyState(bool paused, bool screenAwarenessEnabled)
    {
        _bootTimer.Stop();
        BootPanel.Visibility = Visibility.Collapsed;
        BootProgress.Value = 100;
        _stopping = false;
        var changed = !_ready || _paused != paused;
        if (!_ready)
            _healthySince = DateTime.Now;
        _ready = true;
        _paused = paused;
        if (_healthySince != default && DateTime.Now - _healthySince >= TimeSpan.FromSeconds(60))
            _restartAttempts = 0;
        BootButton.IsEnabled = false;
        BootButton.Foreground = new SolidColorBrush(MediaColor.FromRgb(156, 170, 163));
        PauseButton.IsEnabled = true;
        PauseButton.Content = paused ? "RESUME" : "PAUSE";
        StopButton.IsEnabled = true;
        RestartButton.IsEnabled = true;
        ScreenAwarenessButton.IsEnabled = true;
        ScreenAwarenessButton.Content = screenAwarenessEnabled
            ? "SCREEN AWARENESS: ON"
            : "SCREEN AWARENESS: OFF";
        ScreenAwarenessButton.Background = new SolidColorBrush(screenAwarenessEnabled
            ? MediaColor.FromRgb(57, 229, 140)
            : MediaColor.FromRgb(23, 35, 41));
        ScreenAwarenessButton.Foreground = new SolidColorBrush(screenAwarenessEnabled
            ? MediaColor.FromRgb(7, 18, 12)
            : MediaColor.FromRgb(232, 240, 237));
        if (!changed)
            return;
        ApplyState(paused ? "Paused" : "Idle");
        SetStatus(paused ? "Paused" : "Running", StateBrushColor(paused ? "Paused" : "Idle"));
        CenterHeadline.Text = paused ? "ELLIE IS PAUSED" : "ELLIE IS RUNNING";
        CenterDetail.Text = paused
            ? "Ellie is running in the background. Resume to listen."
            : "Wake word and F9 push-to-talk are active.";
    }

    private void SetOfflineState()
    {
        _bootTimer.Stop();
        _watchdogEnabled = false;
        _ready = false;
        _paused = false;
        _stopping = false;
        BootPanel.Visibility = Visibility.Collapsed;
        BootButton.IsEnabled = true;
        BootButton.Foreground = new SolidColorBrush(MediaColor.FromRgb(7, 18, 12));
        PauseButton.IsEnabled = false;
        PauseButton.Content = "PAUSE";
        StopButton.IsEnabled = false;
        RestartButton.IsEnabled = false;
        ScreenAwarenessButton.IsEnabled = false;
        ScreenAwarenessButton.Content = "SCREEN AWARENESS: OFF";
        ApplyState("Offline");
        SetStatus("Offline", StateBrushColor("Offline"));
        CenterHeadline.Text = "ELLIE IS OFFLINE";
        CenterDetail.Text = "Start Ellie to enable wake word and F9 push-to-talk.";
    }

    private void SetRestartingState(string detail)
    {
        _ready = false;
        _paused = false;
        BootPanel.Visibility = Visibility.Collapsed;
        BootButton.IsEnabled = false;
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = false;
        RestartButton.IsEnabled = false;
        ScreenAwarenessButton.IsEnabled = false;
        ApplyState("Restarting");
        SetStatus("Backend restarting", StateBrushColor("Restarting"));
        CenterHeadline.Text = "BACKEND RESTARTING";
        CenterDetail.Text = detail;
    }

    private void SetBackendDownState(string detail)
    {
        _watchdogEnabled = false;
        _ready = false;
        _paused = false;
        BootPanel.Visibility = Visibility.Collapsed;
        BootButton.IsEnabled = true;
        BootButton.Foreground = new SolidColorBrush(MediaColor.FromRgb(7, 18, 12));
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = false;
        RestartButton.IsEnabled = false;
        ScreenAwarenessButton.IsEnabled = false;
        ApplyState("Restarting");
        SetStatus("Backend down", StateBrushColor("Restarting"));
        CenterHeadline.Text = "BACKEND IS DOWN";
        CenterDetail.Text = detail;
    }

    private void LogBackendHealth(string message)
    {
        try
        {
            var logPath = IOPath.Combine(_repositoryRoot, "logs", "gui-watchdog.log");
            Directory.CreateDirectory(IOPath.GetDirectoryName(logPath)!);
            File.AppendAllText(
                logPath,
                $"{DateTimeOffset.Now:yyyy-MM-dd HH:mm:ss.fff zzz} {message}{Environment.NewLine}");
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            System.Diagnostics.Debug.WriteLine($"Could not write backend watchdog log: {ex.Message}");
        }
    }

    private void ShowStartupError(string message)
    {
        _ready = false;
        BootPanel.Visibility = Visibility.Collapsed;
        BootButton.IsEnabled = true;
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = false;
        RestartButton.IsEnabled = false;
        ScreenAwarenessButton.IsEnabled = false;
        ApplyState("Offline");
        SetStatus("Startup error", MediaColor.FromRgb(255, 93, 93));
        CenterHeadline.Text = "ELLIE COULD NOT START";
        CenterDetail.Text = message;
    }

    private void Pause_Click(object sender, RoutedEventArgs e)
    {
        if (!_ready)
            return;
        var trayWindow = FindTrayWindow();
        if (trayWindow != IntPtr.Zero)
            PostMessageW(trayWindow, WmCommand, (IntPtr)ToggleListeningCommand, IntPtr.Zero);
    }

    private void ScreenAwareness_Click(object sender, RoutedEventArgs e)
    {
        if (!_ready)
            return;
        var trayWindow = FindTrayWindow();
        if (trayWindow != IntPtr.Zero)
            PostMessageW(trayWindow, WmCommand, (IntPtr)ToggleScreenAwarenessCommand, IntPtr.Zero);
    }

    private void Restart_Click(object sender, RoutedEventArgs e)
    {
        if (!_ready)
            return;
        var trayWindow = FindTrayWindow();
        if (trayWindow != IntPtr.Zero
            && PostMessageW(trayWindow, WmCommand, (IntPtr)RestartBackendCommand, IntPtr.Zero))
            BeginRestartHandoff(_backendPid);
    }

    private void Stop_Click(object sender, RoutedEventArgs e)
    {
        if (!_ready || System.Windows.MessageBox.Show(this,
                "Quit Ellie? This stops wake-word and F9 listening until the next start.",
                "Stop Ellie?", MessageBoxButton.YesNo, MessageBoxImage.Question) != MessageBoxResult.Yes)
            return;

        _ready = false;
        _watchdogEnabled = false;
        _nextRestartAt = default;
        _stopping = true;
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = false;
        RestartButton.IsEnabled = false;
        ScreenAwarenessButton.IsEnabled = false;
        SetStatus("Stopping", MediaColor.FromRgb(244, 189, 88));
        CenterHeadline.Text = "ELLIE IS STOPPING";
        CenterDetail.Text = "Waiting for voice services to shut down.";
        var trayWindow = FindTrayWindow();
        if (trayWindow != IntPtr.Zero)
            PostMessageW(trayWindow, WmCommand, (IntPtr)QuitBackendCommand, IntPtr.Zero);
    }

    private void TitleBar_MouseLeftButtonDown(object sender, System.Windows.Input.MouseButtonEventArgs e)
    {
        if (e.LeftButton == System.Windows.Input.MouseButtonState.Pressed)
            DragMove();
    }

    private void Help_Click(object sender, RoutedEventArgs e)
    {
        var help = new CommandHelpWindow { Owner = this };
        help.ShowDialog();
    }

    private void Placement_Click(object sender, RoutedEventArgs e)
    {
        var placement = new PlacementWindow(
            IOPath.Combine(_repositoryRoot, "config.json"),
            ReloadPopupPosition)
        {
            Owner = this
        };
        placement.ShowDialog();
    }

    private void PanelPositionSelector_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (PanelPositionSelector.SelectedItem is not ComboBoxItem selected
            || !Enum.TryParse<PopupPanelSide>(selected.Content?.ToString(), ignoreCase: true, out var side)
            || !Enum.IsDefined(side))
            return;

        PopupPlacementSettings.SavePanelSide(
            IOPath.Combine(_repositoryRoot, "config.json"),
            side);
        ReloadPopupPosition();
    }

    private static void ReloadPopupPosition()
    {
        var trayWindow = FindTrayWindow();
        if (trayWindow != IntPtr.Zero)
            PostMessageW(trayWindow, WmCommand, (IntPtr)ReloadPopupPositionCommand, IntPtr.Zero);
    }

    private void Logo_MouseLeftButtonUp(object sender, System.Windows.Input.MouseButtonEventArgs e)
    {
        FocusExistingOrb();
    }

    private static void FocusExistingOrb()
    {
        var trayWindow = FindTrayWindow();
        if (trayWindow != IntPtr.Zero)
            PostMessageW(trayWindow, WmCommand, (IntPtr)FocusHudCommand, IntPtr.Zero);
    }

    private void ApplyState(string state)
    {
        _visualState = state;
        CoreScale.BeginAnimation(ScaleTransform.ScaleXProperty, null);
        CoreScale.BeginAnimation(ScaleTransform.ScaleYProperty, null);
        ListeningScaleA.BeginAnimation(ScaleTransform.ScaleXProperty, null);
        ListeningScaleA.BeginAnimation(ScaleTransform.ScaleYProperty, null);
        ListeningScaleB.BeginAnimation(ScaleTransform.ScaleXProperty, null);
        ListeningScaleB.BeginAnimation(ScaleTransform.ScaleYProperty, null);
        SpeakingScaleA.BeginAnimation(ScaleTransform.ScaleXProperty, null);
        SpeakingScaleA.BeginAnimation(ScaleTransform.ScaleYProperty, null);
        SpeakingScaleB.BeginAnimation(ScaleTransform.ScaleXProperty, null);
        SpeakingScaleB.BeginAnimation(ScaleTransform.ScaleYProperty, null);
        ThinkingRotation.BeginAnimation(RotateTransform.AngleProperty, null);
        CoreScale.ScaleX = CoreScale.ScaleY = 1;
        ListeningScaleA.ScaleX = ListeningScaleA.ScaleY = 0.84;
        ListeningScaleB.ScaleX = ListeningScaleB.ScaleY = 0.84;
        SpeakingScaleA.ScaleX = SpeakingScaleA.ScaleY = 0.9;
        SpeakingScaleB.ScaleX = SpeakingScaleB.ScaleY = 0.9;

        IdleRing.Visibility = Visibility.Collapsed;
        GlowOuter.Visibility = state == "Offline" ? Visibility.Collapsed : Visibility.Visible;
        GlowInner.Visibility = state == "Offline" ? Visibility.Collapsed : Visibility.Visible;
        ListeningRingA.Visibility = ListeningRingB.Visibility = Visibility.Collapsed;
        ThinkingOrbit.Visibility = Visibility.Collapsed;
        SpeakingRingA.Visibility = SpeakingRingB.Visibility = Visibility.Collapsed;
        SpeakingWave.Visibility = Visibility.Collapsed;

        var color = StateBrushColor(state);
        CoreCircle.Stroke = new SolidColorBrush(color);
        GlowOuter.Stroke = new SolidColorBrush(MediaColor.FromArgb(48, color.R, color.G, color.B));
        GlowInner.Stroke = new SolidColorBrush(MediaColor.FromArgb(90, color.R, color.G, color.B));
        GlowOuterEffect.Color = color;
        GlowOuterEffect.Opacity = state == "Idle" ? 0.13 : 0.24;
        CoreCircle.Fill = new SolidColorBrush(state is "Offline" or "Restarting"
            ? MediaColor.FromRgb(32, 40, 43)
            : MediaColor.FromRgb(16, 38, 27));
        OrbHighlight.Color = MediaColor.FromArgb(state == "Offline" ? (byte)48 : (byte)210, color.R, color.G, color.B);
        OrbMidtone.Color = MediaColor.FromArgb(state == "Offline" ? (byte)20 : (byte)120, color.R, color.G, color.B);
        OrbShadow.Color = MediaColor.FromArgb(16, color.R, color.G, color.B);
        OrbGlow.Color = color;
        OrbGlow.Opacity = state == "Offline" ? 0.08 : state == "Paused" ? 0.12 : 0.5;
        CoreGlow.Color = color;
        CoreGlow.Opacity = state == "Idle" ? 0.12 : 0.3;

        if (state == "Offline")
            return;

        if (state == "Paused")
        {
            IdleRing.Visibility = Visibility.Visible;
            IdleRing.Stroke = new SolidColorBrush(MediaColor.FromArgb(95, color.R, color.G, color.B));
            IdleRing.Opacity = 0.35;
            GlowOuter.Stroke = new SolidColorBrush(MediaColor.FromArgb(24, color.R, color.G, color.B));
            GlowInner.Stroke = new SolidColorBrush(MediaColor.FromArgb(38, color.R, color.G, color.B));
            CoreCircle.Fill = new SolidColorBrush(MediaColor.FromRgb(34, 33, 25));
            CoreGlow.Opacity = 0.08;
            GlowOuterEffect.Opacity = 0.08;
            return;
        }

        if (state == "Restarting")
        {
            IdleRing.Visibility = Visibility.Visible;
            IdleRing.Stroke = new SolidColorBrush(MediaColor.FromArgb(150, color.R, color.G, color.B));
            IdleRing.BeginAnimation(OpacityProperty,
                new DoubleAnimation(0.25, 0.9, TimeSpan.FromSeconds(0.7))
                {
                    AutoReverse = true,
                    RepeatBehavior = RepeatBehavior.Forever
                });
            var pulse = new DoubleAnimation(0.96, 1.04, TimeSpan.FromSeconds(0.7))
            {
                AutoReverse = true,
                RepeatBehavior = RepeatBehavior.Forever
            };
            CoreScale.BeginAnimation(ScaleTransform.ScaleXProperty, pulse);
            CoreScale.BeginAnimation(ScaleTransform.ScaleYProperty, pulse);
            CoreCircle.Fill = new SolidColorBrush(MediaColor.FromRgb(42, 38, 42));
            OrbGlow.Opacity = 0.28;
            return;
        }

        IdleRing.Stroke = new SolidColorBrush(MediaColor.FromRgb(21, 58, 42));
        IdleRing.Opacity = 0.9;

        if (state is "Idle" or "Booting")
        {
            IdleRing.Visibility = Visibility.Visible;
            var pulse = new DoubleAnimation(1, 1.045, TimeSpan.FromSeconds(2.1))
            {
                AutoReverse = true,
                RepeatBehavior = RepeatBehavior.Forever
            };
            CoreScale.BeginAnimation(ScaleTransform.ScaleXProperty, pulse);
            CoreScale.BeginAnimation(ScaleTransform.ScaleYProperty, pulse);
            return;
        }

        if (state == "Listening")
        {
            ListeningRingA.Visibility = ListeningRingB.Visibility = Visibility.Visible;
            BeginPulseRing(ListeningRingA, ListeningScaleA, TimeSpan.Zero);
            BeginPulseRing(ListeningRingB, ListeningScaleB, TimeSpan.FromSeconds(0.75));
            return;
        }

        if (state == "Thinking")
        {
            ThinkingOrbit.Visibility = Visibility.Visible;
            ThinkingOrbit.Opacity = 1;
            ThinkingRotation.BeginAnimation(RotateTransform.AngleProperty,
                new DoubleAnimation(0, 360, TimeSpan.FromSeconds(2.2))
                {
                    RepeatBehavior = RepeatBehavior.Forever
                });
            return;
        }

        if (state == "Speaking")
        {
            SpeakingRingA.Visibility = SpeakingRingB.Visibility = Visibility.Visible;
            SpeakingWave.Visibility = Visibility.Visible;
            BeginWaveform();
            BeginSpeakingRing(SpeakingRingA, SpeakingScaleA, 0);
            BeginSpeakingRing(SpeakingRingB, SpeakingScaleB, 0.45);
        }
    }

    private static MediaColor StateBrushColor(string state) => state switch
    {
        "Offline" => MediaColor.FromRgb(104, 115, 111),
        "Restarting" => MediaColor.FromRgb(236, 92, 102),
        "Paused" => MediaColor.FromRgb(180, 145, 75),
        "Thinking" => MediaColor.FromRgb(244, 189, 88),
        "Speaking" => MediaColor.FromRgb(88, 184, 255),
        "Listening" => MediaColor.FromRgb(112, 255, 173),
        _ => MediaColor.FromRgb(57, 229, 140)
    };

    private void BeginPulseRing(Ellipse ring, ScaleTransform scale, TimeSpan delay)
    {
        ring.BeginAnimation(OpacityProperty,
            new DoubleAnimation(0.65, 0, TimeSpan.FromSeconds(1.5))
            {
                BeginTime = delay,
                RepeatBehavior = RepeatBehavior.Forever
            });
        var expand = new DoubleAnimation(0.82, 1.35, TimeSpan.FromSeconds(1.5))
        {
            BeginTime = delay,
            RepeatBehavior = RepeatBehavior.Forever
        };
        scale.BeginAnimation(ScaleTransform.ScaleXProperty, expand);
        scale.BeginAnimation(ScaleTransform.ScaleYProperty, expand);
    }

    private void BeginSpeakingRing(Ellipse ring, ScaleTransform scale, double delaySeconds)
    {
        ring.BeginAnimation(OpacityProperty,
            new DoubleAnimation(0.5, 0.05, TimeSpan.FromSeconds(0.8))
            {
                BeginTime = TimeSpan.FromSeconds(delaySeconds),
                AutoReverse = true,
                RepeatBehavior = RepeatBehavior.Forever
            });
        var wave = new DoubleAnimation(0.9, 1.12, TimeSpan.FromSeconds(0.8))
        {
            BeginTime = TimeSpan.FromSeconds(delaySeconds),
            AutoReverse = true,
            RepeatBehavior = RepeatBehavior.Forever
        };
        scale.BeginAnimation(ScaleTransform.ScaleXProperty, wave);
        scale.BeginAnimation(ScaleTransform.ScaleYProperty, wave);
    }

    private void BeginWaveform()
    {
        for (var index = 0; index < _waveLines.Count; index++)
        {
            var line = _waveLines[index];
            var delay = TimeSpan.FromMilliseconds(index * 47);
            var amplitude = 5 + (index % 4) * 3;
            line.BeginAnimation(Line.Y1Property,
                new DoubleAnimation(18 + amplitude, 18 - amplitude, TimeSpan.FromSeconds(0.32))
                {
                    BeginTime = delay,
                    AutoReverse = true,
                    RepeatBehavior = RepeatBehavior.Forever
                });
            line.BeginAnimation(Line.Y2Property,
                new DoubleAnimation(18 - amplitude, 18 + amplitude, TimeSpan.FromSeconds(0.32))
                {
                    BeginTime = delay,
                    AutoReverse = true,
                    RepeatBehavior = RepeatBehavior.Forever
                });
        }
    }

    private void SetStatus(string text, MediaColor color)
    {
        StatusText.Text = text;
        StatusText.Foreground = new SolidColorBrush(color);
    }

}
