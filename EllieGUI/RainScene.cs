namespace EllieGUI;

/// <summary>
/// A rainy window: soft clouds gather, diagonal rain streaks fall, puddle
/// rings ripple at the bottom and fine mist twinkles. Intensity, palette and
/// speed are mood-driven parameters.
/// </summary>
public sealed class RainScene : IProceduralScene
{
    private struct CloudPoint
    {
        public float X;
        public float Y;
        public float R;
        public float G;
        public float B;
        public float A;
        public float Size;
        public float Phase;
        public char Glyph;
    }

    private struct Drop
    {
        public float X;
        public float Phase;
        public float Speed;
        public float Length;
        public float R;
        public float G;
        public float B;
        public float A;
        public float Size;
        public float Tilt;
        public char Glyph;
    }

    private struct Ripple
    {
        public float CX;
        public float CY;
        public float MaxRadius;
        public float Period;
        public float Phase;
        public float R;
        public float G;
        public float B;
        public float A;
    }

    private struct Mist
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

    private readonly CloudPoint[] _cloud;
    private readonly Drop[] _drops;
    private readonly Ripple[] _ripples;
    private readonly Mist[] _mist;
    private readonly double _speed;
    private readonly double _intensity;

    private const int RippleSegments = 110;

    public RainScene(SceneParams? parameters = null)
    {
        _speed = parameters?.GetClamped("speed", 1.0, 0.3, 2.5) ?? 1.0;
        _intensity = parameters?.GetClamped("intensity", 1.0, 0.2, 2.0) ?? 1.0;
        var palette = Math.Clamp(parameters?.GetInt("palette", 0) ?? 0, 0, 1);

        Timeline = new SceneTimeline();
        Timeline.Add("clouds", 0.0, 1.2, SceneEasing.EaseOutCubic);
        Timeline.Add("rain", 0.5, 1.6, SceneEasing.EaseInOutCubic);
        Timeline.Add("ripples", 1.5, 1.4, SceneEasing.EaseOutCubic);
        Timeline.Add("drift", 2.8, 1.2, SceneEasing.EaseInOutSine);
        Duration = Math.Max(4.4, Timeline.Duration) / _speed;

        _cloud = BuildCloud(palette);
        _drops = BuildDrops(palette);
        _ripples = BuildRipples(palette);
        _mist = BuildMist(palette);
        PointCount = _cloud.Length + _drops.Length * 2
            + _ripples.Length * RippleSegments + _mist.Length;
    }

    public string Name => "rain";
    public double Duration { get; }
    public SceneTimeline Timeline { get; }
    public int PointCount { get; }

    private static CloudPoint[] BuildCloud(int palette)
    {
        const int count = 9000;
        var rng = new Random(20260501);
        var points = new CloudPoint[count];
        double[] centersX = { 0.14, 0.30, 0.46, 0.62, 0.78, 0.90 };
        double[] centersY = { 0.17, 0.12, 0.10, 0.11, 0.13, 0.18 };
        double[] radiiX = { 0.13, 0.17, 0.20, 0.18, 0.16, 0.11 };
        double[] radiiY = { 0.065, 0.080, 0.095, 0.085, 0.075, 0.060 };
        for (var i = 0; i < count; i++)
        {
            var k = i % centersX.Length;
            var angle = rng.NextDouble() * Math.PI * 2;
            var rr = Math.Pow(rng.NextDouble(), 0.55);
            var x = centersX[k] + Math.Cos(angle) * rr * radiiX[k];
            var y = centersY[k] + Math.Sin(angle) * rr * radiiY[k] - rr * 0.012;
            y = Math.Max(0.035, y);
            var shade = 0.62 + rng.NextDouble() * 0.38 - rr * 0.16;
            var roll = rng.NextDouble();
            double r, g, b;
            if (palette == 1)
            {
                if (roll < 0.45) { r = 0.30; g = 0.45; b = 0.62; }
                else if (roll < 0.80) { r = 0.40; g = 0.58; b = 0.72; }
                else { r = 0.20; g = 0.31; b = 0.48; }
            }
            else
            {
                if (roll < 0.45) { r = 0.38; g = 0.48; b = 0.62; }
                else if (roll < 0.80) { r = 0.54; g = 0.64; b = 0.78; }
                else { r = 0.25; g = 0.33; b = 0.47; }
            }
            points[i] = new CloudPoint
            {
                X = (float)Math.Clamp(x, 0.02, 0.98),
                Y = (float)y,
                R = (float)Math.Clamp(r * shade, 0, 1),
                G = (float)Math.Clamp(g * shade, 0, 1),
                B = (float)Math.Clamp(b * shade, 0, 1),
                A = (float)(0.30 + 0.30 * rng.NextDouble() + (1 - rr) * 0.10),
                Size = (float)(1.0 + (rr < 0.4 ? 0.25 : 0.0)),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Glyph = rng.NextDouble() < 0.20 ? ':' : '.'
            };
        }
        return points;
    }

    private static Drop[] BuildDrops(int palette)
    {
        const int count = 7000;
        var rng = new Random(20260502);
        var drops = new Drop[count];
        for (var i = 0; i < count; i++)
        {
            var roll = rng.NextDouble();
            double r, g, b;
            if (palette == 1)
            {
                if (roll < 0.55) { r = 0.52; g = 0.76; b = 0.92; }
                else if (roll < 0.85) { r = 0.68; g = 0.88; b = 0.98; }
                else { r = 0.40; g = 0.64; b = 0.82; }
            }
            else
            {
                if (roll < 0.55) { r = 0.62; g = 0.74; b = 0.92; }
                else if (roll < 0.85) { r = 0.80; g = 0.88; b = 1.00; }
                else { r = 0.48; g = 0.60; b = 0.80; }
            }
            var shade = 0.72 + rng.NextDouble() * 0.28;
            drops[i] = new Drop
            {
                X = (float)(0.03 + rng.NextDouble() * 0.94),
                Phase = (float)rng.NextDouble(),
                Speed = (float)(0.30 + rng.NextDouble() * 0.35),
                Length = (float)(0.020 + rng.NextDouble() * 0.035),
                R = (float)Math.Clamp(r * shade, 0, 1),
                G = (float)Math.Clamp(g * shade, 0, 1),
                B = (float)Math.Clamp(b * shade, 0, 1),
                A = (float)(0.16 + rng.NextDouble() * 0.30),
                Size = 1.0f,
                Tilt = (float)(-0.010 + rng.NextDouble() * 0.020),
                Glyph = rng.NextDouble() < 0.35 ? ':' : '.'
            };
        }
        return drops;
    }

    private static Ripple[] BuildRipples(int palette)
    {
        const int count = 28;
        var rng = new Random(20260503);
        var ripples = new Ripple[count];
        for (var i = 0; i < count; i++)
        {
            double r, g, b;
            if (palette == 1) { r = 0.66; g = 0.88; b = 0.96; }
            else { r = 0.74; g = 0.86; b = 1.00; }
            ripples[i] = new Ripple
            {
                CX = (float)(0.09 + rng.NextDouble() * 0.82),
                CY = (float)(0.86 + rng.NextDouble() * 0.09),
                MaxRadius = (float)(0.022 + rng.NextDouble() * 0.020),
                Period = (float)(1.8 + rng.NextDouble() * 0.9),
                Phase = (float)rng.NextDouble(),
                R = (float)r,
                G = (float)g,
                B = (float)b,
                A = (float)(0.34 + rng.NextDouble() * 0.30)
            };
        }
        return ripples;
    }

    private static Mist[] BuildMist(int palette)
    {
        const int count = 1500;
        var rng = new Random(20260504);
        var mist = new Mist[count];
        for (var i = 0; i < count; i++)
        {
            double r, g, b;
            if (palette == 1) { r = 0.66; g = 0.84; b = 0.92; }
            else { r = 0.76; g = 0.84; b = 0.98; }
            mist[i] = new Mist
            {
                X = (float)(0.04 + rng.NextDouble() * 0.92),
                Y = (float)(0.20 + rng.NextDouble() * 0.66),
                R = (float)r,
                G = (float)g,
                B = (float)b,
                BaseAlpha = (float)(0.07 + 0.12 * rng.NextDouble()),
                Speed = (float)(0.35 + 0.80 * rng.NextDouble()),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Size = (float)(1.0 + 0.3 * rng.NextDouble()),
                Glyph = rng.NextDouble() < 0.30 ? '+' : '.'
            };
        }
        return mist;
    }

    public void Update(double time, ScenePointBuffer buffer)
    {
        time *= _speed;
        buffer.Clear();
        var cloudE = Timeline.Eased("clouds", time);
        var rainE = Timeline.Eased("rain", time);
        var rippleE = Timeline.Eased("ripples", time);

        var cloudDrift = Math.Min(0.010, 0.004 + 0.006 * _intensity);
        for (var i = 0; i < _cloud.Length; i++)
        {
            ref readonly var pt = ref _cloud[i];
            if (cloudE <= 0.002)
                continue;
            var reveal = SceneMath.Clamp01(cloudE * 1.2 - (pt.Y / 0.25) * 0.25);
            var twinkle = 0.86 + 0.14 * Math.Sin(time * 0.9 + pt.Phase);
            var alpha = pt.A * reveal * twinkle;
            if (alpha <= 0.004)
                continue;
            var x = pt.X + Math.Sin(time * 0.22 + pt.Phase) * cloudDrift;
            var y = pt.Y + Math.Cos(time * 0.30 + pt.Phase * 0.7) * 0.002;
            buffer.Add(x, y, 0.25, pt.R, pt.G, pt.B, alpha, pt.Size, pt.Glyph);
        }

        if (rainE > 0.001)
        {
            var extraLen = Math.Clamp(_intensity - 0.5, 0, 1.5) * 0.020;
            var alphaBoost = Math.Clamp(0.55 + 0.35 * _intensity, 0.45, 1.10);
            for (var i = 0; i < _drops.Length; i++)
            {
                ref readonly var d = ref _drops[i];
                var local = (d.Phase + time * d.Speed) % 1.0;
                if (local < 0)
                    local += 1.0;
                var y = 0.14 + local * 0.82;
                var x = Math.Clamp(d.X + (local - 0.5) * 0.020, 0.010, 0.990);
                var topFade = SceneMath.SmoothStep(SceneMath.Clamp01((y - 0.14) / 0.08));
                var bottomFade = SceneMath.SmoothStep(SceneMath.Clamp01((0.97 - y) / 0.05));
                var flicker = 0.80 + 0.20 * Math.Sin(time * 2.1 + d.Phase * 23.0);
                var alpha = d.A * rainE * topFade * bottomFade * flicker * alphaBoost;
                if (alpha <= 0.004)
                    continue;
                var y2 = y - (d.Length + extraLen);
                var x2 = Math.Clamp(x - d.Tilt * (d.Length + extraLen) / 0.03, 0.006, 0.994);
                var y2Clamped = Math.Max(0.010, y2);
                buffer.Add(x, y, 0.55, d.R, d.G, d.B, alpha, d.Size, d.Glyph);
                buffer.Add(x2, y2Clamped, 0.50, d.R, d.G, d.B, alpha * 0.62, d.Size, d.Glyph);
            }
        }

        if (rippleE > 0.001)
        {
            for (var r = 0; r < _ripples.Length; r++)
            {
                ref readonly var ripple = ref _ripples[r];
                var age = ((time / ripple.Period) + ripple.Phase) % 1.0;
                if (age < 0)
                    age += 1.0;
                var fade = SceneMath.SmoothStep(SceneMath.Clamp01(age / 0.08))
                    * SceneMath.SmoothStep(SceneMath.Clamp01((1 - age) / 0.25));
                var reveal = SceneMath.Clamp01(rippleE * 1.4 - (r / (double)_ripples.Length) * 0.4);
                var radius = ripple.MaxRadius * (0.18 + 0.82 * age);
                var alpha = ripple.A * fade * reveal * Math.Clamp(_intensity, 0.5, 1.3);
                if (alpha <= 0.004)
                    continue;
                for (var j = 0; j < RippleSegments; j++)
                {
                    var angle = j / (double)RippleSegments * Math.PI * 2;
                    var x = ripple.CX + Math.Cos(angle) * radius;
                    var y = ripple.CY + Math.Sin(angle) * radius * 0.34;
                    buffer.Add(x, y, 0.70, ripple.R, ripple.G, ripple.B, alpha, 1.0, '.');
                }
            }
        }

        var mistAppear = SceneMath.SmoothStep(SceneMath.Clamp01((time - 0.8) / 2.4));
        if (mistAppear > 0.001)
        {
            for (var i = 0; i < _mist.Length; i++)
            {
                ref readonly var s = ref _mist[i];
                var twinkle = Math.Pow(Math.Max(0, Math.Sin(time * s.Speed * 1.8 + s.Phase)), 2);
                var alpha = s.BaseAlpha * mistAppear * (0.12 + 0.88 * twinkle);
                if (alpha <= 0.01)
                    continue;
                var x = s.X + Math.Sin(time * 0.4 * s.Speed + s.Phase) * 0.012;
                var y = s.Y + Math.Cos(time * 0.3 * s.Speed + s.Phase * 1.5) * 0.014;
                buffer.Add(x, y, 1.0, s.R, s.G, s.B, alpha, s.Size, s.Glyph);
            }
        }
    }
}
