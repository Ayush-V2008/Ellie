using System.IO;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;

namespace EllieGUI;

public partial class ContentWindow : Window
{
    private const int GwlExStyle = -20;
    private const long WsExNoActivate = 0x08000000;
    private const double AutoCloseIdleSeconds = 25.0;
    private const int DefaultAnimationIntervalMs = 650;
    private const int ParticleDissolveMs = 600;
    private const double MoodFontSize = 22.0;
    private const double BigFontSize = 14.0;
    private const double MaxContentWidth = 314.0;
    private const double MaxContentHeight = 341.0;
    private const double MinContentHeight = 260.0;
    private const double MaxWindowHeight = 420.0;
    private const double MinTextFontSize = 6.0;
    private const double AsciiMinFontSize = 6.0;
    private const double AsciiBaseFontSize = 14.0;
    private const double AsciiMaxFontSize = 20.0;
    private const double MinFps = 0.5;
    private const double MaxFps = 12.0;
    private static readonly Brush PinnedForeground = new SolidColorBrush(Color.FromRgb(61, 220, 151));
    private static readonly Brush UnpinnedForeground = new SolidColorBrush(Color.FromRgb(170, 184, 193));
    private static readonly Brush PinnedBackground = new SolidColorBrush(Color.FromArgb(40, 61, 220, 151));

    private enum ContentMode
    {
        None,
        Text,
        Image,
        Face,
        Scene
    }

    private readonly DispatcherTimer _autoCloseTimer;
    private readonly DispatcherTimer _animationTimer;
    private readonly DispatcherTimer _particleDismissTimer;
    private IReadOnlyList<string> _animationFrames = Array.Empty<string>();
    private int _animationFrameIndex;
    private double _orbLeft;
    private double _orbTop;
    private Rect _workArea;
    private Rect _chatPanelBounds = Rect.Empty;
    private PopupPanelSide _panelSide = PopupPanelSide.Right;
    private ContentMode _contentMode = ContentMode.None;
    private Action? _afterParticleHidden;
    private bool _isPinned;
    private bool _positioning;
    private bool _maxHeightClamped;

    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW", SetLastError = true)]
    private static extern IntPtr GetWindowLongPtr(IntPtr window, int index);

    [DllImport("user32.dll", EntryPoint = "SetWindowLongPtrW", SetLastError = true)]
    private static extern IntPtr SetWindowLongPtr(IntPtr window, int index, IntPtr value);

    public ContentWindow()
    {
        InitializeComponent();
        _autoCloseTimer = new DispatcherTimer
        {
            Interval = TimeSpan.FromSeconds(AutoCloseIdleSeconds)
        };
        _autoCloseTimer.Tick += AutoCloseTimer_Tick;
        _animationTimer = new DispatcherTimer
        {
            Interval = TimeSpan.FromMilliseconds(DefaultAnimationIntervalMs)
        };
        _animationTimer.Tick += AnimationTimer_Tick;
        _particleDismissTimer = new DispatcherTimer
        {
            Interval = TimeSpan.FromMilliseconds(ParticleDissolveMs)
        };
        _particleDismissTimer.Tick += ParticleDismissTimer_Tick;
        SizeChanged += (_, _) => PositionWindow();
        IsVisibleChanged += (_, _) =>
        {
            if (!IsVisible)
                StopAnimation();
        };
        SourceInitialized += (_, _) => SetNoActivateStyle();
    }

    public bool IsPinned => _isPinned;

    public event Action<bool>? PinChanged;
    public event Action? ManualClosed;
    public event Action? Shown;
    public event Action? AutoClosed;

    public void UpdateAnchor(double orbLeft, double orbTop, Rect workArea)
        => UpdateAnchor(orbLeft, orbTop, workArea, PopupPanelSide.Right, Rect.Empty);

    internal void UpdateAnchor(
        double orbLeft,
        double orbTop,
        Rect workArea,
        PopupPanelSide panelSide)
        => UpdateAnchor(orbLeft, orbTop, workArea, panelSide, Rect.Empty);

    internal void UpdateAnchor(
        double orbLeft,
        double orbTop,
        Rect workArea,
        PopupPanelSide panelSide,
        Rect chatPanelBounds)
    {
        _orbLeft = orbLeft;
        _orbTop = orbTop;
        _workArea = workArea;
        _panelSide = panelSide;
        _chatPanelBounds = chatPanelBounds;
        PositionWindow();
    }

    internal void SetChatPanelBounds(Rect chatPanelBounds)
    {
        if (_chatPanelBounds == chatPanelBounds)
            return;
        _chatPanelBounds = chatPanelBounds;
        PositionWindow();
    }

    public void ShowAsciiFrames(string title, IReadOnlyList<string> frames, double fps)
    {
        if (_isPinned)
            return;
        if (frames is null || frames.Count == 0)
            return;
        ResetParticleForContentSwitch();
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentText.Visibility = Visibility.Visible;
        ApplyAsciiLayout(frames);
        ContentText.Text = frames[0];
        _contentMode = ContentMode.Text;
        ShowWithoutActivation();
        var clampedFps = Math.Clamp(fps, MinFps, MaxFps);
        StartAnimation(frames, (int)Math.Round(1000.0 / clampedFps));
        RestartAutoCloseTimer();
        Shown?.Invoke();
    }

    public void ShowText(
        string text,
        IReadOnlyList<string>? frames = null,
        int intervalMs = 0,
        bool big = false)
    {
        // Pinned content is never replaced by newer art.
        if (_isPinned)
            return;
        ResetParticleForContentSwitch();
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentText.Text = text;
        ContentText.Visibility = Visibility.Visible;
        ApplyTextLayout(big);
        _contentMode = ContentMode.Text;
        ShowWithoutActivation();
        StartAnimation(frames, intervalMs);
        RestartAutoCloseTimer();
        Shown?.Invoke();
    }

    public void ShowImage(string path)
    {
        if (_isPinned)
            return;
        try
        {
            var fullPath = Path.GetFullPath(path);
            if (!File.Exists(fullPath))
                throw new FileNotFoundException("Content image was not found.", fullPath);
            var image = new BitmapImage();
            image.BeginInit();
            image.CacheOption = BitmapCacheOption.OnLoad;
            image.UriSource = new Uri(fullPath, UriKind.Absolute);
            image.EndInit();
            image.Freeze();

            ResetParticleForContentSwitch();
            StopAnimation();
            ContentText.Text = "";
            ContentText.Visibility = Visibility.Collapsed;
            ContentImage.Source = image;
            ContentImage.Visibility = Visibility.Visible;
            ApplyImageLayout(image);
            _contentMode = ContentMode.Image;
            ShowWithoutActivation();
            RestartAutoCloseTimer();
            Shown?.Invoke();
        }
        catch (Exception ex) when (
            ex is IOException or ArgumentException or NotSupportedException or FormatException)
        {
            Console.Error.WriteLine($"Could not show Ellie content image '{path}': {ex.Message}");
        }
    }

    public void ShowFace()
    {
        if (_isPinned)
            return;
        if (!ParticleFace.HasPoints)
        {
            // Fallback is intentionally silent on-screen; the control logged why.
            return;
        }

        StopAnimation();
        _particleDismissTimer.Stop();
        _afterParticleHidden = null;
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentText.Text = "";
        ContentText.Visibility = Visibility.Collapsed;
        SceneView.SetPinned(false);
        SceneView.CollapseImmediately();
        ParticleFace.SetPinned(false);
        ParticleFace.CollapseImmediately();
        ApplyFaceLayout();
        ParticleFace.Visibility = Visibility.Visible;
        _contentMode = ContentMode.Face;
        ShowWithoutActivation();
        ParticleFace.ShowFace();
        RestartAutoCloseTimer();
        Shown?.Invoke();
    }

    public void HideFace()
    {
        if (_isPinned || _contentMode != ContentMode.Face)
            return;
        StopAnimation();
        BeginParticleHide(null);
    }

    public void ShowScene(string sceneName, IReadOnlyDictionary<string, double>? parameters = null)
    {
        if (_isPinned)
            return;
        if (!ProceduralSceneRegistry.IsKnown(sceneName))
            return;
        StopAnimation();
        _particleDismissTimer.Stop();
        _afterParticleHidden = null;
        ResetParticleForContentSwitch();
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentText.Text = "";
        ContentText.Visibility = Visibility.Collapsed;
        ApplySceneLayout();
        SceneView.Visibility = Visibility.Visible;
        _contentMode = ContentMode.Scene;
        ShowWithoutActivation();
        if (!SceneView.ShowScene(sceneName, parameters))
        {
            ClearContent();
            return;
        }
        RestartAutoCloseTimer();
        Shown?.Invoke();
    }

    public void HideScene()
    {
        if (_isPinned || _contentMode != ContentMode.Scene)
            return;
        StopAnimation();
        BeginSceneHide(null);
    }

    public void HideContent()
    {
        if (_contentMode == ContentMode.Face)
        {
            HideFace();
            return;
        }
        if (_contentMode == ContentMode.Scene)
        {
            HideScene();
            return;
        }
        StopAnimation();
        _autoCloseTimer.Stop();
        Hide();
    }

    // Praise auto-close: unpinned art closes itself, pinned art stays put.
    public void DismissIfUnpinned()
    {
        if (_isPinned)
            return;
        if (_contentMode == ContentMode.Face)
        {
            BeginParticleHide(null);
            return;
        }
        if (_contentMode == ContentMode.Scene)
        {
            BeginSceneHide(null);
            return;
        }
        ClearContent();
    }

    public void ClearContent()
    {
        StopAnimation();
        _autoCloseTimer.Stop();
        _particleDismissTimer.Stop();
        _afterParticleHidden = null;
        var wasPinned = _isPinned;
        _isPinned = false;
        UpdatePinVisual();
        ParticleFace.SetPinned(false);
        ParticleFace.CollapseImmediately();
        SceneView.SetPinned(false);
        SceneView.CollapseImmediately();
        _contentMode = ContentMode.None;
        ContentText.Text = "";
        ContentText.Visibility = Visibility.Collapsed;
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentImage.Width = double.NaN;
        ContentImage.Height = double.NaN;
        Hide();
        if (wasPinned)
            PinChanged?.Invoke(false);
    }

    private void SetPinned(bool pinned)
    {
        if (_isPinned == pinned)
            return;
        _isPinned = pinned;
        // Pin changes freeze text/image animation; new content restarts it later.
        StopAnimation();
        ParticleFace.SetPinned(pinned);
        SceneView.SetPinned(pinned);
        UpdatePinVisual();
        if (_isPinned)
        {
            _autoCloseTimer.Stop();
            _particleDismissTimer.Stop();
            _afterParticleHidden = null;
        }
        else if (IsVisible)
        {
            RestartAutoCloseTimer();
        }
        PinChanged?.Invoke(pinned);
    }

    private void ResetParticleForContentSwitch()
    {
        _particleDismissTimer.Stop();
        _afterParticleHidden = null;
        ParticleFace.SetPinned(false);
        ParticleFace.CollapseImmediately();
        SceneView.SetPinned(false);
        SceneView.CollapseImmediately();
    }

    private void BeginParticleHide(Action? afterHidden)
    {
        if (_isPinned)
            return;
        _afterParticleHidden = afterHidden;
        ParticleFace.HideFace();
        _particleDismissTimer.Stop();
        _particleDismissTimer.Start();
    }

    private void BeginSceneHide(Action? afterHidden)
    {
        if (_isPinned)
            return;
        _afterParticleHidden = afterHidden;
        SceneView.HideScene();
        _particleDismissTimer.Stop();
        _particleDismissTimer.Start();
    }

    private void ParticleDismissTimer_Tick(object? sender, EventArgs e)
    {
        _particleDismissTimer.Stop();
        if (_isPinned)
        {
            _afterParticleHidden = null;
            return;
        }
        ParticleFace.CollapseImmediately();
        SceneView.CollapseImmediately();
        if (_contentMode is ContentMode.Face or ContentMode.Scene)
            _contentMode = ContentMode.None;
        _autoCloseTimer.Stop();
        Hide();
        var callback = _afterParticleHidden;
        _afterParticleHidden = null;
        callback?.Invoke();
    }

    private void ApplyTextLayout(bool big)
    {
        ContentText.FontSize = big ? BigFontSize : MoodFontSize;
        ContentText.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
        var size = ContentText.DesiredSize;
        for (var attempt = 0; attempt < 4; attempt++)
        {
            if (size.Width <= MaxContentWidth + 0.5 && size.Height <= MaxContentHeight + 0.5)
                break;
            var scale = Math.Min(
                MaxContentWidth / Math.Max(1, size.Width),
                MaxContentHeight / Math.Max(1, size.Height));
            scale = Math.Min(scale, 0.995);
            ContentText.FontSize = Math.Max(MinTextFontSize, ContentText.FontSize * scale);
            ContentText.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
            size = ContentText.DesiredSize;
        }
    }

    private void ApplyAsciiLayout(IReadOnlyList<string> frames)
    {
        ContentText.FontFamily = new FontFamily("Consolas");
        ContentText.TextWrapping = TextWrapping.NoWrap;

        (double Width, double Height) MeasureAll(double fontSize)
        {
            ContentText.FontSize = fontSize;
            double maxWidth = 0;
            double maxHeight = 0;
            foreach (var frame in frames)
            {
                ContentText.Text = frame;
                ContentText.Measure(new Size(double.PositiveInfinity, double.PositiveInfinity));
                maxWidth = Math.Max(maxWidth, ContentText.DesiredSize.Width);
                maxHeight = Math.Max(maxHeight, ContentText.DesiredSize.Height);
            }
            return (maxWidth, maxHeight);
        }

        var (baseWidth, baseHeight) = MeasureAll(AsciiBaseFontSize);
        if (baseWidth <= 0 || baseHeight <= 0)
            return;
        var fitScale = Math.Min(
            MaxContentWidth / Math.Max(1, baseWidth),
            MaxContentHeight / Math.Max(1, baseHeight));
        var fontSize = Math.Clamp(
            AsciiBaseFontSize * fitScale,
            AsciiMinFontSize,
            AsciiMaxFontSize);
        for (var attempt = 0; attempt < 5; attempt++)
        {
            var (width, height) = MeasureAll(fontSize);
            if (width <= MaxContentWidth + 0.5 && height <= MaxContentHeight + 0.5)
                break;
            var scale = Math.Min(
                MaxContentWidth / Math.Max(1, width),
                MaxContentHeight / Math.Max(1, height));
            scale = Math.Min(scale, 0.995);
            var next = Math.Max(AsciiMinFontSize, fontSize * scale);
            if (Math.Abs(next - fontSize) < 0.01)
                break;
            fontSize = next;
        }
        ContentText.FontSize = fontSize;
    }

    private void ApplyImageLayout(BitmapImage image)
    {
        if (image.PixelWidth <= 0 || image.PixelHeight <= 0)
            return;
        var scale = Math.Min(
            1.0,
            Math.Min(
                MaxContentWidth / image.PixelWidth,
                MaxContentHeight / image.PixelHeight));
        ContentImage.Width = image.PixelWidth * scale;
        ContentImage.Height = image.PixelHeight * scale;
    }

    private void ApplyFaceLayout()
    {
        var aspect = ParticleFace.AspectRatio;
        if (!double.IsFinite(aspect) || aspect <= 0)
            aspect = 0.8;
        var width = Math.Min(MaxContentWidth, MaxContentHeight * aspect);
        var height = width / aspect;
        ParticleFace.Width = width;
        ParticleFace.Height = height;
    }

    private void ApplySceneLayout()
    {
        const double aspect = 0.8;
        var width = Math.Min(MaxContentWidth, MaxContentHeight * aspect);
        var height = width / aspect;
        SceneView.Width = width;
        SceneView.Height = height;
    }

    private void RestartAutoCloseTimer()
    {
        _autoCloseTimer.Stop();
        if (_isPinned)
            return;
        _autoCloseTimer.Interval = TimeSpan.FromSeconds(AutoCloseIdleSeconds);
        _autoCloseTimer.Start();
    }

    private void AutoCloseTimer_Tick(object? sender, EventArgs e)
    {
        _autoCloseTimer.Stop();
        // Pinned content never auto-closes.
        if (_isPinned || !IsVisible)
            return;
        if (_contentMode == ContentMode.Face)
        {
            BeginParticleHide(() => AutoClosed?.Invoke());
            return;
        }
        if (_contentMode == ContentMode.Scene)
        {
            BeginSceneHide(() => AutoClosed?.Invoke());
            return;
        }
        ClearContent();
        AutoClosed?.Invoke();
    }

    private void StartAnimation(IReadOnlyList<string>? frames, int intervalMs)
    {
        StopAnimation();
        if (frames is null || frames.Count < 2)
            return;
        _animationFrames = frames;
        _animationFrameIndex = 0;
        _animationTimer.Interval = TimeSpan.FromMilliseconds(
            intervalMs > 0 ? intervalMs : DefaultAnimationIntervalMs);
        _animationTimer.Start();
    }

    private void StopAnimation()
    {
        _animationTimer.Stop();
        _animationFrames = Array.Empty<string>();
        _animationFrameIndex = 0;
    }

    private void AnimationTimer_Tick(object? sender, EventArgs e)
    {
        if (_isPinned || !IsVisible || _animationFrames.Count < 2)
        {
            StopAnimation();
            return;
        }
        _animationFrameIndex = (_animationFrameIndex + 1) % _animationFrames.Count;
        ContentText.Text = _animationFrames[_animationFrameIndex];
    }

    private void UpdatePinVisual()
    {
        PinButton.Content = _isPinned ? "PINNED" : "PIN";
        PinButton.Foreground = _isPinned ? PinnedForeground : UnpinnedForeground;
        PinButton.Background = _isPinned ? PinnedBackground : Brushes.Transparent;
    }

    private void ShowWithoutActivation()
    {
        UpdateLayout();
        if (!IsVisible)
            Show();
        UpdateLayout();
        PositionWindow();
        Topmost = true;
    }

    private void PositionWindow()
    {
        if (_positioning || _workArea.Width <= 0 || _workArea.Height <= 0)
            return;
        _positioning = true;
        try
        {
            // Stacking may clamp the window height; restore the natural height
            // before measuring content so chat open/close never sticks.
            if (_maxHeightClamped)
            {
                MaxHeight = MaxWindowHeight;
                MinHeight = MinContentHeight;
                _maxHeightClamped = false;
            }
            UpdateLayout();
            var width = ActualWidth > 1 ? ActualWidth : Math.Max(MinWidth, DesiredSize.Width);
            var height = ActualHeight > 1 ? ActualHeight : Math.Max(MinHeight, DesiredSize.Height);
            width = Math.Clamp(width, MinWidth, MaxWidth);
            height = Math.Clamp(height, MinHeight, MaxHeight);

            var placement = ContentLayout.Place(
                _workArea,
                _orbLeft,
                _orbTop,
                _panelSide,
                _chatPanelBounds,
                width,
                height);

            if (placement.HeightClamped && placement.Bounds.Height + 0.5 < height)
            {
                var targetHeight = Math.Max(1, placement.Bounds.Height);
                if (targetHeight < MinContentHeight)
                    MinHeight = targetHeight;
                MaxHeight = targetHeight;
                _maxHeightClamped = true;
                UpdateLayout();
            }

            Left = placement.Bounds.Left;
            Top = placement.Bounds.Top;
        }
        finally
        {
            _positioning = false;
        }
    }

    private void SetNoActivateStyle()
    {
        var handle = new WindowInteropHelper(this).Handle;
        var style = GetWindowLongPtr(handle, GwlExStyle);
        var result = SetWindowLongPtr(
            handle,
            GwlExStyle,
            new IntPtr(style.ToInt64() | WsExNoActivate));
        if (result == IntPtr.Zero && Marshal.GetLastWin32Error() != 0)
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
    }

    private void PinButton_Click(object sender, RoutedEventArgs e)
    {
        SetPinned(!_isPinned);
    }

    private void CloseButton_Click(object sender, RoutedEventArgs e)
    {
        // Manual close always dismisses and clears the pin.
        ClearContent();
        ManualClosed?.Invoke();
    }

    private static double Clamp(double value, double minimum, double maximum)
        => Math.Clamp(value, minimum, Math.Max(minimum, maximum));
}
