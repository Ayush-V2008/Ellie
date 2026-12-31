using System.Diagnostics;

namespace EllieGUI;

/// <summary>Easing curves shared by procedural scene timelines.</summary>
public enum SceneEasing
{
    Linear,
    EaseInQuad,
    EaseOutQuad,
    EaseInOutCubic,
    EaseOutCubic,
    EaseInOutSine,
    SmoothStep,
    EaseOutBack
}

public static class SceneMath
{
    public static double Clamp01(double value) => value < 0 ? 0 : value > 1 ? 1 : value;

    public static double Lerp(double a, double b, double t) => a + (b - a) * t;

    public static double SmoothStep(double t)
    {
        t = Clamp01(t);
        return t * t * (3 - 2 * t);
    }

    public static double Ease(SceneEasing easing, double t)
    {
        t = Clamp01(t);
        switch (easing)
        {
            case SceneEasing.Linear:
                return t;
            case SceneEasing.EaseInQuad:
                return t * t;
            case SceneEasing.EaseOutQuad:
                return 1 - (1 - t) * (1 - t);
            case SceneEasing.EaseInOutCubic:
                return t < 0.5
                    ? 4 * t * t * t
                    : 1 - Math.Pow(-2 * t + 2, 3) / 2;
            case SceneEasing.EaseOutCubic:
            {
                var inv = 1 - t;
                return 1 - inv * inv * inv;
            }
            case SceneEasing.EaseInOutSine:
                return -(Math.Cos(Math.PI * t) - 1) / 2;
            case SceneEasing.SmoothStep:
                return t * t * (3 - 2 * t);
            case SceneEasing.EaseOutBack:
            {
                const double c1 = 1.70158;
                const double c3 = c1 + 1;
                var inv = t - 1;
                return 1 + c3 * inv * inv * inv + c1 * inv * inv;
            }
            default:
                return t;
        }
    }
}

public sealed class ScenePhase
{
    public ScenePhase(string name, double start, double duration, SceneEasing easing)
    {
        Name = name;
        Start = start;
        Duration = Math.Max(0, duration);
        Easing = easing;
    }

    public string Name { get; }
    public double Start { get; }
    public double Duration { get; }
    public SceneEasing Easing { get; }
    public double End => Start + Duration;

    public double Progress(double time)
        => Duration <= 0 ? (time >= Start ? 1 : 0) : SceneMath.Clamp01((time - Start) / Duration);

    public double Eased(double time) => SceneMath.Ease(Easing, Progress(time));
}

/// <summary>Ordered, named scene phases with per-phase easing.</summary>
public sealed class SceneTimeline
{
    private readonly List<ScenePhase> _phases = new();

    public IReadOnlyList<ScenePhase> Phases => _phases;
    public double Duration { get; private set; }

    public ScenePhase Add(string name, double start, double duration, SceneEasing easing)
    {
        var phase = new ScenePhase(name, start, duration, easing);
        _phases.Add(phase);
        if (phase.End > Duration)
            Duration = phase.End;
        return phase;
    }

    public ScenePhase? Find(string name)
    {
        foreach (var phase in _phases)
        {
            if (string.Equals(phase.Name, name, StringComparison.Ordinal))
                return phase;
        }
        return null;
    }

    public double Progress(string name, double time)
        => Find(name)?.Progress(time) ?? 0;

    public double Eased(string name, double time)
        => Find(name)?.Eased(time) ?? 0;
}

/// <summary>One glyph/particle in the procedural scene point buffer.</summary>
public struct ScenePoint
{
    public float X;
    public float Y;
    public float Depth;
    public float R;
    public float G;
    public float B;
    public float A;
    public float Size;
    public char Glyph;
}

/// <summary>Reusable point/glyph buffer written by a scene and rasterized by the host.</summary>
public sealed class ScenePointBuffer
{
    public const int DefaultCapacity = 40960;

    public ScenePointBuffer(int capacity = DefaultCapacity)
    {
        Points = new ScenePoint[Math.Max(1, capacity)];
    }

    public ScenePoint[] Points { get; }
    public int Count { get; private set; }
    public int Capacity => Points.Length;

    public void Clear() => Count = 0;

    public bool Add(
        double x,
        double y,
        double depth,
        double r,
        double g,
        double b,
        double alpha,
        double size,
        char glyph)
    {
        if (Count >= Points.Length)
            return false;
        ref var point = ref Points[Count++];
        point.X = (float)x;
        point.Y = (float)y;
        point.Depth = (float)depth;
        point.R = (float)r;
        point.G = (float)g;
        point.B = (float)b;
        point.A = (float)alpha;
        point.Size = (float)size;
        point.Glyph = glyph;
        return true;
    }
}

/// <summary>A timeline-driven scene that emits glyph points for a given time.</summary>
public interface IProceduralScene
{
    string Name { get; }
    double Duration { get; }
    SceneTimeline Timeline { get; }
    int PointCount { get; }
    void Update(double time, ScenePointBuffer buffer);
}

/// <summary>Numeric scene parameters sent by the local art registry.</summary>
public sealed class SceneParams
{
    private readonly IReadOnlyDictionary<string, double>? _values;

    public SceneParams(IReadOnlyDictionary<string, double>? values = null)
    {
        _values = values;
    }

    public double GetDouble(string name, double fallback)
    {
        if (_values is not null
            && _values.TryGetValue(name, out var value)
            && double.IsFinite(value))
        {
            return value;
        }
        return fallback;
    }

    public int GetInt(string name, int fallback)
        => (int)Math.Round(GetDouble(name, fallback), MidpointRounding.AwayFromZero);

    public double GetClamped(string name, double fallback, double minimum, double maximum)
        => Math.Clamp(GetDouble(name, fallback), minimum, maximum);
}

public static class ProceduralSceneRegistry
{
    public static IReadOnlyList<string> SceneNames { get; } =
        new[] { "bouquet", "galaxy", "tree", "heart", "rain" };

    public static bool IsKnown(string? name)
    {
        var key = (name ?? "").Trim();
        return key.Length > 0
               && SceneNames.Any(known => string.Equals(known, key, StringComparison.OrdinalIgnoreCase));
    }

    public static IProceduralScene? Create(string? name)
    {
        return Create(name, null);
    }

    public static IProceduralScene? Create(string? name, SceneParams? parameters)
    {
        var key = (name ?? "").Trim().ToLowerInvariant();
        return key switch
        {
            "bouquet" => new BouquetScene(parameters),
            "galaxy" => new GalaxyScene(parameters),
            "tree" => new TreeScene(parameters),
            "heart" => new HeartScene(parameters),
            "rain" => new RainScene(parameters),
            _ => null
        };
    }
}
