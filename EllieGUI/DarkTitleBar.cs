using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Interop;

namespace EllieGUI;

/// <summary>
/// Applies the DWM immersive dark-mode title bar to a WPF window and reapplies
/// it whenever the window is shown or its state changes (restore/maximize).
/// </summary>
internal static class DarkTitleBar
{
    private const int DwmwaUseImmersiveDarkMode = 20;
    private const int DwmwaUseImmersiveDarkModeBefore20H1 = 19;
    private const int DwmwaCaptionColor = 35;
    private const int DwmwaTextColor = 36;
    private const int CaptionColorRef = 0x0015110B; // #0B1115
    private const int TextColorRef = 0x00EDF0E8; // #E8F0ED

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(
        IntPtr hwnd, int attribute, ref int value, int valueSize);

    /// <summary>
    /// Hooks the window lifecycle so dark mode is applied once the HWND exists
    /// and re-applied on every show/restore.
    /// </summary>
    public static void Attach(Window window)
    {
        ArgumentNullException.ThrowIfNull(window);
        window.SourceInitialized += (_, _) => Apply(window);
        window.Loaded += (_, _) => Apply(window);
        window.StateChanged += (_, _) => Apply(window);
        window.IsVisibleChanged += (_, _) =>
        {
            if (window.IsVisible)
                Apply(window);
        };
        if (window.IsVisible)
            Apply(window);
    }

    /// <summary>Applies dark mode to the window if its handle already exists.</summary>
    public static bool Apply(Window window)
    {
        ArgumentNullException.ThrowIfNull(window);
        var hwnd = new WindowInteropHelper(window).Handle;
        return hwnd != IntPtr.Zero && Apply(hwnd);
    }

    /// <summary>Applies dark mode to an existing window handle.</summary>
    public static bool Apply(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero)
            return false;

        var enabled = 1;
        var result = DwmSetWindowAttribute(
            hwnd, DwmwaUseImmersiveDarkMode, ref enabled, sizeof(int));
        if (result != 0)
        {
            enabled = 1;
            result = DwmSetWindowAttribute(
                hwnd, DwmwaUseImmersiveDarkModeBefore20H1, ref enabled, sizeof(int));
        }

        // Best-effort caption colours for Windows 11 builds that support them.
        var caption = CaptionColorRef;
        _ = DwmSetWindowAttribute(hwnd, DwmwaCaptionColor, ref caption, sizeof(int));
        var text = TextColorRef;
        _ = DwmSetWindowAttribute(hwnd, DwmwaTextColor, ref text, sizeof(int));

        return result == 0;
    }
}
