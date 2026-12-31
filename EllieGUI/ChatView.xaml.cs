using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Threading;

namespace EllieGUI;

public partial class ChatView : UserControl
{
    private sealed class ChatItem(
        string role,
        string text,
        DateTimeOffset timestamp,
        bool system = false,
        bool pending = false,
        bool typing = false)
    {
        public string Role { get; set; } = role;
        public string Text { get; set; } = text;
        public DateTimeOffset Timestamp { get; set; } = timestamp;
        public bool IsSystem { get; } = system;
        public bool IsPending { get; set; } = pending;
        public bool IsTyping { get; } = typing;
        public string Source { get; set; } = "";
    }

    private readonly DispatcherTimer _pollTimer = new() { Interval = TimeSpan.FromMilliseconds(500) };
    private readonly List<ChatItem> _items = [];
    private readonly List<string> _pendingSystemEvents = [];
    private readonly ChatLogEventParser _logParser = new();
    private ChatHistoryStore? _history;
    private FileStream? _logStream;
    private StreamReader? _logReader;
    private long _logOffset;
    private bool _initialized;
    private bool _stickToBottom = true;
    private string? _lastUserText;

    public string? HistoryFilePath { get; set; }
    public string? LogFilePath { get; set; }
    public Func<string, bool>? SubmitCommand { get; set; }

    public ChatView()
    {
        InitializeComponent();
        _pollTimer.Tick += PollTimer_Tick;
        Unloaded += (_, _) =>
        {
            _pollTimer.Stop();
            CloseLogReader();
        };
    }

    public void SetStatus(string status)
    {
        var (label, color) = status switch
        {
            "Listening" => ("LISTENING", Color.FromRgb(99, 216, 255)),
            "Thinking" => ("THINKING", Color.FromRgb(244, 189, 88)),
            "Speaking" => ("SPEAKING", Color.FromRgb(68, 224, 184)),
            "Paused" => ("PAUSED", Color.FromRgb(244, 189, 88)),
            "Error" => ("ERROR", Color.FromRgb(255, 93, 93)),
            _ => ("OFFLINE", Color.FromRgb(104, 115, 111))
        };
        ChatStatus.Text = label;
        ChatStatus.Foreground = new SolidColorBrush(color);
    }

    private void ChatView_IsVisibleChanged(object sender, DependencyPropertyChangedEventArgs e)
    {
        if (IsVisible)
        {
            if (!_initialized)
                LoadToday();
            _pollTimer.Start();
        }
        else
        {
            _pollTimer.Stop();
        }
    }

    private void LoadToday()
    {
        _initialized = true;
        if (HistoryFilePath is null)
            return;

        _history = new ChatHistoryStore(HistoryFilePath);
        try
        {
            string? lastUserText = null;
            foreach (var entry in _history.LoadInitial()
                         .Where(entry => entry.Timestamp.ToLocalTime().Date == DateTime.Today))
            {
                if (entry.Role == "you")
                {
                    lastUserText = entry.Text;
                    AddHistoryMessage(entry);
                    continue;
                }

                var actionEvent = ChatLogEventParser.ParseAppAction(lastUserText ?? "", entry.Text);
                if (actionEvent is not null)
                    AddSystemEvent(actionEvent, entry.Timestamp);
                AddHistoryMessage(entry);
                lastUserText = null;
            }
            RenderMessages(scrollToBottom: true);
        }
        catch (IOException ex)
        {
            AddSystemEvent($"Chat history unavailable · {ex.Message}", DateTimeOffset.Now);
            RenderMessages(scrollToBottom: true);
        }
        catch (UnauthorizedAccessException ex)
        {
            AddSystemEvent($"Chat history unavailable · {ex.Message}", DateTimeOffset.Now);
            RenderMessages(scrollToBottom: true);
        }

        OpenLogReader();
    }

    private void OpenLogReader()
    {
        if (LogFilePath is null || !File.Exists(LogFilePath))
            return;
        try
        {
            _logOffset = new FileInfo(LogFilePath).Length;
            _logStream = new FileStream(
                LogFilePath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            _logStream.Seek(_logOffset, SeekOrigin.Begin);
            _logReader = new StreamReader(_logStream, leaveOpen: true);
        }
        catch (IOException ex)
        {
            AddSystemEvent($"System events unavailable · {ex.Message}", DateTimeOffset.Now);
            CloseLogReader();
        }
        catch (UnauthorizedAccessException ex)
        {
            AddSystemEvent($"System events unavailable · {ex.Message}", DateTimeOffset.Now);
            CloseLogReader();
        }
    }

    private void PollTimer_Tick(object? sender, EventArgs e)
    {
        var changed = ReadLogEvents();
        changed |= ReadHistoryEntries();
        foreach (var message in _pendingSystemEvents)
            AddSystemEvent(message, DateTimeOffset.Now);
        changed |= _pendingSystemEvents.Count > 0;
        _pendingSystemEvents.Clear();

        if (changed)
            RenderMessages();
    }

    private bool ReadLogEvents()
    {
        if (_logReader is null || _logStream is null)
        {
            OpenLogReader();
            if (_logReader is null || _logStream is null)
                return _pendingSystemEvents.Count > 0;
        }
        if (LogFilePath is null)
            return false;

        try
        {
            var currentLength = new FileInfo(LogFilePath).Length;
            if (currentLength < _logOffset)
            {
                CloseLogReader();
                OpenLogReader();
                return false;
            }

            var changed = false;
            string? line;
            while ((line = _logReader.ReadLine()) is not null)
            {
                var message = _logParser.ParseLogLine(line);
                if (message is null)
                    continue;
                _pendingSystemEvents.Add(message);
                changed = true;
            }
            _logOffset = _logStream.Position;
            return changed;
        }
        catch (IOException ex)
        {
            _pendingSystemEvents.Add($"System event read failed · {ex.Message}");
            CloseLogReader();
            return true;
        }
        catch (UnauthorizedAccessException ex)
        {
            _pendingSystemEvents.Add($"System event read failed · {ex.Message}");
            CloseLogReader();
            return true;
        }
    }

    private bool ReadHistoryEntries()
    {
        if (_history is null)
            return false;

        try
        {
            var appended = _history.ReadAppended();
            if (appended.Count == 0)
                return false;

            var changed = false;
            foreach (var entry in appended)
            {
                if (entry.Timestamp.ToLocalTime().Date != DateTime.Today)
                    continue;

                if (entry.Role == "you")
                {
                    _lastUserText = entry.Text;
                    AddOrResolveUserMessage(entry);
                    changed = true;
                    continue;
                }

                if (_lastUserText is not null)
                {
                    var actionEvent = ChatLogEventParser.ParseAppAction(_lastUserText, entry.Text);
                    if (actionEvent is not null)
                        _pendingSystemEvents.Add(actionEvent);
                }
                var sceneEvent = _logParser.CompletePendingScene(entry.Text);
                if (sceneEvent is not null)
                    _pendingSystemEvents.Add(sceneEvent);
                _lastUserText = null;
                _items.RemoveAll(item => item.IsTyping);
                AddHistoryMessage(entry);
                changed = true;
            }
            return changed;
        }
        catch (IOException ex)
        {
            _pendingSystemEvents.Add($"Chat history read failed · {ex.Message}");
            return true;
        }
        catch (UnauthorizedAccessException ex)
        {
            _pendingSystemEvents.Add($"Chat history read failed · {ex.Message}");
            return true;
        }
    }

    private void AddOrResolveUserMessage(ChatHistoryEntry entry)
    {
        var normalized = Normalize(entry.Text);
        var pending = _items.FirstOrDefault(item =>
            item.Role == "you" && item.IsPending && Normalize(item.Text) == normalized);
        if (pending is not null)
        {
            pending.Text = entry.Text;
            pending.Timestamp = entry.Timestamp;
            pending.Source = entry.Source;
            pending.IsPending = false;
            return;
        }
        AddHistoryMessage(entry);
    }

    private void AddHistoryMessage(ChatHistoryEntry entry)
    {
        _items.Add(new ChatItem(entry.Role, entry.Text, entry.Timestamp)
        {
            Source = entry.Source
        });
    }

    private void AddSystemEvent(string text, DateTimeOffset timestamp) =>
        _items.Add(new ChatItem("system", text, timestamp, system: true));

    private void RenderMessages(bool scrollToBottom = false)
    {
        var shouldStick = scrollToBottom || _stickToBottom;
        MessagePanel.Children.Clear();
        if (_items.Count == 0)
        {
            MessagePanel.Children.Add(new TextBlock
            {
                Text = "Your chat will appear here.",
                Foreground = new SolidColorBrush(Color.FromRgb(82, 98, 92)),
                FontSize = 10,
                HorizontalAlignment = HorizontalAlignment.Center,
                Margin = new Thickness(0, 22, 0, 0)
            });
        }

        foreach (var item in _items)
        {
            if (item.IsSystem)
            {
                MessagePanel.Children.Add(new TextBlock
                {
                    Text = item.Text,
                    Foreground = new SolidColorBrush(Color.FromRgb(82, 98, 92)),
                    FontSize = 8,
                    TextAlignment = TextAlignment.Center,
                    TextWrapping = TextWrapping.Wrap,
                    Margin = new Thickness(12, 4, 12, 10)
                });
                continue;
            }

            var isUser = item.Role == "you";
            var row = new Grid { Margin = new Thickness(0, 0, 0, 9) };
            var bubble = new Border
            {
                Background = new SolidColorBrush(Color.FromRgb(
                    isUser ? (byte)27 : (byte)17,
                    isUser ? (byte)57 : (byte)26,
                    isUser ? (byte)43 : (byte)31)),
                BorderBrush = new SolidColorBrush(Color.FromRgb(
                    isUser ? (byte)39 : (byte)32,
                    isUser ? (byte)90 : (byte)48,
                    isUser ? (byte)61 : (byte)57)),
                BorderThickness = new Thickness(1),
                CornerRadius = new CornerRadius(10),
                Padding = new Thickness(11, 8, 11, 7),
                MaxWidth = 540,
                HorizontalAlignment = isUser ? HorizontalAlignment.Right : HorizontalAlignment.Left
            };
            var content = new StackPanel();
            content.Children.Add(new TextBlock
            {
                Text = item.IsTyping ? "ELLIE" : isUser ? "YOU" : "ELLIE",
                Foreground = new SolidColorBrush(Color.FromRgb(
                    isUser ? (byte)112 : (byte)88,
                    isUser ? (byte)255 : (byte)184,
                    isUser ? (byte)173 : (byte)255)),
                FontSize = 8,
                FontWeight = FontWeights.Bold,
                Margin = new Thickness(0, 0, 0, 4)
            });
            content.Children.Add(item.IsTyping
                ? new TextBlock
                {
                    Text = "Thinking…",
                    Foreground = new SolidColorBrush(Color.FromRgb(145, 163, 156)),
                    FontSize = 10
                }
                : new TextBox
                {
                    Text = item.Text,
                    IsReadOnly = true,
                    IsTabStop = false,
                    BorderThickness = new Thickness(0),
                    Padding = new Thickness(0),
                    Background = Brushes.Transparent,
                    Foreground = new SolidColorBrush(Color.FromRgb(232, 240, 237)),
                    FontSize = 10,
                    TextWrapping = TextWrapping.Wrap,
                    AcceptsReturn = true,
                    VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                    HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
                    MaxHeight = 220
                });
            if (!item.IsTyping)
            {
                content.Children.Add(new TextBlock
                {
                    Text = item.Timestamp.ToLocalTime().ToString("yyyy-MM-dd HH:mm"),
                    Foreground = new SolidColorBrush(Color.FromRgb(82, 98, 92)),
                    FontSize = 8,
                    HorizontalAlignment = HorizontalAlignment.Right,
                    Margin = new Thickness(0, 5, 0, 0)
                });
            }
            bubble.Child = content;
            row.Children.Add(bubble);
            MessagePanel.Children.Add(row);
        }

        if (shouldStick)
        {
            Dispatcher.BeginInvoke(
                new Action(() => MessageScroll.ScrollToEnd()),
                DispatcherPriority.Loaded);
        }
        _stickToBottom = shouldStick;
    }

    private void MessageScroll_ScrollChanged(object sender, ScrollChangedEventArgs e)
    {
        if (e.ExtentHeightChange == 0)
            _stickToBottom = e.VerticalOffset >= e.ExtentHeight - e.ViewportHeight - 8;
    }

    private void MessageInput_PreviewKeyDown(object sender, KeyEventArgs e)
    {
        if (e.Key != Key.Enter || Keyboard.Modifiers.HasFlag(ModifierKeys.Shift))
            return;
        e.Handled = true;
        SendMessage();
    }

    private void Send_Click(object sender, RoutedEventArgs e) => SendMessage();

    private void SendMessage()
    {
        var text = MessageInput.Text.Trim();
        if (text.Length == 0)
            return;

        if (SubmitCommand?.Invoke(text) != true)
        {
            AddSystemEvent("Message not sent · Ellie is unavailable.", DateTimeOffset.Now);
            RenderMessages();
            return;
        }

        _items.Add(new ChatItem("you", text, DateTimeOffset.Now, pending: true));
        _items.RemoveAll(item => item.IsTyping);
        _items.Add(new ChatItem(
            "ellie", "", DateTimeOffset.Now, typing: true));
        MessageInput.Clear();
        SetStatus("Thinking");
        RenderMessages();
    }

    private void Clear_Click(object sender, RoutedEventArgs e)
    {
        _items.Clear();
        RenderMessages(scrollToBottom: true);
    }

    private static string Normalize(string text) => string.Join(' ', text.Split((char[]?)null,
        StringSplitOptions.RemoveEmptyEntries));

    private void CloseLogReader()
    {
        _logReader?.Dispose();
        _logReader = null;
        _logStream?.Dispose();
        _logStream = null;
    }
}
