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
    private const double OrbWindowSize = 92;
    private const double OrbGap = 10;
    private const double AutoCloseIdleSeconds = 25.0;
    private const int DefaultAnimationIntervalMs = 650;
    private const double MoodFontSize = 22.0;
    private const double BigFontSize = 14.0;
    private const double MoodContentMaxWidth = 320.0;
    private const double MoodContentMaxHeight = 210.0;
    private const double WorkAreaMargin = 16.0;
    private const double ChromeWidth = 36.0;
    private const double ChromeHeight = 58.0;
    private static readonly Brush PinnedForeground = new SolidColorBrush(Color.FromRgb(61, 220, 151));
    private static readonly Brush UnpinnedForeground = new SolidColorBrush(Color.FromRgb(170, 184, 193));
    private static readonly Brush PinnedBackground = new SolidColorBrush(Color.FromArgb(40, 61, 220, 151));

    private readonly DispatcherTimer _autoCloseTimer;
    private readonly DispatcherTimer _animationTimer;
    private IReadOnlyList<string> _animationFrames = Array.Empty<string>();
    private int _animationFrameIndex;
    private double _orbLeft;
    private double _orbTop;
    private Rect _workArea;
    private bool _isPinned;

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
        SourceInitialized += (_, _) => SetNoActivateStyle();
    }

    public bool IsPinned => _isPinned;

    public event Action<bool>? PinChanged;
    public event Action? ManualClosed;
    public event Action? Shown;
    public event Action? AutoClosed;

    public void UpdateAnchor(double orbLeft, double orbTop, Rect workArea)
    {
        _orbLeft = orbLeft;
        _orbTop = orbTop;
        _workArea = workArea;
        PositionWindow();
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
        ApplyContentLayout(big);
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentText.Text = text;
        ContentText.Visibility = Visibility.Visible;
        ContentScroll.ScrollToTop();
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
            ApplyContentLayout(false);

            var image = new BitmapImage();
            image.BeginInit();
            image.CacheOption = BitmapCacheOption.OnLoad;
            image.UriSource = new Uri(fullPath, UriKind.Absolute);
            image.EndInit();
            image.Freeze();

            StopAnimation();
            ContentText.Text = "";
            ContentText.Visibility = Visibility.Collapsed;
            ContentImage.Source = image;
            ContentImage.Visibility = Visibility.Visible;
            ContentScroll.ScrollToTop();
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

    public void HideContent()
    {
        StopAnimation();
        _autoCloseTimer.Stop();
        Hide();
    }

    // Praise auto-close: unpinned art closes itself, pinned art stays put.
    public void DismissIfUnpinned()
    {
        if (_isPinned)
            return;
        ClearContent();
    }

    public void ClearContent()
    {
        StopAnimation();
        _autoCloseTimer.Stop();
        var wasPinned = _isPinned;
        _isPinned = false;
        UpdatePinVisual();
        ContentText.Text = "";
        ContentText.Visibility = Visibility.Collapsed;
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentScroll.ScrollToTop();
        Hide();
        if (wasPinned)
            PinChanged?.Invoke(false);
    }

    private void SetPinned(bool pinned)
    {
        if (_isPinned == pinned)
            return;
        _isPinned = pinned;
        // Pin changes freeze the animation; new content restarts it later.
        StopAnimation();
        UpdatePinVisual();
        if (_isPinned)
            _autoCloseTimer.Stop();
        else if (IsVisible)
            RestartAutoCloseTimer();
        PinChanged?.Invoke(pinned);
    }

    private void ApplyContentLayout(bool big)
    {
        var work = _workArea.Width > 0 && _workArea.Height > 0
            ? _workArea
            : SystemParameters.WorkArea;
        var maxWindowWidth = Math.Max(120.0, work.Width - WorkAreaMargin * 2);
        var maxWindowHeight = Math.Max(120.0, work.Height - WorkAreaMargin * 2);
        MaxWidth = maxWindowWidth;
        MaxHeight = maxWindowHeight;
        ContentText.FontSize = big ? BigFontSize : MoodFontSize;
        if (big)
        {
            ContentScroll.MaxWidth = Math.Max(160.0, maxWindowWidth - ChromeWidth);
            ContentScroll.MaxHeight = Math.Max(120.0, maxWindowHeight - ChromeHeight);
        }
        else
        {
            ContentScroll.MaxWidth = MoodContentMaxWidth;
            ContentScroll.MaxHeight = MoodContentMaxHeight;
        }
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
        if (_workArea.Width <= 0 || _workArea.Height <= 0)
            return;

        UpdateLayout();
        var width = ActualWidth > 1 ? ActualWidth : Math.Max(1, DesiredSize.Width);
        var height = ActualHeight > 1 ? ActualHeight : Math.Max(1, DesiredSize.Height);
        width = Math.Min(width, Math.Max(1, _workArea.Width));
        height = Math.Min(height, Math.Max(1, _workArea.Height));

        Left = Clamp(
            _orbLeft + (OrbWindowSize - width) / 2,
            _workArea.Left,
            _workArea.Right - width);

        var above = _orbTop - OrbGap - height;
        var top = above >= _workArea.Top
            ? above
            : _orbTop + OrbWindowSize + OrbGap;
        Top = Clamp(top, _workArea.Top, _workArea.Bottom - height);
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
