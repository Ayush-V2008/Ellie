using System.Windows;
using System.Windows.Threading;
using WpfApplication = System.Windows.Application;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Threading;

namespace EllieGUI;

public partial class App : WpfApplication
{
    private const string GuiMutexName = @"Local\EllieGuiSingleInstance";
    private const uint WmCommand = 0x0111;
    private const int FocusHudCommand = 1004;
    private const int ShowRestore = 9;
    private Mutex? _guiMutex;
    private bool _ownsGuiMutex;

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindowW(string? className, string? windowName);

    [DllImport("user32.dll")]
    private static extern bool ShowWindow(IntPtr window, int command);

    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr window);

    [DllImport("user32.dll")]
    private static extern bool PostMessageW(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        // The Python host speaks UTF-8 JSON over redirected stdin/stdout. Wrap
        // the pipes directly instead of touching Console.InputEncoding, which
        // can throw when the GUI process has no console handle attached.
        ConfigureUtf8Console();
        if (e.Args.Any(arg => string.Equals(arg, "--popup-overlay", StringComparison.OrdinalIgnoreCase)))
        {
            var popup = new OrbPopupWindow();
            MainWindow = popup;
            popup.CloseRequested += () => WritePopupEvent(new { @event = "close" });
            popup.InputOpened += () => WritePopupEvent(new { @event = "input_open" });
            popup.TypedCommandSubmitted += text =>
                WritePopupEvent(new { @event = "typed_command", text });
            popup.TranscriptReviewCancelled += generation =>
                WritePopupEvent(new { @event = "transcript_review_cancelled", generation });
            popup.ContentPinChanged += pinned =>
                WritePopupEvent(new { @event = "content_pin", pinned });
            popup.ContentManualClosed += () =>
                WritePopupEvent(new { @event = "content_closed" });
            popup.ContentShown += () =>
                WritePopupEvent(new { @event = "content_shown" });
            popup.ContentAutoClosed += () =>
                WritePopupEvent(new { @event = "content_closed" });
            popup.Show();
            popup.Hide();
            _ = Task.Run(() => ReadPopupCommands(popup));
            return;
        }

        _guiMutex = new Mutex(true, GuiMutexName, out _ownsGuiMutex);
        if (!_ownsGuiMutex)
        {
            ActivateExistingInstance();
            Shutdown();
            return;
        }

        var startEllie = e.Args.Any(arg => string.Equals(arg, "--start-ellie", StringComparison.OrdinalIgnoreCase));
        var window = new MainWindow(startEllie);
        MainWindow = window;
        window.Show();
    }

    private static void ConfigureUtf8Console()
    {
        var utf8 = new System.Text.UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
        Console.SetIn(new System.IO.StreamReader(
            Console.OpenStandardInput(), utf8, detectEncodingFromByteOrderMarks: false));
        Console.SetOut(new System.IO.StreamWriter(Console.OpenStandardOutput(), utf8)
        {
            AutoFlush = true
        });
        Console.SetError(new System.IO.StreamWriter(Console.OpenStandardError(), utf8)
        {
            AutoFlush = true
        });
    }

    protected override void OnExit(ExitEventArgs e)
    {
        if (_ownsGuiMutex)
            _guiMutex?.ReleaseMutex();
        _guiMutex?.Dispose();
        base.OnExit(e);
    }

    private static void ActivateExistingInstance()
    {
        IntPtr mainWindow = IntPtr.Zero;
        for (var attempt = 0; attempt < 20 && mainWindow == IntPtr.Zero; attempt++)
        {
            mainWindow = FindWindowW(null, "Ellie");
            if (mainWindow == IntPtr.Zero)
                Thread.Sleep(100);
        }

        if (mainWindow != IntPtr.Zero)
        {
            ShowWindow(mainWindow, ShowRestore);
            SetForegroundWindow(mainWindow);
        }

        var trayWindow = FindWindowW("EllieTrayWindowClass", "Ellie Tray");
        if (trayWindow != IntPtr.Zero)
            PostMessageW(trayWindow, WmCommand, (IntPtr)FocusHudCommand, IntPtr.Zero);
    }

    private static void ReadPopupCommands(OrbPopupWindow popup)
    {
        string? json;
        while ((json = Console.In.ReadLine()) is not null)
        {
            var command = json;
            popup.Dispatcher.BeginInvoke(new Action(() =>
            {
                try
                {
                    popup.HandleCommand(command);
                }
                catch (System.Text.Json.JsonException ex)
                {
                    Console.Error.WriteLine($"Invalid popup command: {ex.Message}");
                    Console.Error.Flush();
                }
            }));
        }
        popup.Dispatcher.BeginInvoke(new Action(popup.CloseFromHost));
    }

    private static void WritePopupEvent<T>(T payload)
    {
        Console.Out.WriteLine(JsonSerializer.Serialize(payload));
        Console.Out.Flush();
    }
}
