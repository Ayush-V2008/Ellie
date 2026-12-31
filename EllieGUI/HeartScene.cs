namespace EllieGUI;

/// <summary>
/// A filled particle heart: the outline draws first, the interior fills in a
/// palette-driven gradient, a soft glow blooms around it, then it beats and
/// keeps pulsing gently while glowing dust drifts past.
/// </summary>
public sealed class HeartScene : IProceduralScene
{
    private struct HeartPoint
    {
        public float X;
        public float Y;
        public float R;
        public float G;
        public float B;
        public float A;
        public float Size;
        public float Phase;
        public float Delay;
        public bool Rim;
        public char Glyph;
    }

    private struct GlowPoint
    {
        public float X;
        public float Y;
        public float R;
        public float G;
        public float B;
        public float A;
        public float Size;
        public float Phase;
        public float Delay;
        public char Glyph;
    }

    private struct Dust
    {
        public float X;
        public float Y;
        public float R;
        public float G;
        public float B;
        public float BaseAlpha;
        public float Speed;
        public float Phase;
        public float Size;
        public char Glyph;
    }

    private readonly HeartPoint[] _heart;
    private readonly GlowPoint[] _glow;
    private readonly Dust[] _dust;
    private readonly double _speed;
    private readonly double _pulse;

    public HeartScene(SceneParams? parameters = null)
    {
        _speed = parameters?.GetClamped("speed", 1.0, 0.3, 2.5) ?? 1.0;
        _pulse = parameters?.GetClamped("pulse", 1.0, 0.2, 2.0) ?? 1.0;
        var palette = Math.Clamp(parameters?.GetInt("palette", 0) ?? 0, 0, 2);

        Timeline = new SceneTimeline();
        Timeline.Add("outline", 0.0, 1.2, SceneEasing.EaseInOutCubic);
        Timeline.Add("fill", 0.5, 2.2, SceneEasing.EaseOutCubic);
        Timeline.Add("glow", 2.2, 1.6, SceneEasing.EaseInOutSine);
        Timeline.Add("beat", 3.0, 1.0, SceneEasing.SmoothStep);
        Duration = Math.Max(4.8, Timeline.Duration) / _speed;

        _heart = BuildHeart(palette);
        _glow = BuildGlow(palette);
        _dust = BuildDust(palette);
        PointCount = _heart.Length + _glow.Length + _dust.Length;
    }

    public string Name => "heart";
    public double Duration { get; }
    public SceneTimeline Timeline { get; }
    public int PointCount { get; }

    private static double HeartX(double theta) => Math.Pow(Math.Sin(theta), 3);
    private static double HeartY(double theta)
        => 13 * Math.Cos(theta) - 5 * Math.Cos(2 * theta) - 2 * Math.Cos(3 * theta) - Math.Cos(4 * theta);

    private static void PaletteColor(int palette, double mix, out double r, out double g, out double b)
    {
        mix = SceneMath.Clamp01(mix);
        switch (palette % 3)
        {
            case 1:
                r = SceneMath.Lerp(0.70, 1.00, mix);
                g = SceneMath.Lerp(0.08, 0.42, mix);
                b = SceneMath.Lerp(0.16, 0.40, mix);
                break;
            case 2:
                r = SceneMath.Lerp(0.88, 1.00, mix);
                g = SceneMath.Lerp(0.45, 0.82, mix);
                b = SceneMath.Lerp(0.16, 0.46, mix);
                break;
            default:
                r = SceneMath.Lerp(0.84, 1.00, mix);
                g = SceneMath.Lerp(0.22, 0.62, mix);
                b = SceneMath.Lerp(0.46, 0.78, mix);
                break;
        }
    }

    private static HeartPoint[] BuildHeart(int palette)
    {
        const int count = 28000;
        var rng = new Random(20260401);
        var points = new HeartPoint[count];
        for (var i = 0; i < count; i++)
        {
            var theta = rng.NextDouble() * Math.PI * 2;
            var rr = Math.Sqrt(rng.NextDouble());
            var hx = HeartX(theta);
            var hy = HeartY(theta);
            var x = 0.5 + rr * hx * 0.30;
            var y = 0.46 - rr * hy / 17.0 * 0.40;
            var rim = rr > 0.90;
            var mix = 0.30 + rr * 0.42 + (Math.Sin(theta) * 0.5 + 0.5) * 0.16 + rng.NextDouble() * 0.16;
            PaletteColor(palette, mix, out var r, out var g, out var b);
            var highlight = rim ? 0.35 + rng.NextDouble() * 0.25 : rng.NextDouble() * 0.10;
            var hr = palette == 1 ? 1.00 : 1.00;
            var hg = palette == 1 ? 0.72 : palette == 2 ? 0.96 : 0.88;
            var hb = palette == 1 ? 0.66 : palette == 2 ? 0.72 : 0.92;
            r = SceneMath.Lerp(r, hr, highlight);
            g = SceneMath.Lerp(g, hg, highlight);
            b = SceneMath.Lerp(b, hb, highlight);
            var grain = 0.90 + rng.NextDouble() * 0.15;
            var roll = rng.NextDouble();
            points[i] = new HeartPoint
            {
                X = (float)x,
                Y = (float)y,
                R = (float)Math.Clamp(r * grain, 0, 1),
                G = (float)Math.Clamp(g * grain, 0, 1),
                B = (float)Math.Clamp(b * grain, 0, 1),
                A = (float)(0.52 + 0.34 * rr + rng.NextDouble() * 0.10),
                Size = (float)(rim || roll < 0.08 ? 1.35 : 1.0),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Delay = (float)SceneMath.Clamp01(rr * 0.72 + rng.NextDouble() * 0.10),
                Rim = rim,
                Glyph = rim ? (roll < 0.32 ? '*' : roll < 0.66 ? '+' : '.')
                    : (roll < 0.07 ? '+' : roll < 0.32 ? ':' : '.')
            };
        }
        return points;
    }

    private static GlowPoint[] BuildGlow(int palette)
    {
        const int count = 1500;
        var rng = new Random(20260402);
        var glow = new GlowPoint[count];
        for (var i = 0; i < count; i++)
        {
            var theta = rng.NextDouble() * Math.PI * 2;
            var rr = 1.0 + Math.Pow(rng.NextDouble(), 1.4) * 0.18;
            PaletteColor(palette, 0.90, out var r, out var g, out var b);
            r = SceneMath.Lerp(r, 1.0, 0.45);
            g = SceneMath.Lerp(g, palette == 1 ? 0.78 : 0.90, 0.45);
            b = SceneMath.Lerp(b, palette == 2 ? 0.70 : 0.95, 0.45);
            glow[i] = new GlowPoint
            {
                X = (float)(0.5 + rr * HeartX(theta) * 0.30),
                Y = (float)(0.46 - rr * HeartY(theta) / 17.0 * 0.40),
                R = (float)Math.Clamp(r, 0, 1),
                G = (float)Math.Clamp(g, 0, 1),
                B = (float)Math.Clamp(b, 0, 1),
                A = (float)(0.26 + 0.30 * (1.18 - rr) / 0.18),
                Size = (float)(1.0 + 0.35 * rng.NextDouble()),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Delay = (float)((1.18 - rr) / 0.18 * 0.8 + rng.NextDouble() * 0.15),
                Glyph = rng.NextDouble() < 0.22 ? '+' : '.'
            };
        }
        return glow;
    }

    private static Dust[] BuildDust(int palette)
    {
        const int count = 600;
        var rng = new Random(20260403);
        var dust = new Dust[count];
        for (var i = 0; i < count; i++)
        {
            PaletteColor(palette, 0.65 + 0.30 * rng.NextDouble(), out var r, out var g, out var b);
            var roll = rng.NextDouble();
            dust[i] = new Dust
            {
                X = (float)(0.16 + rng.NextDouble() * 0.68),
                Y = (float)(0.10 + rng.NextDouble() * 0.80),
                R = (float)Math.Clamp(SceneMath.Lerp(r, 1.0, 0.35), 0, 1),
                G = (float)Math.Clamp(SceneMath.Lerp(g, 1.0, 0.35), 0, 1),
                B = (float)Math.Clamp(SceneMath.Lerp(b, 1.0, 0.35), 0, 1),
                BaseAlpha = (float)(0.26 + 0.34 * rng.NextDouble()),
                Speed = (float)(0.40 + 0.90 * rng.NextDouble()),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Size = (float)(1.0 + 0.3 * rng.NextDouble()),
                Glyph = roll < 0.55 ? '.' : roll < 0.86 ? '+' : '*'
            };
        }
        return dust;
    }

    public void Update(double time, ScenePointBuffer buffer)
    {
        time *= _speed;
        buffer.Clear();
        var outlineE = Timeline.Eased("outline", time);
        var fillE = Timeline.Eased("fill", time);
        var glowE = Timeline.Eased("glow", time);
        var beatRaw = Math.Sin(time * 2.7);
        var beat = beatRaw > 0 ? beatRaw * beatRaw : 0;
        var scale = 1.0 + (0.022 + 0.030 * beat) * _pulse;
        var bob = Math.Sin(time * 1.3) * 0.005;

        for (var i = 0; i < _heart.Length; i++)
        {
            ref readonly var pt = ref _heart[i];
            var phaseE = pt.Rim ? outlineE : fillE;
            var delay = pt.Rim ? pt.Delay * 0.35 : pt.Delay;
            var reveal = SceneMath.Clamp01((phaseE - delay) / 0.22);
            if (reveal <= 0.002)
                continue;
            var twinkle = 0.86 + 0.14 * Math.Sin(time * 1.9 + pt.Phase);
            var alpha = pt.A * reveal * twinkle;
            if (alpha <= 0.004)
                continue;
            var x = 0.5 + (pt.X - 0.5) * scale;
            var y = 0.46 + (pt.Y - 0.46) * scale + bob;
            buffer.Add(x, y, 0.6, pt.R, pt.G, pt.B, alpha, pt.Size, pt.Glyph);
        }

        if (glowE > 0.001)
        {
            for (var i = 0; i < _glow.Length; i++)
            {
                ref readonly var pt = ref _glow[i];
                var reveal = SceneMath.Clamp01((glowE - pt.Delay) / 0.30);
                if (reveal <= 0.002)
                    continue;
                var twinkle = 0.55 + 0.45 * Math.Sin(time * 1.6 + pt.Phase);
                var alpha = pt.A * reveal * (0.55 + 0.45 * twinkle);
                if (alpha <= 0.004)
                    continue;
                var x = 0.5 + (pt.X - 0.5) * scale;
                var y = 0.46 + (pt.Y - 0.46) * scale + bob;
                buffer.Add(x, y, 0.4, pt.R, pt.G, pt.B, alpha, pt.Size, pt.Glyph);
            }
        }

        if (glowE > 0.001)
        {
            for (var i = 0; i < _dust.Length; i++)
            {
                ref readonly var s = ref _dust[i];
                var twinkle = Math.Pow(Math.Max(0, Math.Sin(time * s.Speed * 2.0 + s.Phase)), 2);
                var alpha = s.BaseAlpha * glowE * (0.12 + 0.88 * twinkle);
                if (alpha <= 0.01)
                    continue;
                var x = s.X + Math.Sin(time * 0.5 * s.Speed + s.Phase) * 0.016;
                var y = s.Y + Math.Cos(time * 0.38 * s.Speed + s.Phase * 1.7) * 0.014 + bob;
                buffer.Add(x, y, 1.0, s.R, s.G, s.B, alpha, s.Size, s.Glyph);
            }
        }
    }
}
