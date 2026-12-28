using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using MediaColor = System.Windows.Media.Color;

namespace EllieGUI;

public partial class CommandHelpWindow : Window
{
    public System.Windows.Controls.TextBox SearchInput => CommandSearch;
    public int VisibleCommandCount { get; private set; }

    public CommandHelpWindow()
    {
        InitializeComponent();
        RenderGroups();
    }

    private void CommandSearch_TextChanged(object sender, TextChangedEventArgs e) => RenderGroups();

    private void TitleBar_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (e.LeftButton == MouseButtonState.Pressed)
            DragMove();
    }

    private void Close_Click(object sender, RoutedEventArgs e) => Close();

    private void RenderGroups()
    {
        CommandGroupsPanel.Children.Clear();
        var query = CommandSearch.Text.Trim();
        var visibleCount = 0;
        foreach (var group in CommandCatalog.Groups)
        {
            var filtered = group.Items
                .Where(item => string.IsNullOrWhiteSpace(query) ||
                    (group.Name + " " + item.Phrase + " " + item.Detail)
                    .Contains(query, StringComparison.OrdinalIgnoreCase))
                .ToArray();
            if (filtered.Length == 0)
                continue;

            CommandGroupsPanel.Children.Add(new TextBlock
            {
                Text = group.Name,
                Foreground = new SolidColorBrush(MediaColor.FromRgb(57, 229, 140)),
                FontSize = 10,
                FontWeight = FontWeights.Bold,
                Margin = new Thickness(0, 12, 0, 5)
            });
            foreach (var item in filtered)
            {
                visibleCount++;
                var card = new Border
                {
                    Background = new SolidColorBrush(MediaColor.FromRgb(17, 26, 31)),
                    CornerRadius = new CornerRadius(8),
                    Padding = new Thickness(12, 9, 12, 9),
                    Margin = new Thickness(0, 0, 0, 6)
                };
                var content = new StackPanel();
                content.Children.Add(new TextBlock
                {
                    Text = item.Phrase,
                    Foreground = new SolidColorBrush(MediaColor.FromRgb(232, 240, 237)),
                    FontSize = 11,
                    FontWeight = FontWeights.SemiBold,
                    TextWrapping = TextWrapping.Wrap
                });
                content.Children.Add(new TextBlock
                {
                    Text = item.Detail,
                    Foreground = new SolidColorBrush(MediaColor.FromRgb(145, 163, 156)),
                    FontSize = 10,
                    TextWrapping = TextWrapping.Wrap,
                    Margin = new Thickness(0, 3, 0, 0)
                });
                card.Child = content;
                CommandGroupsPanel.Children.Add(card);
            }
        }

        VisibleCommandCount = visibleCount;
        if (visibleCount == 0)
        {
            CommandGroupsPanel.Children.Add(new TextBlock
            {
                Text = "No matching commands.",
                Foreground = new SolidColorBrush(MediaColor.FromRgb(145, 163, 156)),
                Margin = new Thickness(0, 18, 0, 0)
            });
        }
    }
}
