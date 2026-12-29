using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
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
    private const int ToggleListeningCommand = 1001;
    private const int QuitBackendCommand = 1003;
    private const int FocusHudCommand = 1004;
    private const int ReloadPopupPositionCommand = 1005;
    private const double BackendStartupTimeoutSeconds = 90;
    private readonly DispatcherTimer _bootTimer;
    private readonly DispatcherTimer _backendTimer;
    private readonly Stopwatch _bootClock = new();
    private readonly List<Line> _waveLines = [];
    private readonly string _repositoryRoot;
    private readonly bool _startEllieOnLoad;
    private Process? _backendProcess;
    private string _visualState = "Offline";
    private bool _ready;
    private bool _paused;
    private bool _stopping;

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindowW(string? className, string? windowName);

    [DllImport("user32.dll")]
    private static extern IntPtr SendMessageW(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool PostMessageW(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    public MainWindow(bool startEllieOnLoad = false)
    {
        InitializeComponent();
        _repositoryRoot = FindRepositoryRoot();
        _startEllieOnLoad = startEllieOnLoad;
        PanelPositionSelector.SelectedItem = PanelPositionSelector.Items
            .Cast<ComboBoxItem>()
            .First(item => string.Equals(
                item.Content?.ToString(),
                PopupPlacementSettings.ReadPanelSide(IOPath.Combine(_repositoryRoot, "config.json")).ToString(),
                StringComparison.OrdinalIgnoreCase));
        PanelPositionSelector.SelectionChanged += PanelPositionSelector_SelectionChanged;
        _bootTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(250) };
        _bootTimer.Tick += BootTimer_Tick;
        _backendTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(500) };
        _backendTimer.Tick += BackendTimer_Tick;
        Loaded += (_, _) =>
        {
            _backendTimer.Start();
            if (_startEllieOnLoad || BackendMutexExists())
                StartBoot();
            else
                SetOfflineState();
        };
        Closed += (_, _) =>
        {
            _bootTimer.Stop();
            _backendTimer.Stop();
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
        var directory = new DirectoryInfo(AppContext.BaseDirectory);
        while (directory is not null)
        {
            if (File.Exists(IOPath.Combine(directory.FullName, "ellie.py")))
                return directory.FullName;
            directory = directory.Parent;
        }
        throw new DirectoryNotFoundException("Could not locate ellie.py above the GUI executable.");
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

    private void StartBoot()
    {
        if (_bootTimer.IsEnabled || _stopping)
            return;

        _ready = false;
        _paused = false;
        BootButton.IsEnabled = false;
        BootButton.Foreground = new SolidColorBrush(MediaColor.FromRgb(156, 170, 163));
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = true;
        BootPanel.Visibility = Visibility.Visible;
        _bootClock.Restart();
        ApplyState("Booting");
        SetStatus("Booting", MediaColor.FromRgb(244, 189, 88));

        try
        {
            if (!BackendMutexExists())
            {
                var pythonw = IOPath.Combine(_repositoryRoot, ".venv", "Scripts", "pythonw.exe");
                if (!File.Exists(pythonw))
                    throw new FileNotFoundException("Ellie's virtual-environment launcher was not found.", pythonw);
                _backendProcess = Process.Start(new ProcessStartInfo
                {
                    FileName = pythonw,
                    Arguments = "\"ellie.py\"",
                    WorkingDirectory = _repositoryRoot,
                    UseShellExecute = false,
                    CreateNoWindow = true
                }) ?? throw new InvalidOperationException("Windows did not start ellie.py.");
            }
        }
        catch (Exception ex) when (ex is IOException or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            ShowStartupError(ex.Message);
            return;
        }

        UpdateBootProgress();
        _bootTimer.Start();
    }

    private void BootTimer_Tick(object? sender, EventArgs e)
    {
        if (TryGetBackendState(out var paused))
        {
            SetReadyState(paused);
            return;
        }

        if (_bootClock.Elapsed.TotalSeconds >= BackendStartupTimeoutSeconds)
        {
            _bootTimer.Stop();
            ShowStartupError("Ellie did not finish starting. Check logs\\ellie.log.");
            return;
        }
        UpdateBootProgress();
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

        if (TryGetBackendState(out var paused))
        {
            SetReadyState(paused);
            return;
        }

        if (!BackendMutexExists())
        {
            if (_ready)
                SetOfflineState();
        }
        else
        {
            StartBoot();
        }
    }

    private void UpdateBootProgress()
    {
        var elapsed = _bootClock.Elapsed.TotalSeconds;
        var step = Math.Min(BootSteps.Length - 1, (int)(elapsed / 3.0));
        BootCountdown.Text = $"Starting Ellie · {BootSteps[step]}...";
        BootProgress.Value = Math.Min(92, elapsed / BackendStartupTimeoutSeconds * 100);
        CenterHeadline.Text = $"ELLIE IS {BootSteps[step].ToUpperInvariant()}";
        CenterDetail.Text = "Waiting for the real voice, wake-word, and tray services.";
        SetStatus("Booting", MediaColor.FromRgb(244, 189, 88));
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

    private static bool TryGetBackendState(out bool paused)
    {
        var trayWindow = FindTrayWindow();
        if (trayWindow == IntPtr.Zero)
        {
            paused = false;
            return false;
        }
        paused = SendMessageW(trayWindow, WmGuiStatus, IntPtr.Zero, IntPtr.Zero) != IntPtr.Zero;
        return true;
    }

    private void SetReadyState(bool paused)
    {
        _bootTimer.Stop();
        BootPanel.Visibility = Visibility.Collapsed;
        BootProgress.Value = 100;
        _stopping = false;
        var changed = !_ready || _paused != paused;
        _ready = true;
        _paused = paused;
        BootButton.IsEnabled = false;
        BootButton.Foreground = new SolidColorBrush(MediaColor.FromRgb(156, 170, 163));
        PauseButton.IsEnabled = true;
        PauseButton.Content = paused ? "RESUME" : "PAUSE";
        StopButton.IsEnabled = true;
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
        _ready = false;
        _paused = false;
        _stopping = false;
        BootPanel.Visibility = Visibility.Collapsed;
        BootButton.IsEnabled = true;
        BootButton.Foreground = new SolidColorBrush(MediaColor.FromRgb(7, 18, 12));
        PauseButton.IsEnabled = false;
        PauseButton.Content = "PAUSE";
        StopButton.IsEnabled = false;
        ApplyState("Offline");
        SetStatus("Offline", StateBrushColor("Offline"));
        CenterHeadline.Text = "ELLIE IS OFFLINE";
        CenterDetail.Text = "Start Ellie to enable wake word and F9 push-to-talk.";
    }

    private void ShowStartupError(string message)
    {
        _ready = false;
        BootPanel.Visibility = Visibility.Collapsed;
        BootButton.IsEnabled = true;
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = false;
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

    private void Stop_Click(object sender, RoutedEventArgs e)
    {
        if (!_ready || System.Windows.MessageBox.Show(this,
                "Quit Ellie? This stops wake-word and F9 listening until the next start.",
                "Stop Ellie?", MessageBoxButton.YesNo, MessageBoxImage.Question) != MessageBoxResult.Yes)
            return;

        _ready = false;
        _stopping = true;
        PauseButton.IsEnabled = false;
        StopButton.IsEnabled = false;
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

    private void Minimize_Click(object sender, RoutedEventArgs e) => WindowState = WindowState.Minimized;

    private void Maximize_Click(object sender, RoutedEventArgs e)
    {
        WindowState = WindowState == WindowState.Maximized ? WindowState.Normal : WindowState.Maximized;
        MaximizeButton.Content = WindowState == WindowState.Maximized ? "❐" : "□";
    }

    private void Close_Click(object sender, RoutedEventArgs e) => Close();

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
        CoreCircle.Fill = new SolidColorBrush(state == "Offline"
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
