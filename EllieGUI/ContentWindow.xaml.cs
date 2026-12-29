using System.IO;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Media.Imaging;

namespace EllieGUI;

public partial class ContentWindow : Window
{
    private const int GwlExStyle = -20;
    private const long WsExNoActivate = 0x08000000;
    private const double DefaultWidth = 380;
    private const double DefaultHeight = 260;
    private const double OrbWindowSize = 92;
    private const double OrbGap = 12;

    private double _orbLeft;
    private double _orbTop;
    private Rect _workArea;

    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW", SetLastError = true)]
    private static extern IntPtr GetWindowLongPtr(IntPtr window, int index);

    [DllImport("user32.dll", EntryPoint = "SetWindowLongPtrW", SetLastError = true)]
    private static extern IntPtr SetWindowLongPtr(IntPtr window, int index, IntPtr value);

    public ContentWindow()
    {
        InitializeComponent();
        SourceInitialized += (_, _) => SetNoActivateStyle();
    }

    public void UpdateAnchor(double orbLeft, double orbTop, Rect workArea)
    {
        _orbLeft = orbLeft;
        _orbTop = orbTop;
        _workArea = workArea;
        Width = Math.Min(DefaultWidth, Math.Max(1, workArea.Width));
        Height = Math.Min(DefaultHeight, Math.Max(1, workArea.Height));

        Left = Clamp(
            orbLeft + (OrbWindowSize - Width) / 2,
            workArea.Left,
            workArea.Right - Width);
        Top = Clamp(
            orbTop - OrbGap - Height,
            workArea.Top,
            workArea.Bottom - Height);
    }

    public void ShowText(string text)
    {
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentText.Text = text;
        ContentText.Visibility = Visibility.Visible;
        ContentScroll.ScrollToTop();
        ShowWithoutActivation();
    }

    public void ShowImage(string path)
    {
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

            ContentText.Text = "";
            ContentText.Visibility = Visibility.Collapsed;
            ContentImage.Source = image;
            ContentImage.Visibility = Visibility.Visible;
            ContentScroll.ScrollToTop();
            ShowWithoutActivation();
        }
        catch (Exception ex) when (
            ex is IOException or ArgumentException or NotSupportedException or FormatException)
        {
            Console.Error.WriteLine($"Could not show Ellie content image '{path}': {ex.Message}");
        }
    }

    public void HideContent()
    {
        Hide();
    }

    public void ClearContent()
    {
        ContentText.Text = "";
        ContentText.Visibility = Visibility.Collapsed;
        ContentImage.Source = null;
        ContentImage.Visibility = Visibility.Collapsed;
        ContentScroll.ScrollToTop();
        Hide();
    }

    private void ShowWithoutActivation()
    {
        UpdateAnchor(_orbLeft, _orbTop, _workArea);
        if (!IsVisible)
            Show();
        Topmost = true;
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

    private void CloseButton_Click(object sender, RoutedEventArgs e)
    {
        HideContent();
    }

    private static double Clamp(double value, double minimum, double maximum)
        => Math.Clamp(value, minimum, Math.Max(minimum, maximum));
}
