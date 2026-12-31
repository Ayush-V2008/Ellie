using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace EllieGUI;

/// <summary>
/// Lightweight particle portrait rendered into one WriteableBitmap. It is only
/// used inside ContentWindow (the ASCII/mood panel), never on the orb.
/// </summary>
public sealed class ParticleFaceControl : FrameworkElement
{
    private const string PointsFileName = "ellie_points.json";
    private const double FormDurationSeconds = 1.2;
    private const double DissolveDurationSeconds = 0.6;
    private const double JitterPixels = 0.6;
    private const double MaxFrameRate = 30.0;
    private const double FallbackAspectRatio = 0.8;
    private const int InsetPixels = 1;

    private enum FaceState
    {
        Hidden,
        Forming,
        Idle,
        Dissolving
    }

    private struct Point
    {
        public double TargetX;
        public double TargetY;
        public double ScatterX;
        public double ScatterY;
        public double Brightness;
        public double PhaseX;
        public double PhaseY;
    }

    private readonly Stopwatch _clock = Stopwatch.StartNew();
    private readonly Random _random = new(20261231);
    private Point[] _points = Array.Empty<Point>();
    private double _aspectRatio = FallbackAspectRatio;
    private bool _hasPoints;
    private bool _pinned;
    private bool _renderingAttached;
    private FaceState _state = FaceState.Hidden;
    private double _stateStartSeconds;
    private double _lastFrameSeconds = -1;
    private WriteableBitmap? _bitmap;
    private byte[] _pixels = Array.Empty<byte>();
    private int _pixelWidth;
    private int _pixelHeight;

    public ParticleFaceControl()
    {
        IsHitTestVisible = false;
        SnapsToDevicePixels = true;
        RenderOptions.SetBitmapScalingMode(this, BitmapScalingMode.NearestNeighbor);
        Visibility = Visibility.Collapsed;
        Loaded += (_, _) =>
        {
            if (IsVisible && _state != FaceState.Hidden)
                EnsureRenderingLoop();
        };
        IsVisibleChanged += (_, _) =>
        {
            if (IsVisible && _state != FaceState.Hidden)
                EnsureRenderingLoop();
            else
                StopRenderingLoop();
        };
        Unloaded += (_, _) => StopRenderingLoop();
        TryLoadPoints();
    }

    public bool HasPoints => _hasPoints && _points.Length > 0;

    public double AspectRatio => _aspectRatio;

    public void ShowFace()
    {
        if (!HasPoints)
        {
            Visibility = Visibility.Collapsed;
            return;
        }

        var now = _clock.Elapsed.TotalSeconds;
        for (var i = 0; i < _points.Length; i++)
        {
            _points[i].ScatterX = _random.NextDouble();
            _points[i].ScatterY = _random.NextDouble();
        }
        _state = FaceState.Forming;
        _stateStartSeconds = now;
        _lastFrameSeconds = -1;
        Visibility = Visibility.Visible;
        RenderFrame(now);
        EnsureRenderingLoop();
    }

    public void HideFace()
    {
        if (_pinned || !HasPoints || _state is FaceState.Hidden or FaceState.Dissolving)
            return;
        _state = FaceState.Dissolving;
        _stateStartSeconds = _clock.Elapsed.TotalSeconds;
        _lastFrameSeconds = -1;
        EnsureRenderingLoop();
    }

    public void SetPinned(bool pinned)
    {
        _pinned = pinned;
        if (pinned && _state == FaceState.Dissolving)
        {
            // Pin was pressed while dissolving: stop the hide and stay put.
            _state = FaceState.Idle;
            _stateStartSeconds = _clock.Elapsed.TotalSeconds;
            _lastFrameSeconds = -1;
            if (IsVisible)
                EnsureRenderingLoop();
        }
    }

    internal void CollapseImmediately()
    {
        StopRenderingLoop();
        _state = FaceState.Hidden;
        _lastFrameSeconds = -1;
        Visibility = Visibility.Collapsed;
        _bitmap = null;
        _pixels = Array.Empty<byte>();
        _pixelWidth = 0;
        _pixelHeight = 0;
        InvalidateVisual();
    }

    internal void ReleaseResources()
    {
        StopRenderingLoop();
        _state = FaceState.Hidden;
        _points = Array.Empty<Point>();
        _hasPoints = false;
        _bitmap = null;
        _pixels = Array.Empty<byte>();
        Visibility = Visibility.Collapsed;
        InvalidateVisual();
    }

    private void EnsureRenderingLoop()
    {
        if (_renderingAttached || !IsVisible || _state == FaceState.Hidden)
            return;
        CompositionTarget.Rendering += CompositionTarget_Rendering;
        _renderingAttached = true;
    }

    private void StopRenderingLoop()
    {
        if (!_renderingAttached)
            return;
        CompositionTarget.Rendering -= CompositionTarget_Rendering;
        _renderingAttached = false;
    }

    private void CompositionTarget_Rendering(object? sender, EventArgs e)
    {
        if (_state == FaceState.Hidden || !IsVisible)
        {
            StopRenderingLoop();
            return;
        }

        var now = _clock.Elapsed.TotalSeconds;
        if (_lastFrameSeconds >= 0 && now - _lastFrameSeconds < 1.0 / MaxFrameRate)
            return;
        _lastFrameSeconds = now;
        RenderFrame(now);
    }

    private void RenderFrame(double now)
    {
        if (!HasPoints)
            return;

        var width = ActualWidth > 0.5
            ? ActualWidth
            : (double.IsNaN(Width) || Width <= 0 ? 286 : Width);
        var height = ActualHeight > 0.5
            ? ActualHeight
            : (double.IsNaN(Height) || Height <= 0 ? 341 : Height);
        EnsureBitmap(width, height);

        var elapsed = Math.Max(0, now - _stateStartSeconds);
        double progress;
        double eased;
        double fade;
        switch (_state)
        {
            case FaceState.Forming:
                progress = Math.Clamp(elapsed / FormDurationSeconds, 0, 1);
                eased = 1 - Math.Pow(1 - progress, 3);
                fade = Math.Min(1, progress * 2.5);
                if (progress >= 1)
                    _state = FaceState.Idle;
                break;
            case FaceState.Dissolving:
                progress = Math.Clamp(elapsed / DissolveDurationSeconds, 0, 1);
                eased = progress * progress * (3 - 2 * progress);
                fade = 1 - progress;
                if (progress >= 1)
                {
                    CollapseImmediately();
                    return;
                }
                break;
            case FaceState.Idle:
                eased = 1;
                fade = 1;
                break;
            default:
                return;
        }

        Array.Clear(_pixels, 0, _pixels.Length);
        var maxX = Math.Max(1.0, width - InsetPixels * 2);
        var maxY = Math.Max(1.0, height - InsetPixels * 2);
        var jitter = _state == FaceState.Dissolving ? 0 : JitterPixels;
        var time = now;

        for (var i = 0; i < _points.Length; i++)
        {
            ref var point = ref _points[i];
            var targetX = InsetPixels + point.TargetX * maxX;
            var targetY = InsetPixels + point.TargetY * maxY;
            var scatterX = InsetPixels + point.ScatterX * maxX;
            var scatterY = InsetPixels + point.ScatterY * maxY;

            double x;
            double y;
            if (_state == FaceState.Dissolving)
            {
                x = targetX + (scatterX - targetX) * eased;
                y = targetY + (scatterY - targetY) * eased;
            }
            else
            {
                x = scatterX + (targetX - scatterX) * eased;
                y = scatterY + (targetY - scatterY) * eased;
                if (jitter > 0)
                {
                    x += Math.Sin(time * 1.9 + point.PhaseX) * jitter;
                    y += Math.Cos(time * 1.6 + point.PhaseY) * jitter;
                }
            }

            var brightness = point.Brightness;
            var alpha = (0.25 + 0.75 * brightness) * fade;
            if (alpha <= 0.005)
                continue;
            alpha = Math.Min(1.0, alpha);
            // Low-brightness points stay dim and cool; only the brightest
            // features (eyes, nose, smile highlights) reach near-white.
            var luminance = 0.26 + 0.68 * brightness;
            var mix = Math.Clamp((brightness - 0.4) / 0.45, 0, 1);
            var red = (0.40 + 0.60 * mix) * luminance;
            var green = (0.62 + 0.38 * mix) * luminance;
            var blue = (0.82 + 0.18 * mix) * luminance;
            var alphaByte = (byte)Math.Clamp(255.0 * alpha, 0, 255);
            // Pbgra32 is premultiplied alpha.
            var redByte = (byte)Math.Clamp(255.0 * red * alpha, 0, 255);
            var greenByte = (byte)Math.Clamp(255.0 * green * alpha, 0, 255);
            var blueByte = (byte)Math.Clamp(255.0 * blue * alpha, 0, 255);
            var size = brightness >= 0.90 ? 2 : 1;
            var left = (int)Math.Round(x) - (size - 1) / 2;
            var top = (int)Math.Round(y) - (size - 1) / 2;
            for (var dy = 0; dy < size; dy++)
            {
                var py = top + dy;
                if ((uint)py >= (uint)_pixelHeight)
                    continue;
                for (var dx = 0; dx < size; dx++)
                {
                    var px = left + dx;
                    if ((uint)px >= (uint)_pixelWidth)
                        continue;
                    var offset = (py * _pixelWidth + px) * 4;
                    if (redByte > _pixels[offset + 2])
                    {
                        _pixels[offset] = blueByte;
                        _pixels[offset + 1] = greenByte;
                        _pixels[offset + 2] = redByte;
                        _pixels[offset + 3] = alphaByte;
                    }
                }
            }
        }

        if (_bitmap is null)
            return;
        _bitmap.WritePixels(
            new Int32Rect(0, 0, _pixelWidth, _pixelHeight),
            _pixels,
            _pixelWidth * 4,
            0);
        InvalidateVisual();
    }

    private void EnsureBitmap(double width, double height)
    {
        var pixelWidth = Math.Max(1, (int)Math.Round(width));
        var pixelHeight = Math.Max(1, (int)Math.Round(height));
        if (_bitmap is not null
            && pixelWidth == _pixelWidth
            && pixelHeight == _pixelHeight)
            return;

        _pixelWidth = pixelWidth;
        _pixelHeight = pixelHeight;
        _bitmap = new WriteableBitmap(
            pixelWidth,
            pixelHeight,
            96,
            96,
            PixelFormats.Pbgra32,
            null);
        _pixels = new byte[pixelWidth * pixelHeight * 4];
    }

    protected override void OnRender(DrawingContext drawingContext)
    {
        base.OnRender(drawingContext);
        if (_bitmap is null || ActualWidth <= 0 || ActualHeight <= 0)
            return;
        drawingContext.DrawImage(
            _bitmap,
            new Rect(0, 0, ActualWidth, ActualHeight));
    }

    protected override Size MeasureOverride(Size availableSize)
    {
        var width = double.IsNaN(Width)
            ? (double.IsInfinity(availableSize.Width) ? 286 : Math.Min(286, availableSize.Width))
            : Width;
        var height = double.IsNaN(Height)
            ? (double.IsInfinity(availableSize.Height) ? 341 : Math.Min(341, availableSize.Height))
            : Height;
        return new Size(Math.Max(0, width), Math.Max(0, height));
    }

    private void TryLoadPoints()
    {
        foreach (var candidate in GetPointsCandidates())
        {
            try
            {
                if (!File.Exists(candidate))
                    continue;
                var parsed = ParsePoints(candidate);
                if (parsed.Length == 0)
                    continue;

                _points = parsed;
                _aspectRatio = InferAspectRatio(parsed);
                _hasPoints = true;
                return;
            }
            catch (Exception ex) when (
                ex is IOException or UnauthorizedAccessException or JsonException
                    or FormatException or InvalidOperationException)
            {
                Console.Error.WriteLine(
                    $"Could not load particle face points '{candidate}': {ex.Message}");
            }
        }

        _hasPoints = false;
        Console.Error.WriteLine(
            $"Particle face points not found ('{PointsFileName}'). " +
            "Run tools/make_particle_points.py and publish assets/ellie_points.json.");
    }

    private static IEnumerable<string> GetPointsCandidates()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var baseDirectory = new DirectoryInfo(AppContext.BaseDirectory);
        var currentDirectory = new DirectoryInfo(Environment.CurrentDirectory);
        foreach (var start in new[] { baseDirectory, currentDirectory })
        {
            var directory = start;
            while (directory is not null)
            {
                var candidate = Path.Combine(
                    directory.FullName, "assets", PointsFileName);
                if (seen.Add(candidate))
                    yield return candidate;
                directory = directory.Parent;
            }
        }
    }

    private Point[] ParsePoints(string path)
    {
        using var document = JsonDocument.Parse(File.ReadAllText(path));
        if (document.RootElement.ValueKind != JsonValueKind.Array)
            throw new FormatException("points file must contain a JSON array");

        var points = new List<Point>();
        foreach (var element in document.RootElement.EnumerateArray())
        {
            if (element.ValueKind != JsonValueKind.Object
                || !element.TryGetProperty("x", out var xElement)
                || !element.TryGetProperty("y", out var yElement)
                || !element.TryGetProperty("b", out var bElement)
                || !xElement.TryGetDouble(out var x)
                || !yElement.TryGetDouble(out var y)
                || !bElement.TryGetDouble(out var b)
                || !double.IsFinite(x)
                || !double.IsFinite(y)
                || !double.IsFinite(b))
                continue;

            points.Add(new Point
            {
                TargetX = Math.Clamp(x, 0, 1),
                TargetY = Math.Clamp(y, 0, 1),
                Brightness = Math.Clamp(b, 0, 1),
                PhaseX = _random.NextDouble() * Math.PI * 2,
                PhaseY = _random.NextDouble() * Math.PI * 2
            });
        }
        return points.ToArray();
    }

    private static double InferAspectRatio(Point[] points)
    {
        // Points are normalized 0..1 on the resized pixel grid. Recover the
        // pixel-grid columns/rows from the smallest spacing so the portrait
        // keeps its original aspect ratio without a metadata sidecar.
        var xs = points.Select(point => point.TargetX).Distinct().OrderBy(value => value).ToArray();
        var ys = points.Select(point => point.TargetY).Distinct().OrderBy(value => value).ToArray();
        var stepX = SmallestGap(xs);
        var stepY = SmallestGap(ys);
        if (!double.IsFinite(stepX) || !double.IsFinite(stepY) || stepX <= 0 || stepY <= 0)
            return FallbackAspectRatio;
        var columns = (int)Math.Round(1.0 / stepX) + 1;
        var rows = (int)Math.Round(1.0 / stepY) + 1;
        if (columns is < 20 or > 4000 || rows is < 20 or > 4000)
            return FallbackAspectRatio;
        var aspect = columns / (double)rows;
        return aspect is >= 0.2 and <= 5.0 ? aspect : FallbackAspectRatio;
    }

    private static double SmallestGap(double[] sortedValues)
    {
        var gap = double.PositiveInfinity;
        for (var i = 1; i < sortedValues.Length; i++)
        {
            var difference = sortedValues[i] - sortedValues[i - 1];
            if (difference > 1e-6 && difference < gap)
                gap = difference;
        }
        return gap;
    }
}
