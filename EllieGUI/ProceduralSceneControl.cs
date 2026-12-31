using System.Diagnostics;
using System.Windows;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace EllieGUI;

/// <summary>
/// Hosts timeline-driven procedural scenes (see <see cref="ProceduralSceneRegistry"/>)
/// and rasterizes their point/glyph buffer into one WriteableBitmap. Used only
/// inside ContentWindow, never on the orb.
/// </summary>
public sealed class ProceduralSceneControl : FrameworkElement
{
    private const double MaxFrameRate = 60.0;
    private const double DissolveDurationSeconds = 0.35;
    private const double FallbackWidth = 273;
    private const double FallbackHeight = 341;

    private enum SceneState
    {
        Hidden,
        Playing,
        Dissolving
    }

    private readonly Stopwatch _clock = Stopwatch.StartNew();
    private readonly ScenePointBuffer _buffer = new();
    private IProceduralScene? _scene;
    private SceneState _state = SceneState.Hidden;
    private bool _pinned;
    private bool _paused;
    private bool _renderingAttached;
    private double _stateStartSeconds;
    private double _sceneStartSeconds;
    private double _pausedTime;
    private double _lastFrameSeconds = -1;
    private double _dissolveStartSeconds;
    private WriteableBitmap? _bitmap;
    private byte[] _pixels = Array.Empty<byte>();
    private int _pixelWidth;
    private int _pixelHeight;
    private double _dpiScaleX = 1;
    private double _dpiScaleY = 1;
    private double _fpsWindowStart;
    private int _fpsFrames;
    private double _renderMsSum;
    private int _renderMsSamples;

    public ProceduralSceneControl()
    {
        IsHitTestVisible = false;
        SnapsToDevicePixels = true;
        Visibility = Visibility.Collapsed;
        Loaded += (_, _) =>
        {
            if (IsVisible && _state != SceneState.Hidden)
                EnsureRenderingLoop();
        };
        IsVisibleChanged += (_, _) =>
        {
            if (IsVisible && _state != SceneState.Hidden)
                EnsureRenderingLoop();
            else
                StopRenderingLoop();
        };
        Unloaded += (_, _) => StopRenderingLoop();
    }

    public bool HasScene => _scene is not null;
    public string? SceneName => _scene?.Name;
    public double SceneDuration => _scene?.Duration ?? 0;
    public int PointCount => _scene?.PointCount ?? 0;
    public int ActivePoints { get; private set; }
    public double AverageFps { get; private set; }
    public double AverageRenderMilliseconds => _renderMsSamples > 0 ? _renderMsSum / _renderMsSamples : 0;
    public bool IsPaused => _paused;

    public bool ShowScene(string? sceneName, IReadOnlyDictionary<string, double>? parameters = null)
    {
        var scene = ProceduralSceneRegistry.Create(
            sceneName,
            parameters is null ? null : new SceneParams(parameters));
        if (scene is null)
            return false;

        _scene = scene;
        _paused = false;
        _pausedTime = 0;
        _lastFrameSeconds = -1;
        _fpsWindowStart = 0;
        _fpsFrames = 0;
        _renderMsSum = 0;
        _renderMsSamples = 0;
        AverageFps = 0;
        ActivePoints = 0;
        var now = _clock.Elapsed.TotalSeconds;
        _sceneStartSeconds = now;
        _state = SceneState.Playing;
        _stateStartSeconds = now;
        Visibility = Visibility.Visible;
        RenderAt(0, 1.0);
        EnsureRenderingLoop();
        return true;
    }

    public void Pause()
    {
        if (_paused || _state == SceneState.Hidden)
            return;
        _pausedTime = CurrentSceneTime();
        _paused = true;
        _lastFrameSeconds = -1;
    }

    public void Resume()
    {
        if (!_paused || _state == SceneState.Hidden)
            return;
        _paused = false;
        _sceneStartSeconds = _clock.Elapsed.TotalSeconds - _pausedTime;
        _lastFrameSeconds = -1;
    }

    public void Seek(double seconds)
    {
        if (_scene is null)
            return;
        var clamped = Math.Max(0, seconds);
        if (_paused)
        {
            _pausedTime = clamped;
            RenderAt(clamped, 1.0);
        }
        else
        {
            _sceneStartSeconds = _clock.Elapsed.TotalSeconds - clamped;
            _lastFrameSeconds = -1;
            RenderAt(clamped, 1.0);
        }
    }

    public double CurrentSceneTime() => _paused
        ? _pausedTime
        : Math.Max(0, _clock.Elapsed.TotalSeconds - _sceneStartSeconds);

    public void HideScene()
    {
        if (_pinned || _scene is null || _state != SceneState.Playing)
            return;
        _state = SceneState.Dissolving;
        _dissolveStartSeconds = _clock.Elapsed.TotalSeconds;
        _pausedTime = CurrentSceneTime();
        _paused = true;
        _lastFrameSeconds = -1;
        EnsureRenderingLoop();
    }

    public void SetPinned(bool pinned)
    {
        _pinned = pinned;
        if (pinned && _state == SceneState.Dissolving)
        {
            _state = SceneState.Playing;
            _paused = false;
            _sceneStartSeconds = _clock.Elapsed.TotalSeconds - _pausedTime;
            _lastFrameSeconds = -1;
            if (IsVisible)
                EnsureRenderingLoop();
        }
    }

    internal void CollapseImmediately()
    {
        StopRenderingLoop();
        _state = SceneState.Hidden;
        _paused = false;
        _lastFrameSeconds = -1;
        Visibility = Visibility.Collapsed;
        _bitmap = null;
        _pixels = Array.Empty<byte>();
        _pixelWidth = 0;
        _pixelHeight = 0;
        ActivePoints = 0;
        InvalidateVisual();
    }

    internal void ReleaseResources()
    {
        StopRenderingLoop();
        _state = SceneState.Hidden;
        _scene = null;
        _bitmap = null;
        _pixels = Array.Empty<byte>();
        ActivePoints = 0;
        Visibility = Visibility.Collapsed;
        InvalidateVisual();
    }

    private void EnsureRenderingLoop()
    {
        if (_renderingAttached || !IsVisible || _state == SceneState.Hidden)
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
        if (_state == SceneState.Hidden || !IsVisible)
        {
            StopRenderingLoop();
            return;
        }
        var now = _clock.Elapsed.TotalSeconds;
        if (_lastFrameSeconds >= 0 && now - _lastFrameSeconds < (0.80 / MaxFrameRate))
            return;
        _lastFrameSeconds = now;

        if (_state == SceneState.Dissolving)
        {
            var progress = SceneMath.Clamp01((now - _dissolveStartSeconds) / DissolveDurationSeconds);
            if (progress >= 1)
            {
                CollapseImmediately();
                return;
            }
            RenderAt(_pausedTime, 1 - SceneMath.SmoothStep(progress));
            return;
        }

        RenderAt(CurrentSceneTime(), 1.0);
        TrackFps(now);
    }

    private void TrackFps(double now)
    {
        _fpsFrames++;
        if (_fpsWindowStart <= 0)
        {
            _fpsWindowStart = now;
            return;
        }
        var elapsed = now - _fpsWindowStart;
        if (elapsed < 0.75)
            return;
        AverageFps = _fpsFrames / elapsed;
        _fpsFrames = 0;
        _fpsWindowStart = now;
    }

    private void RenderAt(double sceneTime, double opacity)
    {
        if (_scene is null)
            return;
        var width = ActualWidth > 0.5 ? ActualWidth : (double.IsNaN(Width) || Width <= 0 ? FallbackWidth : Width);
        var height = ActualHeight > 0.5 ? ActualHeight : (double.IsNaN(Height) || Height <= 0 ? FallbackHeight : Height);

        var renderStart = _clock.Elapsed.TotalMilliseconds;
        _scene.Update(sceneTime, _buffer);
        ActivePoints = _buffer.Count;
        EnsureBitmap(width, height);

        Array.Clear(_pixels, 0, _pixels.Length);
        Rasterize(_buffer, opacity);

        if (_bitmap is not null)
        {
            _bitmap.WritePixels(
                new Int32Rect(0, 0, _pixelWidth, _pixelHeight),
                _pixels,
                _pixelWidth * 4,
                0);
            InvalidateVisual();
        }
        var elapsedMs = _clock.Elapsed.TotalMilliseconds - renderStart;
        _renderMsSum += elapsedMs;
        _renderMsSamples++;
    }

    private void Rasterize(ScenePointBuffer buffer, double opacity)
    {
        var width = _pixelWidth;
        var height = _pixelHeight;
        if (width <= 0 || height <= 0)
            return;
        var points = buffer.Points;
        var count = buffer.Count;
        var baseBlock = Math.Max(2, (int)Math.Round(2.0 * _dpiScaleX / 1.25));
        var sparkBlock = Math.Max(1, baseBlock - 1);
        var pixels = _pixels;

        for (var i = 0; i < count; i++)
        {
            ref readonly var p = ref points[i];
            var alpha = p.A * opacity;
            if (alpha <= 0.004 || !float.IsFinite(p.X) || !float.IsFinite(p.Y))
                continue;
            var cx = (int)Math.Round(p.X * width);
            var cy = (int)Math.Round(p.Y * height);
            if (cx < -4 || cx >= width + 4 || cy < -8 || cy >= height + 8)
                continue;
            var sa = (int)Math.Clamp(alpha * 255.0 + 0.5, 0, 255);
            if (sa <= 0)
                continue;
            var sr = (int)Math.Clamp(p.R * alpha * 255.0 + 0.5, 0, 255);
            var sg = (int)Math.Clamp(p.G * alpha * 255.0 + 0.5, 0, 255);
            var sb = (int)Math.Clamp(p.B * alpha * 255.0 + 0.5, 0, 255);
            if (sr == 0 && sg == 0 && sb == 0)
                continue;

            switch (p.Glyph)
            {
                case '+':
                    BlitPattern(pixels, width, height, cx, cy, sparkBlock, PlusPattern, sr, sg, sb, sa);
                    break;
                case '*':
                    BlitPattern(pixels, width, height, cx, cy, sparkBlock, StarPattern, sr, sg, sb, sa);
                    break;
                case ':':
                    BlitSquare(pixels, width, height, cx - baseBlock / 2, cy - baseBlock, baseBlock, baseBlock * 2 + sparkBlock, sr, sg, sb, sa);
                    break;
                default:
                {
                    var block = p.Size >= 1.35 ? baseBlock + 1 : baseBlock;
                    BlitSquare(pixels, width, height, cx - block / 2, cy - block / 2, block, block, sr, sg, sb, sa);
                    break;
                }
            }
        }
    }

    // 3x3 bit patterns (row-major, 1 = draw).
    private static readonly byte[] PlusPattern =
    {
        0, 1, 0,
        1, 1, 1,
        0, 1, 0
    };

    private static readonly byte[] StarPattern =
    {
        1, 0, 1,
        0, 1, 0,
        1, 0, 1
    };

    private static void BlitPattern(byte[] pixels, int width, int height, int cx, int cy, int cell,
        byte[] pattern, int sr, int sg, int sb, int sa)
    {
        var total = cell * 3;
        var left = cx - total / 2;
        var top = cy - total / 2;
        for (var row = 0; row < 3; row++)
        {
            for (var col = 0; col < 3; col++)
            {
                if (pattern[row * 3 + col] == 0)
                    continue;
                BlitSquare(pixels, width, height, left + col * cell, top + row * cell, cell, cell, sr, sg, sb, sa);
            }
        }
    }

    private static void BlitSquare(byte[] pixels, int width, int height, int left, int top, int w, int h,
        int sr, int sg, int sb, int sa)
    {
        var x0 = Math.Max(0, left);
        var y0 = Math.Max(0, top);
        var x1 = Math.Min(width, left + w);
        var y1 = Math.Min(height, top + h);
        if (x0 >= x1 || y0 >= y1)
            return;
        var inv = 255 - sa;
        for (var y = y0; y < y1; y++)
        {
            var offset = (y * width + x0) * 4;
            for (var x = x0; x < x1; x++, offset += 4)
            {
                pixels[offset] = (byte)Math.Min(255, sb + (pixels[offset] * inv + 127) / 255);
                pixels[offset + 1] = (byte)Math.Min(255, sg + (pixels[offset + 1] * inv + 127) / 255);
                pixels[offset + 2] = (byte)Math.Min(255, sr + (pixels[offset + 2] * inv + 127) / 255);
                pixels[offset + 3] = (byte)Math.Min(255, sa + (pixels[offset + 3] * inv + 127) / 255);
            }
        }
    }

    private void EnsureBitmap(double width, double height)
    {
        var dpi = VisualTreeHelper.GetDpi(this);
        var scaleX = dpi.DpiScaleX > 0.1 ? dpi.DpiScaleX : 1.0;
        var scaleY = dpi.DpiScaleY > 0.1 ? dpi.DpiScaleY : 1.0;
        var pixelWidth = Math.Max(1, (int)Math.Round(width * scaleX));
        var pixelHeight = Math.Max(1, (int)Math.Round(height * scaleY));
        if (_bitmap is not null
            && pixelWidth == _pixelWidth
            && pixelHeight == _pixelHeight
            && Math.Abs(scaleX - _dpiScaleX) < 0.001
            && Math.Abs(scaleY - _dpiScaleY) < 0.001)
            return;

        _dpiScaleX = scaleX;
        _dpiScaleY = scaleY;
        _pixelWidth = pixelWidth;
        _pixelHeight = pixelHeight;
        _bitmap = new WriteableBitmap(
            pixelWidth,
            pixelHeight,
            96 * scaleX,
            96 * scaleY,
            PixelFormats.Pbgra32,
            null);
        _pixels = new byte[pixelWidth * pixelHeight * 4];
    }

    protected override void OnRender(DrawingContext drawingContext)
    {
        base.OnRender(drawingContext);
        if (_bitmap is null || ActualWidth <= 0 || ActualHeight <= 0)
            return;
        drawingContext.DrawImage(_bitmap, new Rect(0, 0, ActualWidth, ActualHeight));
    }

    protected override Size MeasureOverride(Size availableSize)
    {
        var width = double.IsNaN(Width)
            ? (double.IsInfinity(availableSize.Width) ? FallbackWidth : Math.Min(FallbackWidth, availableSize.Width))
            : Width;
        var height = double.IsNaN(Height)
            ? (double.IsInfinity(availableSize.Height) ? FallbackHeight : Math.Min(FallbackHeight, availableSize.Height))
            : Height;
        return new Size(Math.Max(0, width), Math.Max(0, height));
    }
}
