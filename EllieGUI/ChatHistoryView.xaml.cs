using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

namespace EllieGUI;

public partial class ChatHistoryView : UserControl
{
    private readonly DispatcherTimer _pollTimer = new() { Interval = TimeSpan.FromSeconds(2) };
    private ChatHistoryStore? _store;
    private bool _stickToBottom = true;
    public string? HistoryFilePath { get; set; }

    public ChatHistoryView()
    {
        InitializeComponent();
        _pollTimer.Tick += PollTimer_Tick;
        Unloaded += (_, _) => _pollTimer.Stop();
    }

    private void ChatHistoryView_IsVisibleChanged(object sender, DependencyPropertyChangedEventArgs e)
    {
        if (IsVisible)
        {
            RefreshFromDisk();
            _pollTimer.Start();
        }
        else
        {
            _pollTimer.Stop();
        }
    }

    private void RefreshFromDisk()
    {
        if (HistoryFilePath is null)
            return;
        _stickToBottom = true;
        if (!string.IsNullOrEmpty(SearchInput.Text))
            SearchInput.Text = string.Empty;
        LoadHistory();
    }

    private void LoadHistory()
    {
        if (HistoryFilePath is null)
            throw new InvalidOperationException("The chat history file path has not been configured.");

        _store = new ChatHistoryStore(HistoryFilePath);
        try
        {
            _store.LoadInitial();
            RenderEntries();
            HistoryStatus.Text = "Read-only · newest messages at the bottom";
            Dispatcher.BeginInvoke(
                new Action(() => HistoryScrollViewer.ScrollToEnd()),
                DispatcherPriority.Loaded);
        }
        catch (IOException ex)
        {
            HistoryStatus.Text = $"Could not read chat history: {ex.Message}";
        }
        catch (UnauthorizedAccessException ex)
        {
            HistoryStatus.Text = $"Could not read chat history: {ex.Message}";
        }
    }

    private void PollTimer_Tick(object? sender, EventArgs e)
    {
        if (_store is null)
            return;

        try
        {
            if (_store.ReadAppended().Count == 0)
                return;
            RenderEntries();
            HistoryStatus.Text = "Read-only · newest messages at the bottom";
        }
        catch (IOException ex)
        {
            HistoryStatus.Text = $"Could not read chat history: {ex.Message}";
        }
        catch (UnauthorizedAccessException ex)
        {
            HistoryStatus.Text = $"Could not read chat history: {ex.Message}";
        }
    }

    private void SearchInput_TextChanged(object sender, TextChangedEventArgs e) => RenderEntries();

    private void HistoryScrollViewer_ScrollChanged(object sender, ScrollChangedEventArgs e)
    {
        if (e.ExtentHeightChange == 0)
            _stickToBottom = e.VerticalOffset >= e.ExtentHeight - e.ViewportHeight - 4;
    }

    private void CopyAll_Click(object sender, RoutedEventArgs e)
    {
        if (_store is null || _store.Entries.Count == 0)
            return;

        var lines = _store.Entries.Select(entry =>
            $"{entry.Timestamp.ToLocalTime():yyyy-MM-dd HH:mm:ss} {entry.Role}: {entry.Text} [{entry.Source}]");
        Clipboard.SetText(string.Join(Environment.NewLine, lines));
        HistoryStatus.Text = $"Copied {_store.Entries.Count} messages";
    }

    private void RenderEntries()
    {
        if (_store is null)
            return;

        var atBottom = _stickToBottom;
        HistoryItemsPanel.Children.Clear();
        var entries = ChatHistoryStore.Filter(_store.Entries, SearchInput.Text)
            .TakeLast(ChatHistoryStore.InitialLimit)
            .ToArray();
        foreach (var entry in entries)
        {
            var row = new Grid { Margin = new Thickness(0, 0, 0, 8) };
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            row.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
            row.Children.Add(new TextBlock
            {
                Text = entry.Timestamp.ToLocalTime().ToString("HH:mm"),
                Foreground = new SolidColorBrush(Color.FromRgb(82, 98, 92)),
                FontSize = 9,
                VerticalAlignment = VerticalAlignment.Top,
                Margin = new Thickness(0, 2, 10, 0)
            });
            var role = new TextBlock
            {
                Text = entry.Role == "you" ? "YOU" : "ELLIE",
                Foreground = new SolidColorBrush(entry.Role == "you"
                    ? Color.FromRgb(57, 229, 140)
                    : Color.FromRgb(88, 184, 255)),
                FontSize = 9,
                FontWeight = FontWeights.Bold,
                VerticalAlignment = VerticalAlignment.Top,
                Margin = new Thickness(0, 2, 10, 0)
            };
            Grid.SetColumn(role, 1);
            row.Children.Add(role);
            var text = new TextBlock
            {
                Text = entry.Text,
                Foreground = new SolidColorBrush(Color.FromRgb(232, 240, 237)),
                FontSize = 11,
                TextWrapping = TextWrapping.Wrap,
                Margin = new Thickness(0, 0, 10, 0)
            };
            Grid.SetColumn(text, 2);
            row.Children.Add(text);
            var source = new Border
            {
                Background = new SolidColorBrush(Color.FromRgb(23, 35, 41)),
                CornerRadius = new CornerRadius(5),
                Padding = new Thickness(7, 3, 7, 3),
                Child = new TextBlock
                {
                    Text = entry.Source.Replace('_', ' '),
                    Foreground = new SolidColorBrush(Color.FromRgb(145, 163, 156)),
                    FontSize = 8
                },
                VerticalAlignment = VerticalAlignment.Top
            };
            Grid.SetColumn(source, 3);
            row.Children.Add(source);
            HistoryItemsPanel.Children.Add(row);
        }

        if (entries.Length == 0)
        {
            HistoryItemsPanel.Children.Add(new TextBlock
            {
                Text = _store.Entries.Count == 0
                    ? "No chat history yet."
                    : "No messages match your search.",
                Foreground = new SolidColorBrush(Color.FromRgb(145, 163, 156)),
                Margin = new Thickness(0, 12, 0, 0)
            });
        }

        if (atBottom)
        {
            HistoryScrollViewer.ScrollToEnd();
            Dispatcher.BeginInvoke(
                new Action(() => HistoryScrollViewer.ScrollToEnd()),
                DispatcherPriority.Loaded);
        }
        _stickToBottom = atBottom;
    }
}
