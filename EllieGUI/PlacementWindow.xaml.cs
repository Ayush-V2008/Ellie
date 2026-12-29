using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;

namespace EllieGUI;

public partial class PlacementWindow : Window
{
    private readonly string _settingsPath;
    private readonly Action _onSaved;
    private readonly Rect _workArea;
    private Point _grabOffset;
    private Point _position;
    private bool _dragging;

    public PlacementWindow(string settingsPath, Action onSaved)
    {
        InitializeComponent();
        _settingsPath = settingsPath;
        _onSaved = onSaved;
        _workArea = SystemParameters.WorkArea;
        Left = _workArea.Left;
        Top = _workArea.Top;
        Width = _workArea.Width;
        Height = _workArea.Height;
        Loaded += (_, _) =>
        {
            PlacementSurface.Width = _workArea.Width;
            PlacementSurface.Height = _workArea.Height;
            var anchor = PopupPlacementSettings.ReadAnchor(_settingsPath)
                ?? PopupPlacementSettings.DefaultAnchor(_workArea);
            PlaceOrb(PopupPlacementSettings.ToPosition(anchor, _workArea));
            Focus();
        };
    }

    private void PlaceOrb(Point position)
    {
        var maxLeft = Math.Max(0, _workArea.Width - PopupPlacementSettings.OrbWindowSize);
        var maxTop = Math.Max(0, _workArea.Height - PopupPlacementSettings.OrbWindowSize);
        _position = new Point(
            Math.Clamp(position.X, 0, maxLeft),
            Math.Clamp(position.Y, 0, maxTop));
        Canvas.SetLeft(PreviewOrb, _position.X);
        Canvas.SetTop(PreviewOrb, _position.Y);
        CoordinatesText.Text =
            $"X: {_position.X:0} DIP ({_position.X / Math.Max(1, _workArea.Width):0.000})   " +
            $"Y: {_position.Y:0} DIP ({_position.Y / Math.Max(1, _workArea.Height):0.000})";
    }

    private void PreviewOrb_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        _dragging = true;
        _grabOffset = e.GetPosition(PreviewOrb);
        PreviewOrb.CaptureMouse();
        e.Handled = true;
    }

    private void PlacementSurface_MouseMove(object sender, MouseEventArgs e)
    {
        if (!_dragging || e.LeftButton != MouseButtonState.Pressed)
            return;
        var pointer = e.GetPosition(PlacementSurface);
        PlaceOrb(new Point(pointer.X - _grabOffset.X, pointer.Y - _grabOffset.Y));
    }

    private void PreviewOrb_MouseLeftButtonUp(object sender, MouseButtonEventArgs e)
    {
        if (!_dragging)
            return;
        _dragging = false;
        PreviewOrb.ReleaseMouseCapture();
        e.Handled = true;
    }

    private void Save_Click(object sender, RoutedEventArgs e)
    {
        if (SaveCurrentPosition())
            Close();
    }

    private void Reset_Click(object sender, RoutedEventArgs e)
    {
        PlaceOrb(PopupPlacementSettings.ToPosition(
            PopupPlacementSettings.DefaultAnchor(_workArea), _workArea));
        if (SaveCurrentPosition())
            Close();
    }

    private bool SaveCurrentPosition()
    {
        try
        {
            PopupPlacementSettings.SaveAnchor(
                _settingsPath,
                _position.X / Math.Max(1, _workArea.Width),
                _position.Y / Math.Max(1, _workArea.Height));
            _onSaved();
            return true;
        }
        catch (IOException ex)
        {
            MessageBox.Show(
                this,
                $"Could not save Ellie's popup position: {ex.Message}",
                "Placement could not be saved",
                MessageBoxButton.OK,
                MessageBoxImage.Error);
            return false;
        }
        catch (UnauthorizedAccessException ex)
        {
            MessageBox.Show(
                this,
                $"Could not save Ellie's popup position: {ex.Message}",
                "Placement could not be saved",
                MessageBoxButton.OK,
                MessageBoxImage.Error);
            return false;
        }
    }

    private void Cancel_Click(object sender, RoutedEventArgs e) => Close();

    private void Window_KeyDown(object sender, KeyEventArgs e)
    {
        if (e.Key != Key.Escape)
            return;
        e.Handled = true;
        Close();
    }
}
