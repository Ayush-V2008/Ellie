namespace EllieGUI;

/// <summary>
/// Spiral galaxy of glyph stars: a glowing core unfurls into three curved arms,
/// then keeps drifting and twinkling. Palette and speed are mood-driven.
/// </summary>
public sealed class GalaxyScene : IProceduralScene
{
    private struct Star
    {
        public float Dx;
        public float Dy;
        public float R;
        public float G;
        public float B;
        public float A;
        public float Size;
        public float Phase;
        public float Delay;
        public bool Core;
        public char Glyph;
    }

    private readonly Star[] _stars;
    private readonly double _speed;
    private readonly double _tilt;

    public GalaxyScene(SceneParams? parameters = null)
    {
        _speed = parameters?.GetClamped("speed", 1.0, 0.3, 2.5) ?? 1.0;
        _tilt = parameters?.GetClamped("tilt", 0.0, -0.8, 0.8) ?? 0.0;
        var palette = Math.Clamp(parameters?.GetInt("palette", 0) ?? 0, 0, 2);

        Timeline = new SceneTimeline();
        Timeline.Add("core", 0.0, 1.4, SceneEasing.EaseOutCubic);
        Timeline.Add("arms", 0.5, 2.8, SceneEasing.EaseInOutCubic);
        Timeline.Add("drift", 2.8, 2.0, SceneEasing.EaseInOutSine);
        Duration = Math.Max(5.2, Timeline.Duration) / _speed;

        _stars = BuildStars(palette);
        PointCount = _stars.Length;
    }

    public string Name => "galaxy";
    public double Duration { get; }
    public SceneTimeline Timeline { get; }
    public int PointCount { get; }

    private static void PickColor(int palette, double t, Random rng, out double r, out double g, out double b)
    {
        var roll = rng.NextDouble();
        if (Math.Abs(t - 0.18) < 0.12)
            roll = Math.Min(1.0, roll + 0.35);
        switch (palette % 3)
        {
            case 1:
                if (roll < 0.36) { r = 0.25; g = 0.82; b = 0.88; }
                else if (roll < 0.68) { r = 0.30; g = 0.55; b = 0.96; }
                else if (roll < 0.88) { r = 0.56; g = 0.95; b = 0.80; }
                else { r = 0.96; g = 0.98; b = 1.00; }
                break;
            case 2:
                if (roll < 0.34) { r = 1.00; g = 0.56; b = 0.66; }
                else if (roll < 0.64) { r = 1.00; g = 0.78; b = 0.42; }
                else if (roll < 0.86) { r = 0.93; g = 0.60; b = 0.88; }
                else { r = 1.00; g = 0.96; b = 0.90; }
                break;
            default:
                if (roll < 0.36) { r = 0.38; g = 0.47; b = 0.96; }
                else if (roll < 0.66) { r = 0.70; g = 0.47; b = 0.96; }
                else if (roll < 0.86) { r = 1.00; g = 0.60; b = 0.83; }
                else { r = 0.95; g = 0.95; b = 1.00; }
                break;
        }
        var brightness = 0.75 + rng.NextDouble() * 0.25;
        r *= brightness;
        g *= brightness;
        b *= brightness;
    }

    private static Star[] BuildStars(int palette)
    {
        const int coreCount = 3000;
        const int diskCount = 28000;
        const int brightCount = 1200;
        var list = new List<Star>(coreCount + diskCount + brightCount);
        var rng = new Random(20260201);

        void Add(double dx, double dy, double radiusNorm, double delay, bool core, double alphaBoost, double sizeBoost)
        {
            PickColor(palette, radiusNorm, rng, out var r, out var g, out var b);
            var roll = rng.NextDouble();
            var glyph = core ? (roll < 0.35 ? '*' : roll < 0.65 ? '+' : '.')
                : (roll < 0.10 ? '*' : roll < 0.28 ? '+' : roll < 0.42 ? ':' : '.');
            list.Add(new Star
            {
                Dx = (float)dx,
                Dy = (float)dy,
                R = (float)Math.Clamp(r, 0, 1),
                G = (float)Math.Clamp(g, 0, 1),
                B = (float)Math.Clamp(b, 0, 1),
                A = (float)Math.Clamp((core ? 0.82 : 0.55) + rng.NextDouble() * 0.22 + alphaBoost, 0.2, 1.0),
                Size = (float)((core || rng.NextDouble() < 0.18 ? 1.35 : 1.0) + sizeBoost),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Delay = (float)Math.Clamp(delay, 0, 1),
                Core = core,
                Glyph = glyph
            });
        }

        // Glowing core.
        for (var i = 0; i < coreCount; i++)
        {
            var radius = Math.Pow(rng.NextDouble(), 1.8) * 0.085;
            var angle = rng.NextDouble() * Math.PI * 2;
            Add(Math.Cos(angle) * radius, Math.Sin(angle) * radius * 0.82,
                radius / 0.085 * 0.2, radius / 0.085 * 0.5, true, 0.10, 0.0);
        }

        // Three spiral arms, thicker near the core, flattened by the disc tilt.
        for (var i = 0; i < diskCount; i++)
        {
            var arm = i % 3;
            var t = Math.Pow(rng.NextDouble(), 0.62);
            var spread = rng.NextDouble() + rng.NextDouble() + rng.NextDouble() - 1.5;
            var angle = arm * (Math.PI * 2 / 3) + t * 5.2 + spread * 0.55 / (0.35 + t);
            var radius = 0.035 + t * 0.44;
            var dx = Math.Cos(angle) * radius;
            var dy = Math.Sin(angle) * radius * 0.62;
            var delay = 0.08 + t * 0.82;
            Add(dx, dy, t, delay, false, 0.0, 0.0);
        }

        // Scattered bright foreground stars.
        for (var i = 0; i < brightCount; i++)
        {
            var radius = Math.Sqrt(rng.NextDouble()) * 0.45;
            var angle = rng.NextDouble() * Math.PI * 2;
            Add(Math.Cos(angle) * radius, Math.Sin(angle) * radius * 0.62,
                radius / 0.45, rng.NextDouble() * 0.4, false, 0.18, 0.25);
        }
        return list.ToArray();
    }

    public void Update(double time, ScenePointBuffer buffer)
    {
        time *= _speed;
        buffer.Clear();
        var coreE = Timeline.Eased("core", time);
        var armsE = Timeline.Eased("arms", time);
        var drift = Timeline.Eased("drift", time);
        var rotation = _tilt + time * (0.10 + 0.10 * drift);
        var cos = Math.Cos(rotation);
        var sin = Math.Sin(rotation);
        for (var i = 0; i < _stars.Length; i++)
        {
            ref readonly var star = ref _stars[i];
            var reveal = star.Core
                ? SceneMath.Clamp01((coreE - star.Delay) / 0.35)
                : SceneMath.Clamp01((armsE - star.Delay) / 0.30);
            if (reveal <= 0.002)
                continue;
            var rx = star.Dx * cos - star.Dy * sin;
            var ry = star.Dx * sin + star.Dy * cos;
            var twinkle = 0.72 + 0.28 * Math.Sin(time * 1.7 + star.Phase);
            var alpha = star.A * reveal * twinkle;
            if (alpha <= 0.004)
                continue;
            buffer.Add(
                0.5 + rx,
                0.5 + ry,
                star.Core ? 0.2 : 0.6,
                star.R,
                star.G,
                star.B,
                alpha,
                star.Size,
                star.Glyph);
        }
    }
}
