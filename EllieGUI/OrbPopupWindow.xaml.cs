using System.IO;
using System.Text.Json;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Interop;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;
using Color = System.Windows.Media.Color;

namespace EllieGUI;

public partial class OrbPopupWindow : Window
{
    private enum PopupInputMode
    {
        None,
        Inline,
        TranscriptReview
    }

    private const double OrbWindowSize = 92;
    private const double PanelGap = 12;
    private const double PanelMaxWidth = 340;
    private const double PanelMaxHeight = 300;
    private static readonly Duration StateTransition = new(TimeSpan.FromMilliseconds(320));
    private const int TypedInputHotkeyId = 0xE114;
    private const int WmHotkey = 0x0312;
    private const uint ModAlt = 0x0001;
    private const uint ModControl = 0x0002;
    private const uint ModNoRepeat = 0x4000;
    private const uint VkT = 0x54;
    private const uint GaRootOwner = 3;
    private readonly DispatcherTimer _hoverIntentTimer;
    private readonly DispatcherTimer _hideTimer;
    private readonly DispatcherTimer _collapsePanelTimer;
    private readonly DispatcherTimer _countdownTimer;
    private readonly DispatcherTimer _transcriptReviewTimer;
    private readonly DispatcherTimer _controlStateTimer;
    private readonly ContentWindow _contentWindow;
    private readonly List<string> _typedHistory = [];
    private readonly string _settingsPath;
    private readonly ControlStateStore _controlStateStore;
    private readonly SolidColorBrush _orbBrush = new(Color.FromRgb(57, 229, 140));
    private readonly SolidColorBrush _rimBrush = new(Color.FromArgb(78, 238, 255, 249));
    private readonly SolidColorBrush _statusBrush = new(Color.FromRgb(57, 229, 140));
    private Rect _workArea;
    private double _orbLeft;
    private double _orbTop;
    private Rect _chatPanelBounds = Rect.Empty;
    private double _anchorX;
    private double _anchorY;
    private Point _panelPlacementOffset;
    private PopupPanelSide _effectivePanelSide = PopupPanelSide.Right;
    private bool _hasAnchor;
    private double _countdownEndsAt;
    private double _countdownDuration;
    private double _transcriptReviewEndsAt;
    private double _transcriptReviewRemaining;
    private long _transcriptReviewGeneration;
    private string _transcriptReviewOriginalText = "";
    private bool _panelExpanded;
    private bool _closingFromHost;
    private bool _userScrolledUp;
    private bool _inputActive;
    private bool _transcriptReviewPaused;
    private bool _transcriptReviewSubmitting;
    private bool _transcriptReviewEditing;
    private bool _settingInputText;
    private bool _replaceTranscriptOnNextKey;
    private bool _controlStateReadFailureReported;
    private PopupPanelSide _panelSide = PopupPanelSide.Right;
    private bool _dragCandidate;
    private bool _typedInputHotkeyRegistered;
    private PopupInputMode _inputMode;
    private Point _mouseDownPoint;
    private int _historyIndex;
    private string _historyDraft = "";

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool RegisterHotKey(IntPtr window, int id, uint modifiers, uint key);

    [DllImport("user32.dll")]
    private static extern bool UnregisterHotKey(IntPtr window, int id);

    [StructLayout(LayoutKind.Sequential)]
    private struct NativePoint
    {
        public int X;
        public int Y;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [DllImport("user32.dll")]
    private static extern bool GetCursorPos(out NativePoint point);

    [DllImport("user32.dll")]
    private static extern bool GetWindowRect(IntPtr window, out NativeRect rect);

    [DllImport("user32.dll")]
    private static extern IntPtr WindowFromPoint(NativePoint point);

    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr window, uint flags);

    public event Action? CloseRequested;
    public event Action? InputOpened;
    public event Action<string>? TypedCommandSubmitted;
    public event Action<long>? TranscriptReviewCancelled;
    public event Action<bool>? ContentPinChanged;
    public event Action? ContentManualClosed;
    public event Action? ContentShown;
    public event Action? ContentAutoClosed;

    public OrbPopupWindow()
    {
        InitializeComponent();
        _contentWindow = new ContentWindow();
        _contentWindow.PinChanged += pinned => ContentPinChanged?.Invoke(pinned);
        _contentWindow.ManualClosed += () => ContentManualClosed?.Invoke();
        _contentWindow.Shown += () => ContentShown?.Invoke();
        _contentWindow.AutoClosed += () => ContentAutoClosed?.Invoke();
        LocationChanged += (_, _) => UpdateContentWindowAnchor();
        _settingsPath = PopupPlacementSettings.FindSettingsPath();
        _controlStateStore = new ControlStateStore(
            Path.Combine(Path.GetDirectoryName(_settingsPath)!, "data", "control_state.json"));
        _panelSide = PopupPlacementSettings.ReadPanelSide(_settingsPath);
        PanelPopup.PlacementTarget = OrbSurface;
        PanelPopup.CustomPopupPlacementCallback = PanelPopup_CustomPopupPlacementCallback;
        OrbBase.Stroke = _orbBrush;
        OuterBloom.Stroke = _orbBrush;
        IdleRim.Stroke = _orbBrush;
        ListeningRingA.Stroke = _orbBrush;
        ListeningRingB.Stroke = _orbBrush;
        ThinkingOrbitA.Stroke = _orbBrush;
        ThinkingOrbitB.Stroke = _orbBrush;
        SpeakingRingA.Stroke = _orbBrush;
        SpeakingRingB.Stroke = _orbBrush;
        RimLight.Stroke = _rimBrush;
        PanelStatus.Foreground = _statusBrush;

        _hoverIntentTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(150) };
        _hoverIntentTimer.Tick += (_, _) =>
        {
            _hoverIntentTimer.Stop();
            if (IsPointerInsideWindow())
                ShowPanel();
        };
        _hideTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(250) };
        _hideTimer.Tick += (_, _) =>
        {
            _hideTimer.Stop();
            if (!IsPointerInsideWindow())
                HidePanelSmoothly();
        };
        _collapsePanelTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(170) };
        _collapsePanelTimer.Tick += (_, _) =>
        {
            _collapsePanelTimer.Stop();
            if (!_panelExpanded)
            {
                TextPanel.Visibility = Visibility.Collapsed;
                if (_inputMode == PopupInputMode.Inline && !_inputActive)
                {
                    _inputMode = PopupInputMode.None;
                    HideInput(clearText: true);
                }
                SetWindowBounds(expanded: false);
            }
        };
        _countdownTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        _countdownTimer.Tick += (_, _) => UpdateCountdown();
        _transcriptReviewTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        _transcriptReviewTimer.Tick += (_, _) => UpdateTranscriptReview();
        _controlStateTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        _controlStateTimer.Tick += (_, _) => RefreshControlIndicator();
        Loaded += (_, _) =>
        {
            RefreshControlIndicator();
            UpdateWorkArea();
            PositionOrbFromAnchor();
            UpdateContentWindowAnchor();
            StartAnimations();
        };
        IsVisibleChanged += (_, _) =>
        {
            if (IsVisible)
            {
                RefreshControlIndicator();
                _controlStateTimer.Start();
            }
            else
            {
                _controlStateTimer.Stop();
            }
        };
        SourceInitialized += (_, _) =>
        {
            if (PresentationSource.FromVisual(this) is HwndSource source)
            {
                source.AddHook(WindowMessageHook);
                _typedInputHotkeyRegistered = RegisterHotKey(
                    source.Handle,
                    TypedInputHotkeyId,
                    ModControl | ModAlt | ModNoRepeat,
                    VkT);
                if (!_typedInputHotkeyRegistered)
                    Console.Error.WriteLine($"Could not register Ctrl+Alt+T (Win32 error {Marshal.GetLastWin32Error()}).");
            }
        };
    }

    public void HandleCommand(string json)
    {
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        var type = ReadString(root, "type");
        switch (type)
        {
            case "status":
                ApplyStatus(ReadString(root, "status"), ReadString(root, "detail"));
                break;
            case "transcript":
                var transcript = ReadString(root, "text");
                PanelTranscript.Text = transcript;
                var inputVisible = CommandInput.Visibility == Visibility.Visible;
                PanelTranscript.Visibility = transcript.Length == 0 || inputVisible
                    ? Visibility.Collapsed
                    : Visibility.Visible;
                if (_inputMode == PopupInputMode.Inline && !_inputActive)
                {
                    SetInputText(transcript);
                    _replaceTranscriptOnNextKey = transcript.Length > 0;
                }
                if (_panelExpanded)
                    SetWindowBounds(expanded: true);
                break;
            case "transcript_review":
                StartTranscriptReview(
                    ReadString(root, "text"),
                    ReadInt64(root, "generation"),
                    root.TryGetProperty("seconds", out var reviewSeconds)
                        ? reviewSeconds.GetDouble()
                        : 2);
                break;
            case "transcript_review_cancel":
                CancelTranscriptReviewFromHost();
                break;
            case "reply":
                ApplyReply(ReadString(root, "text"));
                break;
            case "visibility":
                SetPopupVisible(root.TryGetProperty("visible", out var visible) && visible.GetBoolean());
                break;
            case "anchor":
                ApplyAnchor(root);
                break;
            case "countdown_start":
                StartCountdown(root.TryGetProperty("seconds", out var seconds) ? seconds.GetDouble() : 0);
                break;
            case "countdown_clear":
                ClearCountdown();
                break;
            // JSONL stdin IPC: {"type":"content_text","text":"..."},
            // {"type":"content_image","path":"..."}, {"type":"content_face"},
            // {"type":"content_face_hide"}, {"type":"content_hide"},
            // {"type":"content_clear"}, {"type":"content_dismiss"}.
            case "content_text":
                UpdateContentWindowAnchor();
                _contentWindow.ShowText(
                    ReadString(root, "text"),
                    ReadStringArray(root, "frames"),
                    (int)ReadInt64(root, "interval_ms"),
                    ReadBool(root, "big"));
                break;
            case "content_ascii_frames":
                UpdateContentWindowAnchor();
                _contentWindow.ShowAsciiFrames(
                    ReadString(root, "title"),
                    ReadStringArray(root, "frames"),
                    ReadDouble(root, "fps", 2.0));
                break;
            case "content_face":
                UpdateContentWindowAnchor();
                _contentWindow.ShowFace();
                break;
            case "content_scene":
                UpdateContentWindowAnchor();
                _contentWindow.ShowScene(ReadString(root, "scene"), ReadSceneParams(root));
                break;
            case "content_face_hide":
                _contentWindow.HideFace();
                break;
            case "content_image":
                UpdateContentWindowAnchor();
                _contentWindow.ShowImage(ReadString(root, "path"));
                break;
            case "content_hide":
                _contentWindow.HideContent();
                break;
            case "content_clear":
                _contentWindow.ClearContent();
                break;
            case "content_dismiss":
                _contentWindow.DismissIfUnpinned();
                break;
            case "shutdown":
                CloseFromHost();
                break;
        }
    }

    public void CloseFromHost()
    {
        if (_closingFromHost)
            return;
        _closingFromHost = true;
        Close();
    }

    protected override void OnClosing(System.ComponentModel.CancelEventArgs e)
    {
        if (!_closingFromHost)
        {
            e.Cancel = true;
            CloseRequested?.Invoke();
            return;
        }
        base.OnClosing(e);
    }

    protected override void OnClosed(EventArgs e)
    {
        _hoverIntentTimer.Stop();
        _hideTimer.Stop();
        _collapsePanelTimer.Stop();
        _countdownTimer.Stop();
        _transcriptReviewTimer.Stop();
        _controlStateTimer.Stop();
        if (_typedInputHotkeyRegistered)
            UnregisterHotKey(new WindowInteropHelper(this).Handle, TypedInputHotkeyId);
        _contentWindow.Close();
        base.OnClosed(e);
    }

    private void RefreshControlIndicator()
    {
        try
        {
            PcControlIndicator.Visibility = ControlStateStore.IsIndicatorVisible(
                _controlStateStore.Read()) ? Visibility.Visible : Visibility.Collapsed;
            _controlStateReadFailureReported = false;
        }
        catch (Exception ex) when (
            ex is IOException or UnauthorizedAccessException or JsonException)
        {
            if (!_controlStateReadFailureReported)
                Console.Error.WriteLine($"Could not read PC Control state for orb: {ex.Message}");
            _controlStateReadFailureReported = true;
        }
    }

    private IntPtr WindowMessageHook(IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        if (message == 0x02E0)
        {
            Dispatcher.BeginInvoke(new Action(() =>
            {
                UpdateWorkArea();
                PositionOrbFromAnchor();
                UpdateContentWindowAnchor();
            }));
        }
        if (message == WmHotkey && wParam.ToInt32() == TypedInputHotkeyId)
        {
            handled = true;
            OpenInlineInput();
        }
        return IntPtr.Zero;
    }

    private void ApplyStatus(string state, string detail)
    {
        if (string.IsNullOrWhiteSpace(state))
            state = "Idle";
        PanelStatus.Text = state;
        PanelDetail.Text = detail;
        if (state != "Listening")
        {
            // States are exclusive: never let a stale follow-up countdown
            // overwrite Reviewing / Executing / Speaking / Idle.
            _countdownTimer.Stop();
            _countdownEndsAt = 0;
            _countdownDuration = 0;
        }
        SetState(state);
    }

    private void SetState(string state)
    {
        var color = StateColor(state);
        AnimateColor(_orbBrush, color);
        AnimateColor(_statusBrush, color);
        AnimateColor(CoreHighlight, Tint(color, Colors.White, 0.62));
        AnimateColor(CoreMidtone, Tint(color, Colors.White, 0.06));
        AnimateColor(CoreEdge, Tint(color, Color.FromRgb(7, 12, 18), 0.72));
        AnimateColor(BloomEffect, color);
        AnimateColor(ThinkingOrbitA.Effect as System.Windows.Media.Effects.DropShadowEffect, color);
        AnimateColor(SpeakingRingA.Effect as System.Windows.Media.Effects.DropShadowEffect, color);

        var active = state switch
        {
            "Listening" or "Reviewing" => ListeningGroup,
            "Thinking" or "Executing" => ThinkingGroup,
            "Speaking" => SpeakingGroup,
            _ => null
        };
        AnimateOpacity(ListeningGroup, active == ListeningGroup ? 1 : 0);
        AnimateOpacity(ThinkingGroup, active == ThinkingGroup ? 1 : 0);
        AnimateOpacity(SpeakingGroup, active == SpeakingGroup ? 1 : 0);

        var paused = state == "Paused";
        var glow = state switch
        {
            "Paused" => 0.17,
            "Error" => 0.46,
            "Idle" or "Starting" => 0.34,
            _ => 0.62
        };
        AnimateOpacity(OuterBloom, glow);
        AnimateOpacity(IdleRim, paused ? 0.48 : state is "Idle" or "Starting" or "Error" ? 0.42 : 0.20);
        AnimateOpacity(OrbDepth, paused ? 0.23 : 0.48);
        AnimateOpacity(GlassHighlight, paused ? 0.22 : 0.72);
        AnimateScale(OrbBreath, state switch
        {
            "Listening" or "Reviewing" => (0.985, 1.025, 1.85),
            "Thinking" or "Executing" => (0.99, 1.02, 1.3),
            "Speaking" => (0.965, 1.045, 0.72),
            "Idle" or "Starting" => (0.992, 1.012, 3.2),
            _ => (1, 1, 1)
        });
        AnimateDouble(BloomEffect, System.Windows.Media.Effects.DropShadowEffect.BlurRadiusProperty,
            paused ? 10 : state == "Speaking" ? 19 : 15, 320);
    }

    private void StartAnimations()
    {
        PulseRing(ListeningRingA, ListeningScaleA, 0.82, 1.30, 1.55, 0);
        PulseRing(ListeningRingB, ListeningScaleB, 0.82, 1.30, 1.55, 0.77);
        Rotate(ThinkingRotationA, 2.1, false);
        Rotate(ThinkingRotationB, 1.65, true);
        PulseOpacity(ThinkingOrbitA, 0.35, 0.96, 0.82);
        PulseOpacity(ThinkingOrbitB, 0.22, 0.74, 1.0);
        PulseRing(SpeakingRingA, SpeakingScaleA, 0.84, 1.25, 0.72, 0);
        PulseRing(SpeakingRingB, SpeakingScaleB, 0.82, 1.34, 0.92, 0.24);
        AnimateScale(OrbBreath, (0.992, 1.012, 3.2));
    }

    private static Color StateColor(string state) => state switch
    {
        "Listening" or "Reviewing" => Color.FromRgb(99, 216, 255),
        "Thinking" or "Executing" => Color.FromRgb(178, 138, 255),
        "Speaking" => Color.FromRgb(68, 224, 184),
        "Paused" => Color.FromRgb(245, 185, 66),
        "Error" => Color.FromRgb(255, 93, 93),
        "Looking" => Color.FromRgb(77, 166, 255),
        _ => Color.FromRgb(139, 152, 165)
    };

    private static Color Tint(Color color, Color tint, double amount) => Color.FromRgb(
        (byte)Math.Round(color.R + (tint.R - color.R) * amount),
        (byte)Math.Round(color.G + (tint.G - color.G) * amount),
        (byte)Math.Round(color.B + (tint.B - color.B) * amount));

    private static void AnimateColor(SolidColorBrush? brush, Color target)
    {
        if (brush is null)
            return;
        var animation = new ColorAnimation(brush.Color, target, StateTransition)
        {
            EasingFunction = new CubicEase { EasingMode = EasingMode.EaseInOut }
        };
        brush.BeginAnimation(SolidColorBrush.ColorProperty, animation, HandoffBehavior.SnapshotAndReplace);
    }

    private static void AnimateColor(GradientStop stop, Color target)
    {
        var animation = new ColorAnimation(stop.Color, target, StateTransition)
        {
            EasingFunction = new CubicEase { EasingMode = EasingMode.EaseInOut }
        };
        stop.BeginAnimation(GradientStop.ColorProperty, animation, HandoffBehavior.SnapshotAndReplace);
    }

    private static void AnimateColor(System.Windows.Media.Effects.DropShadowEffect? effect, Color target)
    {
        if (effect is null)
            return;
        var animation = new ColorAnimation(effect.Color, target, StateTransition)
        {
            EasingFunction = new CubicEase { EasingMode = EasingMode.EaseInOut }
        };
        effect.BeginAnimation(System.Windows.Media.Effects.DropShadowEffect.ColorProperty, animation,
            HandoffBehavior.SnapshotAndReplace);
    }

    private static void AnimateOpacity(UIElement element, double target, int milliseconds = 260)
    {
        var animation = new DoubleAnimation(element.Opacity, target, TimeSpan.FromMilliseconds(milliseconds))
        {
            EasingFunction = new CubicEase { EasingMode = EasingMode.EaseInOut }
        };
        element.BeginAnimation(OpacityProperty, animation, HandoffBehavior.SnapshotAndReplace);
    }

    private static void AnimateDouble(
        Animatable target,
        DependencyProperty property,
        double value,
        int milliseconds)
    {
        var current = (double)target.GetValue(property);
        var animation = new DoubleAnimation(current, value, TimeSpan.FromMilliseconds(milliseconds))
        {
            EasingFunction = new CubicEase { EasingMode = EasingMode.EaseInOut }
        };
        target.BeginAnimation(property, animation, HandoffBehavior.SnapshotAndReplace);
    }

    private static void AnimateScale(ScaleTransform transform, (double Low, double High, double Seconds) range)
    {
        var x = new DoubleAnimation(range.Low, range.High, TimeSpan.FromSeconds(range.Seconds))
        {
            AutoReverse = true,
            RepeatBehavior = range.Low == range.High ? new RepeatBehavior(1) : RepeatBehavior.Forever,
            EasingFunction = new SineEase { EasingMode = EasingMode.EaseInOut }
        };
        var y = x.Clone();
        transform.BeginAnimation(ScaleTransform.ScaleXProperty, x, HandoffBehavior.SnapshotAndReplace);
        transform.BeginAnimation(ScaleTransform.ScaleYProperty, y, HandoffBehavior.SnapshotAndReplace);
    }

    private static void PulseRing(
        FrameworkElement ring,
        ScaleTransform scale,
        double low,
        double high,
        double seconds,
        double delay)
    {
        var animation = new DoubleAnimation(low, high, TimeSpan.FromSeconds(seconds))
        {
            BeginTime = TimeSpan.FromSeconds(delay),
            AutoReverse = true,
            RepeatBehavior = RepeatBehavior.Forever,
            EasingFunction = new SineEase { EasingMode = EasingMode.EaseInOut }
        };
        scale.BeginAnimation(ScaleTransform.ScaleXProperty, animation, HandoffBehavior.SnapshotAndReplace);
        scale.BeginAnimation(ScaleTransform.ScaleYProperty, animation.Clone(), HandoffBehavior.SnapshotAndReplace);
        PulseOpacity(ring, 0.72, 0.04, seconds, delay);
    }

    private static void PulseOpacity(FrameworkElement element, double low, double high, double seconds, double delay = 0)
    {
        var animation = new DoubleAnimation(low, high, TimeSpan.FromSeconds(seconds))
        {
            BeginTime = TimeSpan.FromSeconds(delay),
            AutoReverse = true,
            RepeatBehavior = RepeatBehavior.Forever,
            EasingFunction = new SineEase { EasingMode = EasingMode.EaseInOut }
        };
        element.BeginAnimation(OpacityProperty, animation, HandoffBehavior.SnapshotAndReplace);
    }

    private static void Rotate(RotateTransform transform, double seconds, bool reverse)
    {
        var animation = new DoubleAnimation(reverse ? 360 : 0, reverse ? 0 : 360, TimeSpan.FromSeconds(seconds))
        {
            RepeatBehavior = RepeatBehavior.Forever,
            EasingFunction = null
        };
        transform.BeginAnimation(RotateTransform.AngleProperty, animation, HandoffBehavior.SnapshotAndReplace);
    }

    private void SetPopupVisible(bool visible)
    {
        if (visible)
        {
            UpdateWorkArea();
            SetWindowBounds(expanded: _panelExpanded);
            if (!IsVisible)
                Show();
            Topmost = true;
            return;
        }

        if (_inputActive)
        {
            InputOpened?.Invoke();
            return;
        }

        _hoverIntentTimer.Stop();
        _hideTimer.Stop();
        _collapsePanelTimer.Stop();
        _transcriptReviewTimer.Stop();
        _transcriptReviewEndsAt = 0;
        _transcriptReviewPaused = false;
        _transcriptReviewSubmitting = false;
        _transcriptReviewEditing = false;
        _panelExpanded = false;
        _inputMode = PopupInputMode.None;
        _inputActive = false;
        HideInput(clearText: true);
        TextPanel.Visibility = Visibility.Collapsed;
        TextPanel.Opacity = 0;
        SetWindowBounds(expanded: false);
        Hide();
    }

    private void LayoutRoot_MouseEnter(object sender, System.Windows.Input.MouseEventArgs e)
        => HandlePointerEnter();

    private void Panel_MouseEnter(object sender, System.Windows.Input.MouseEventArgs e)
        => HandlePointerEnter();

    private void HandlePointerEnter()
    {
        _hideTimer.Stop();
        _collapsePanelTimer.Stop();
        PauseTranscriptReviewForHover();
        if (!_panelExpanded)
        {
            _hoverIntentTimer.Stop();
            _hoverIntentTimer.Start();
        }
        else
        {
            AnimateOpacity(TextPanel, 1, 140);
        }
    }

    private void LayoutRoot_MouseLeave(object sender, System.Windows.Input.MouseEventArgs e)
        => HandlePointerLeave();

    private void Panel_MouseLeave(object sender, System.Windows.Input.MouseEventArgs e)
        => HandlePointerLeave();

    private void HandlePointerLeave()
    {
        _hoverIntentTimer.Stop();
        if (_inputMode == PopupInputMode.TranscriptReview
            && !CommandInput.IsKeyboardFocusWithin)
        {
            _inputActive = false;
            Dispatcher.BeginInvoke(new Action(() =>
            {
                if (_inputMode == PopupInputMode.TranscriptReview
                    && !_transcriptReviewSubmitting
                    && !_transcriptReviewEditing
                    && !IsPointerInsideWindow())
                    SubmitTranscriptReviewNow();
            }), DispatcherPriority.Input);
        }
        if (_panelExpanded)
        {
            _hideTimer.Stop();
            _hideTimer.Start();
        }
    }

    private void ShowPanel()
    {
        _hideTimer.Stop();
        _collapsePanelTimer.Stop();
        if (_inputMode == PopupInputMode.None)
            ShowInlineInput();
        _panelSide = PopupPlacementSettings.ReadPanelSide(_settingsPath);
        _panelExpanded = true;
        TextPanel.Visibility = Visibility.Visible;
        SetWindowBounds(expanded: true);
        AnimateOpacity(TextPanel, 1, 180);
        Dispatcher.BeginInvoke(new Action(() =>
        {
            if (!_userScrolledUp)
                ConversationScroll.ScrollToEnd();
        }), DispatcherPriority.Loaded);
    }

    private void HidePanelSmoothly()
    {
        if (!_panelExpanded || _inputActive)
            return;
        _panelExpanded = false;
        AnimateOpacity(TextPanel, 0, 170);
        _collapsePanelTimer.Stop();
        _collapsePanelTimer.Start();
    }

    private bool IsPointerInsideWindow()
    {
        if (LayoutRoot.IsMouseOver || TextPanel.IsMouseOver)
            return true;
        var window = new WindowInteropHelper(this).Handle;
        if (window == IntPtr.Zero || !GetCursorPos(out var cursor))
            return false;
        var hoveredWindow = WindowFromPoint(cursor);
        if (hoveredWindow != IntPtr.Zero
            && GetAncestor(hoveredWindow, GaRootOwner) == GetAncestor(window, GaRootOwner))
            return true;
        if (!GetWindowRect(window, out var bounds))
            return false;
        return cursor.X >= bounds.Left && cursor.X < bounds.Right
            && cursor.Y >= bounds.Top && cursor.Y < bounds.Bottom;
    }

    private void SetWindowBounds(bool expanded)
    {
        if (!expanded)
        {
            TextPanel.Visibility = Visibility.Collapsed;
            if (PanelPopup.IsOpen)
                PanelPopup.IsOpen = false;
            _chatPanelBounds = Rect.Empty;
            UpdateContentWindowAnchor();
            return;
        }

        var side = _panelSide;
        double panelWidth;
        double panelHeight;

        if (side is PopupPanelSide.Left or PopupPanelSide.Right)
        {
            var opposite = side == PopupPanelSide.Left
                ? PopupPanelSide.Right
                : PopupPanelSide.Left;
            if (AvailablePanelSpace(side) < PanelMaxWidth
                && AvailablePanelSpace(opposite) >= PanelMaxWidth)
                side = opposite;
            else if (AvailablePanelSpace(side) < PanelMaxWidth
                && AvailablePanelSpace(opposite) > AvailablePanelSpace(side))
                side = opposite;

            panelWidth = Math.Min(PanelMaxWidth, AvailablePanelSpace(side));
            if (panelWidth <= 0)
            {
                TextPanel.Visibility = Visibility.Collapsed;
                PanelPopup.IsOpen = false;
                _chatPanelBounds = Rect.Empty;
                UpdateContentWindowAnchor();
                return;
            }
            panelHeight = MeasurePanelHeight(panelWidth, Math.Min(PanelMaxHeight, _workArea.Height));
            _panelPlacementOffset = new Point(
                side == PopupPanelSide.Left ? -PanelGap - panelWidth : OrbWindowSize + PanelGap,
                Clamp(
                    _orbTop + (OrbWindowSize - panelHeight) / 2,
                    _workArea.Top,
                    _workArea.Bottom - panelHeight) - _orbTop);
        }
        else
        {
            panelWidth = Math.Min(PanelMaxWidth, _workArea.Width);
            var preferredHeight = MeasurePanelHeight(panelWidth, PanelMaxHeight);
            var opposite = side == PopupPanelSide.Top
                ? PopupPanelSide.Bottom
                : PopupPanelSide.Top;
            var sideRoom = AvailablePanelSpace(side);
            var oppositeRoom = AvailablePanelSpace(opposite);
            if (preferredHeight > sideRoom
                && (oppositeRoom >= preferredHeight || oppositeRoom > sideRoom))
                side = opposite;

            var panelMaxHeight = Math.Min(PanelMaxHeight, AvailablePanelSpace(side));
            if (panelWidth <= 0 || panelMaxHeight <= 0)
            {
                TextPanel.Visibility = Visibility.Collapsed;
                PanelPopup.IsOpen = false;
                _chatPanelBounds = Rect.Empty;
                UpdateContentWindowAnchor();
                return;
            }
            panelHeight = MeasurePanelHeight(panelWidth, panelMaxHeight);
            _panelPlacementOffset = new Point(
                Clamp(
                    _orbLeft + (OrbWindowSize - panelWidth) / 2,
                    _workArea.Left,
                    _workArea.Right - panelWidth) - _orbLeft,
                side == PopupPanelSide.Top ? -PanelGap - panelHeight : OrbWindowSize + PanelGap);
        }

        _effectivePanelSide = side;
        TextPanel.Visibility = Visibility.Visible;
        TextPanel.Width = panelWidth;
        TextPanel.Height = panelHeight;
        TextPanel.MaxHeight = panelHeight;
        ConversationScroll.MaxHeight = Math.Max(
            0,
            panelHeight - (InputHint.Visibility == Visibility.Visible ? 88 : 66));
        if (!PanelPopup.IsOpen)
        {
            PanelPopup.IsOpen = true;
        }
        else
        {
            // WPF's Popup does not re-run the custom placement callback when
            // the orb moves or a side/size change keeps the popup open. Nudge
            // the offset so the open chat follows the orb immediately.
            PanelPopup.HorizontalOffset = 0.1;
            PanelPopup.HorizontalOffset = 0;
        }
        _chatPanelBounds = ComputeChatPanelBounds(side, panelWidth, panelHeight);
        UpdateContentWindowAnchor();
    }

    private Rect ComputeChatPanelBounds(
        PopupPanelSide side,
        double panelWidth,
        double panelHeight)
    {
        double left;
        double top;
        switch (side)
        {
            case PopupPanelSide.Left:
                left = _orbLeft - PanelGap - panelWidth;
                top = Clamp(
                    _orbTop + (OrbWindowSize - panelHeight) / 2,
                    _workArea.Top,
                    _workArea.Bottom - panelHeight);
                break;
            case PopupPanelSide.Top:
                left = Clamp(
                    _orbLeft + (OrbWindowSize - panelWidth) / 2,
                    _workArea.Left,
                    _workArea.Right - panelWidth);
                top = _orbTop - PanelGap - panelHeight;
                break;
            case PopupPanelSide.Bottom:
                left = Clamp(
                    _orbLeft + (OrbWindowSize - panelWidth) / 2,
                    _workArea.Left,
                    _workArea.Right - panelWidth);
                top = _orbTop + OrbWindowSize + PanelGap;
                break;
            default:
                left = _orbLeft + OrbWindowSize + PanelGap;
                top = Clamp(
                    _orbTop + (OrbWindowSize - panelHeight) / 2,
                    _workArea.Top,
                    _workArea.Bottom - panelHeight);
                break;
        }
        return new Rect(left, top, panelWidth, panelHeight);
    }

    private CustomPopupPlacement[] PanelPopup_CustomPopupPlacementCallback(
        Size popupSize,
        Size targetSize,
        Point offset)
    {
        var placement = _effectivePanelSide switch
        {
            PopupPanelSide.Top or PopupPanelSide.Bottom => new Point(
                Clamp(
                    _orbLeft + (targetSize.Width - popupSize.Width) / 2,
                    _workArea.Left,
                    _workArea.Right - popupSize.Width) - _orbLeft,
                _effectivePanelSide == PopupPanelSide.Top
                    ? -PanelGap - popupSize.Height
                    : targetSize.Height + PanelGap),
            PopupPanelSide.Left or PopupPanelSide.Right => new Point(
                _effectivePanelSide == PopupPanelSide.Left
                    ? -PanelGap - popupSize.Width
                    : targetSize.Width + PanelGap,
                Clamp(
                    _orbTop + (targetSize.Height - popupSize.Height) / 2,
                    _workArea.Top,
                    _workArea.Bottom - popupSize.Height) - _orbTop),
            _ => _panelPlacementOffset
        };
        return [new CustomPopupPlacement(placement, PopupPrimaryAxis.None)];
    }

    private double AvailablePanelSpace(PopupPanelSide side) => side switch
    {
        PopupPanelSide.Top => Math.Max(0, _orbTop - _workArea.Top - PanelGap),
        PopupPanelSide.Bottom => Math.Max(0, _workArea.Bottom - (_orbTop + OrbWindowSize) - PanelGap),
        PopupPanelSide.Left => Math.Max(0, _orbLeft - _workArea.Left - PanelGap),
        PopupPanelSide.Right => Math.Max(0, _workArea.Right - (_orbLeft + OrbWindowSize) - PanelGap),
        _ => 0
    };

    private double MeasurePanelHeight(double width, double maxHeight)
    {
        TextPanel.Width = width;
        TextPanel.Height = double.NaN;
        TextPanel.MaxHeight = maxHeight;
        ConversationScroll.MaxHeight = Math.Max(
            0,
            maxHeight - (InputHint.Visibility == Visibility.Visible ? 88 : 66));
        TextPanel.Measure(new Size(width, maxHeight));
        return Math.Clamp(TextPanel.DesiredSize.Height, 0, maxHeight);
    }

    private static double Clamp(double value, double minimum, double maximum)
        => Math.Clamp(value, minimum, Math.Max(minimum, maximum));

    private void UpdateWorkArea()
    {
        _workArea = SystemParameters.WorkArea;
        if (!_hasAnchor)
        {
            (_anchorX, _anchorY) = PopupPlacementSettings.DefaultAnchor(_workArea);
            _hasAnchor = true;
        }
        var position = PopupPlacementSettings.ToPosition((_anchorX, _anchorY), _workArea);
        _orbLeft = _workArea.Left + position.X;
        _orbTop = _workArea.Top + position.Y;
        SetWindowBounds(expanded: _panelExpanded);
    }

    private void PositionOrbFromAnchor()
    {
        if (Math.Abs(Left - _orbLeft) > 0.01 || Math.Abs(Top - _orbTop) > 0.01)
        {
            Left = _orbLeft;
            Top = _orbTop;
        }
    }

    private void UpdateContentWindowAnchor()
    {
        var side = PopupPlacementSettings.ReadPanelSide(_settingsPath);
        if (_panelExpanded && side != _panelSide)
        {
            _panelSide = side;
            SetWindowBounds(expanded: true);
            return;
        }
        _contentWindow.UpdateAnchor(Left, Top, _workArea, side, _chatPanelBounds);
    }

    private void ApplyAnchor(JsonElement root)
    {
        UpdateWorkArea();
        var anchor = root.TryGetProperty("default", out var useDefault)
            && useDefault.ValueKind == JsonValueKind.True
                ? PopupPlacementSettings.DefaultAnchor(_workArea)
                : TryReadAnchor(root, out var savedAnchor)
                    ? savedAnchor
                    : PopupPlacementSettings.DefaultAnchor(_workArea);
        _anchorX = anchor.X;
        _anchorY = anchor.Y;
        _hasAnchor = true;
        var position = PopupPlacementSettings.ToPosition(anchor, _workArea);
        _orbLeft = _workArea.Left + position.X;
        _orbTop = _workArea.Top + position.Y;
        PositionOrbFromAnchor();
        UpdateContentWindowAnchor();
        SetWindowBounds(_panelExpanded);
    }

    private static bool TryReadAnchor(JsonElement root, out (double X, double Y) anchor)
    {
        anchor = default;
        if (!root.TryGetProperty("x", out var xValue)
            || !root.TryGetProperty("y", out var yValue)
            || !xValue.TryGetDouble(out var x)
            || !yValue.TryGetDouble(out var y)
            || !double.IsFinite(x)
            || !double.IsFinite(y)
            || x is < 0 or > 1
            || y is < 0 or > 1)
            return false;
        anchor = (x, y);
        return true;
    }

    private void OrbSurface_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (e.ButtonState != System.Windows.Input.MouseButtonState.Pressed)
            return;
        _dragCandidate = true;
        _mouseDownPoint = e.GetPosition(this);
        OrbSurface.CaptureMouse();
        e.Handled = true;
    }

    private void OrbSurface_MouseLeftButtonUp(object sender, MouseButtonEventArgs e)
    {
        if (!_dragCandidate)
            return;
        _dragCandidate = false;
        OrbSurface.ReleaseMouseCapture();
        e.Handled = true;
        OpenInlineInput();
    }

    private void OrbSurface_MouseMove(object sender, MouseEventArgs e)
    {
        if (!_dragCandidate || e.LeftButton != MouseButtonState.Pressed)
            return;
        var current = e.GetPosition(this);
        if (Math.Abs(current.X - _mouseDownPoint.X) < SystemParameters.MinimumHorizontalDragDistance &&
            Math.Abs(current.Y - _mouseDownPoint.Y) < SystemParameters.MinimumVerticalDragDistance)
            return;

        _dragCandidate = false;
        OrbSurface.ReleaseMouseCapture();
        try
        {
            DragMove();
            var orbLeft = Left;
            var orbTop = Top;
            _orbLeft = Math.Clamp(orbLeft, _workArea.Left,
                Math.Max(_workArea.Left, _workArea.Right - OrbWindowSize));
            _orbTop = Math.Clamp(orbTop, _workArea.Top,
                Math.Max(_workArea.Top, _workArea.Bottom - OrbWindowSize));
            PositionOrbFromAnchor();
            _anchorX = (_orbLeft - _workArea.Left) / Math.Max(1, _workArea.Width);
            _anchorY = (_orbTop - _workArea.Top) / Math.Max(1, _workArea.Height);
            SetWindowBounds(expanded: _panelExpanded);
        }
        catch (InvalidOperationException)
        {
            // A drag can be cancelled by Windows when the pointer leaves the work area.
        }
        e.Handled = true;
    }

    private void OpenInlineInput()
    {
        if (!IsVisible)
        {
            UpdateWorkArea();
            SetWindowBounds(expanded: true);
            Show();
        }
        Topmost = true;
        _inputActive = true;
        if (_inputMode != PopupInputMode.TranscriptReview)
        {
            _inputMode = PopupInputMode.Inline;
            SetInputText(PanelTranscript.Text);
            _replaceTranscriptOnNextKey = CommandInput.Text.Length > 0;
            InputHint.Text = "Enter to send | Esc to hide | Up/Down for history";
        }
        PanelTranscript.Visibility = Visibility.Collapsed;
        CommandInput.Visibility = Visibility.Visible;
        InputHint.Visibility = Visibility.Visible;
        _historyIndex = _typedHistory.Count;
        _historyDraft = CommandInput.Text;
        ShowPanel();
        InputOpened?.Invoke();
        Activate();
        Dispatcher.BeginInvoke(new Action(() =>
        {
            CommandInput.Focus();
            Keyboard.Focus(CommandInput);
            CommandInput.CaretIndex = CommandInput.Text.Length;
        }), DispatcherPriority.Input);
    }

    private void ShowInlineInput()
    {
        _inputMode = PopupInputMode.Inline;
        _inputActive = false;
        SetInputText(PanelTranscript.Text);
        _replaceTranscriptOnNextKey = CommandInput.Text.Length > 0;
        InputHint.Visibility = Visibility.Collapsed;
        PanelTranscript.Visibility = Visibility.Collapsed;
        CommandInput.Visibility = Visibility.Visible;
        _historyIndex = _typedHistory.Count;
        _historyDraft = "";
    }

    private void StartTranscriptReview(string text, long generation, double seconds)
    {
        _transcriptReviewTimer.Stop();
        _inputMode = PopupInputMode.TranscriptReview;
        _inputActive = false;
        _transcriptReviewGeneration = generation;
        _transcriptReviewPaused = false;
        _transcriptReviewSubmitting = false;
        _transcriptReviewEditing = false;
        _replaceTranscriptOnNextKey = false;
        _transcriptReviewOriginalText = text;
        PanelTranscript.Text = text;
        PanelTranscript.Visibility = Visibility.Visible;
        _userScrolledUp = false;
        SetInputText(text);
        InputHint.Visibility = Visibility.Visible;
        // Review starts as read-only transcript text. Clicking it switches to
        // the editable textbox and pauses the countdown.
        CommandInput.Visibility = Visibility.Collapsed;
        _historyIndex = _typedHistory.Count;
        _historyDraft = text;
        _transcriptReviewRemaining = Math.Max(0.1, seconds);

        if (!IsVisible)
        {
            UpdateWorkArea();
            SetWindowBounds(expanded: false);
            Show();
        }
        Topmost = true;
        var pointerInside = IsPointerInsideWindow();
        if (pointerInside)
        {
            ShowPanel();
        }
        else
        {
            _panelExpanded = false;
            TextPanel.Visibility = Visibility.Collapsed;
            SetWindowBounds(expanded: false);
        }

        void StartReviewForPointer()
        {
            if (_inputMode != PopupInputMode.TranscriptReview || _transcriptReviewSubmitting)
                return;
            if (!pointerInside && IsPointerInsideWindow())
            {
                pointerInside = true;
                ShowPanel();
            }
            if (!pointerInside)
            {
                SubmitTranscriptReviewNow();
                return;
            }
            if (CommandInput.IsKeyboardFocusWithin)
                PauseTranscriptReview();
            else
                StartTranscriptReviewCountdown(seconds);
        }

        if (pointerInside)
            StartReviewForPointer();
        else
            Dispatcher.BeginInvoke(new Action(StartReviewForPointer), DispatcherPriority.Loaded);
    }

    private void StartTranscriptReviewCountdown(double seconds)
    {
        // Single timer: always cancel the previous countdown before starting.
        _transcriptReviewTimer.Stop();
        if (_inputMode != PopupInputMode.TranscriptReview
            || _transcriptReviewSubmitting
            || _transcriptReviewPaused)
            return;
        _transcriptReviewRemaining = Math.Max(0.1, seconds);
        _transcriptReviewEndsAt =
            Environment.TickCount64 / 1000.0 + _transcriptReviewRemaining;
        InputHint.Visibility = Visibility.Visible;
        _transcriptReviewTimer.Start();
        UpdateTranscriptReview();
    }

    private void UpdateTranscriptReview()
    {
        if (_inputMode != PopupInputMode.TranscriptReview
            || _transcriptReviewPaused
            || _transcriptReviewSubmitting)
        {
            _transcriptReviewTimer.Stop();
            return;
        }

        var remaining = Math.Max(
            0,
            _transcriptReviewEndsAt - Environment.TickCount64 / 1000.0);
        _transcriptReviewRemaining = remaining;
        var seconds = (int)Math.Ceiling(remaining);
        InputHint.Text = _transcriptReviewEditing
            ? "Editing transcript - auto-send paused | Enter sends now | Esc stops editing"
            : $"Sending in {seconds}s... | click transcript to edit | Esc cancels";
        if (remaining <= 0)
        {
            _transcriptReviewTimer.Stop();
            _transcriptReviewEndsAt = 0;
            if (_transcriptReviewSubmitting)
                return;
            _transcriptReviewSubmitting = true;
            var text = (_transcriptReviewEditing ? CommandInput.Text : PanelTranscript.Text).Trim();
            if (text.Length > 0)
                SubmitTypedCommand(text);
            else
                CancelTranscriptReview(notifyHost: true);
        }
    }

    private void PauseTranscriptReview()
    {
        if (_inputMode != PopupInputMode.TranscriptReview || _transcriptReviewSubmitting)
            return;
        if (_transcriptReviewPaused)
        {
            _transcriptReviewTimer.Stop();
            return;
        }
        _transcriptReviewRemaining = Math.Max(
            0,
            _transcriptReviewEndsAt - Environment.TickCount64 / 1000.0);
        _transcriptReviewPaused = true;
        _transcriptReviewTimer.Stop();
        InputHint.Visibility = Visibility.Visible;
        InputHint.Text = "Editing transcript - auto-send paused | Enter sends now | Esc cancels";
    }

    private void PauseTranscriptReviewForHover()
    {
        if (_inputMode != PopupInputMode.TranscriptReview
            || _transcriptReviewSubmitting
            || _transcriptReviewEditing
            || _transcriptReviewPaused
            || !_transcriptReviewTimer.IsEnabled)
            return;
        _transcriptReviewRemaining = Math.Max(
            0,
            _transcriptReviewEndsAt - Environment.TickCount64 / 1000.0);
        _transcriptReviewPaused = true;
        _transcriptReviewTimer.Stop();
        InputHint.Visibility = Visibility.Visible;
        InputHint.Text = "Click transcript to edit | leave to send now | Esc cancels";
    }

    private void SubmitTranscriptReviewNow()
    {
        var text = PanelTranscript.Text.Trim();
        if (text.Length > 0)
            SubmitTypedCommand(text);
        else
            CancelTranscriptReview(notifyHost: true);
    }

    private void ResumeTranscriptReview()
    {
        if (_inputMode != PopupInputMode.TranscriptReview
            || _transcriptReviewSubmitting)
            return;
        _transcriptReviewPaused = false;
        // Resume from the remaining time captured when editing started.
        var remaining = Math.Max(0.1, _transcriptReviewRemaining);
        StartTranscriptReviewCountdown(remaining);
    }

    private void BeginTranscriptReviewEdit()
    {
        if (_inputMode != PopupInputMode.TranscriptReview
            || _transcriptReviewSubmitting)
            return;
        _transcriptReviewEditing = true;
        _inputActive = true;
        _hideTimer.Stop();
        _collapsePanelTimer.Stop();
        if (!_panelExpanded)
            ShowPanel();
        PanelTranscript.Visibility = Visibility.Collapsed;
        CommandInput.Visibility = Visibility.Visible;
        SetInputText(PanelTranscript.Text);
        PauseTranscriptReview();
        InputHint.Visibility = Visibility.Visible;
        Activate();
        Dispatcher.BeginInvoke(new Action(() =>
        {
            if (_inputMode != PopupInputMode.TranscriptReview || !_transcriptReviewEditing)
                return;
            CommandInput.Focus();
            Keyboard.Focus(CommandInput);
            CommandInput.CaretIndex = CommandInput.Text.Length;
            CommandInput.ScrollToEnd();
        }), DispatcherPriority.Input);
    }

    private void EndTranscriptReviewEditing(bool resume)
    {
        if (_inputMode != PopupInputMode.TranscriptReview)
            return;
        _transcriptReviewEditing = false;
        _inputActive = false;
        // Esc / focus-out cancels the edit: restore the original transcript and
        // resume the countdown with that text.
        SetInputText(_transcriptReviewOriginalText);
        PanelTranscript.Text = _transcriptReviewOriginalText;
        PanelTranscript.Visibility = Visibility.Visible;
        CommandInput.Visibility = Visibility.Collapsed;
        if (resume)
            ResumeTranscriptReview();
    }

    private void PanelTranscript_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (_inputMode != PopupInputMode.TranscriptReview || _transcriptReviewSubmitting)
            return;
        if (!_transcriptReviewEditing)
            BeginTranscriptReviewEdit();
        e.Handled = true;
    }

    private void CommandInput_GotKeyboardFocus(object sender, KeyboardFocusChangedEventArgs e)
    {
        _hideTimer.Stop();
        _inputActive = true;
        if (_inputMode == PopupInputMode.TranscriptReview)
        {
            _transcriptReviewEditing = true;
            PauseTranscriptReview();
        }
        if (_inputMode == PopupInputMode.Inline && _replaceTranscriptOnNextKey)
            CommandInput.SelectAll();
        _replaceTranscriptOnNextKey = false;
    }

    private void CommandInput_LostKeyboardFocus(object sender, KeyboardFocusChangedEventArgs e)
    {
        _inputActive = false;
        if (_inputMode == PopupInputMode.TranscriptReview)
        {
            if (_transcriptReviewEditing)
                EndTranscriptReviewEditing(resume: true);
            return;
        }
    }

    private void CommandInput_TextChanged(object sender, TextChangedEventArgs e)
    {
        if (!_settingInputText)
            PauseTranscriptReview();
    }

    private void SetInputText(string text)
    {
        _settingInputText = true;
        CommandInput.Text = text;
        _settingInputText = false;
        CommandInput.CaretIndex = CommandInput.Text.Length;
    }

    private void CommandInput_PreviewKeyDown(object sender, KeyEventArgs e)
    {
        if (_replaceTranscriptOnNextKey &&
            Keyboard.Modifiers == ModifierKeys.None &&
            e.Key is not (Key.Enter or Key.Escape or Key.Up or Key.Down or Key.Tab))
        {
            CommandInput.SelectAll();
            _replaceTranscriptOnNextKey = false;
        }
        if (e.Key == Key.Enter)
        {
            var text = CommandInput.Text.Trim();
            if (text.Length > 0)
                SubmitTypedCommand(text);
            e.Handled = true;
        }
        else if (e.Key == Key.Escape)
        {
            if (_inputMode == PopupInputMode.TranscriptReview)
            {
                if (_transcriptReviewEditing)
                    EndTranscriptReviewEditing(resume: true);
                else
                    CancelTranscriptReview(notifyHost: true);
            }
            else
                HideInlineInput();
            e.Handled = true;
        }
        else if (e.Key == Key.Up)
        {
            NavigateHistory(-1);
            e.Handled = true;
        }
        else if (e.Key == Key.Down)
        {
            NavigateHistory(1);
            e.Handled = true;
        }
    }

    private void NavigateHistory(int direction)
    {
        if (_typedHistory.Count == 0)
            return;
        if (direction < 0)
        {
            if (_historyIndex == _typedHistory.Count)
                _historyDraft = CommandInput.Text;
            _historyIndex = Math.Max(0, _historyIndex - 1);
            CommandInput.Text = _typedHistory[_historyIndex];
        }
        else if (_historyIndex < _typedHistory.Count - 1)
        {
            _historyIndex++;
            CommandInput.Text = _typedHistory[_historyIndex];
        }
        else if (_historyIndex == _typedHistory.Count - 1)
        {
            _historyIndex = _typedHistory.Count;
            CommandInput.Text = _historyDraft;
        }
        CommandInput.CaretIndex = CommandInput.Text.Length;
    }

    private void SubmitTypedCommand(string text)
    {
        _transcriptReviewTimer.Stop();
        _transcriptReviewEndsAt = 0;
        _transcriptReviewPaused = false;
        _transcriptReviewEditing = false;
        if (_inputMode == PopupInputMode.TranscriptReview)
            _transcriptReviewSubmitting = true;
        if (_typedHistory.Count == 0 || _typedHistory[^1] != text)
            _typedHistory.Add(text);
        if (_typedHistory.Count > 100)
            _typedHistory.RemoveAt(0);
        _historyIndex = _typedHistory.Count;
        PanelTranscript.Text = text;
        var keepInlineInput = _panelExpanded && IsPointerInsideWindow();
        _inputActive = keepInlineInput && CommandInput.IsKeyboardFocusWithin;
        _inputMode = keepInlineInput ? PopupInputMode.Inline : PopupInputMode.None;
        InputHint.Visibility = Visibility.Collapsed;
        if (keepInlineInput)
        {
            PanelTranscript.Visibility = Visibility.Collapsed;
            SetInputText(text);
            _replaceTranscriptOnNextKey = true;
            CommandInput.Visibility = Visibility.Visible;
        }
        else
        {
            HideInput(clearText: false);
            PanelTranscript.Visibility = Visibility.Visible;
        }
        _userScrolledUp = false;
        TypedCommandSubmitted?.Invoke(text);
        ScheduleHideIfPointerOutside();
    }

    private void HideInlineInput()
    {
        _inputActive = false;
        _inputMode = PopupInputMode.None;
        HideInput(clearText: true);
        ScheduleHideIfPointerOutside();
    }

    private void CancelTranscriptReview(bool notifyHost)
    {
        if (_inputMode != PopupInputMode.TranscriptReview)
            return;
        var generation = _transcriptReviewGeneration;
        _transcriptReviewTimer.Stop();
        _transcriptReviewEndsAt = 0;
        _transcriptReviewPaused = false;
        _transcriptReviewSubmitting = false;
        _transcriptReviewEditing = false;
        _inputActive = false;
        _inputMode = PopupInputMode.None;
        HideInput(clearText: true);
        if (notifyHost)
            TranscriptReviewCancelled?.Invoke(generation);
        ScheduleHideIfPointerOutside();
    }

    private void CancelTranscriptReviewFromHost()
    {
        CancelTranscriptReview(notifyHost: false);
    }

    private void HideInput(bool clearText)
    {
        CommandInput.Visibility = Visibility.Collapsed;
        InputHint.Visibility = Visibility.Collapsed;
        PanelTranscript.Visibility = PanelTranscript.Text.Length == 0
            ? Visibility.Collapsed
            : Visibility.Visible;
        if (clearText)
            SetInputText("");
    }

    private void ScheduleHideIfPointerOutside()
    {
        if (IsPointerInsideWindow())
            return;
        _hideTimer.Stop();
        _hideTimer.Start();
    }

    private void ApplyReply(string text)
    {
        var follow = !_userScrolledUp;
        var priorOffset = ConversationScroll.VerticalOffset;
        PanelReply.Text = text;
        if (_panelExpanded && IsPointerInsideWindow() && _inputMode == PopupInputMode.None)
        {
            ShowInlineInput();
            SetWindowBounds(expanded: true);
        }
        else if (_panelExpanded)
        {
            SetWindowBounds(expanded: true);
        }
        Dispatcher.BeginInvoke(new Action(() =>
        {
            if (follow)
                ConversationScroll.ScrollToEnd();
            else
                ConversationScroll.ScrollToVerticalOffset(Math.Min(priorOffset, ConversationScroll.ScrollableHeight));
        }), DispatcherPriority.Loaded);
    }

    private void ConversationScroll_ScrollChanged(object sender, ScrollChangedEventArgs e)
    {
        if (Math.Abs(e.ExtentHeightChange) > 0.01)
            return;
        _userScrolledUp = e.VerticalOffset + e.ViewportHeight < e.ExtentHeight - 2;
    }

    private void StartCountdown(double seconds)
    {
        _countdownTimer.Stop();
        if (PanelStatus.Text != "Listening")
        {
            _countdownEndsAt = 0;
            _countdownDuration = 0;
            return;
        }
        _countdownDuration = Math.Max(0.1, seconds);
        _countdownEndsAt = Environment.TickCount64 / 1000.0 + _countdownDuration;
        _countdownTimer.Start();
        UpdateCountdown();
    }

    private void ClearCountdown()
    {
        _countdownTimer.Stop();
        _countdownEndsAt = 0;
        _countdownDuration = 0;
        if (PanelStatus.Text == "Listening")
            PanelDetail.Text = "";
    }

    private void UpdateCountdown()
    {
        if (_countdownEndsAt <= 0 || PanelStatus.Text != "Listening")
        {
            _countdownTimer.Stop();
            _countdownEndsAt = 0;
            return;
        }
        var remaining = Math.Max(0, _countdownEndsAt - Environment.TickCount64 / 1000.0);
        PanelDetail.Text = $"Listening for follow-up... {Math.Ceiling(remaining)}s";
        if (remaining <= 0)
        {
            _countdownEndsAt = 0;
            _countdownTimer.Stop();
        }
    }

    private static string ReadString(JsonElement root, string key) =>
        root.TryGetProperty(key, out var value) && value.ValueKind == JsonValueKind.String
            ? value.GetString() ?? ""
            : "";

    private static bool ReadBool(JsonElement root, string key) =>
        root.TryGetProperty(key, out var value) && value.ValueKind == JsonValueKind.True;

    private static long ReadInt64(JsonElement root, string key) =>
        root.TryGetProperty(key, out var value) && value.TryGetInt64(out var result)
            ? result
            : 0;

    private static double ReadDouble(JsonElement root, string key, double fallback) =>
        root.TryGetProperty(key, out var value)
        && value.ValueKind == JsonValueKind.Number
        && value.TryGetDouble(out var result)
        && double.IsFinite(result)
            ? result
            : fallback;

    private static IReadOnlyList<string> ReadStringArray(JsonElement root, string key)
    {
        if (!root.TryGetProperty(key, out var value) || value.ValueKind != JsonValueKind.Array)
            return Array.Empty<string>();
        var items = new List<string>();
        foreach (var item in value.EnumerateArray())
        {
            if (item.ValueKind == JsonValueKind.String)
                items.Add(item.GetString() ?? "");
        }
        return items;
    }

    private static Dictionary<string, double>? ReadSceneParams(JsonElement root)
    {
        if (!root.TryGetProperty("params", out var value)
            || value.ValueKind != JsonValueKind.Object)
            return null;
        var parameters = new Dictionary<string, double>();
        foreach (var property in value.EnumerateObject())
        {
            if (property.Value.ValueKind == JsonValueKind.Number
                && property.Value.TryGetDouble(out var number)
                && double.IsFinite(number))
                parameters[property.Name] = number;
        }
        return parameters.Count > 0 ? parameters : null;
    }
}
