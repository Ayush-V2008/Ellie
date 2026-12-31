namespace EllieGUI;

/// <summary>
/// A swaying tree: trunk and branches grow, leaf clusters open into a canopy,
/// blossoms appear when the bloom parameter is high, and loose leaves drift
/// down after the canopy settles. Greens, autumn colours and blossoms vary.
/// </summary>
public sealed class TreeScene : IProceduralScene
{
    private struct WoodPoint
    {
        public float S;
        public float X;
        public float Y;
        public float R;
        public float G;
        public float B;
        public float A;
        public float Phase;
        public char Glyph;
    }

    private struct CanopyPoint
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
        public bool Blossom;
        public char Glyph;
    }

    private struct FallPoint
    {
        public int Leaf;
        public float Dx;
        public float Dy;
        public float R;
        public float G;
        public float B;
        public float A;
        public float Phase;
        public char Glyph;
    }

    private struct FallLeaf
    {
        public double StartTime;
        public double Period;
        public double StartX;
        public double StartY;
        public double DriftX;
        public double DriftY;
        public double Phase;
        public double Spin;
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

    private readonly WoodPoint[] _trunk;
    private readonly WoodPoint[] _branches;
    private readonly CanopyPoint[] _canopy;
    private readonly FallPoint[] _fallPoints;
    private readonly FallLeaf[] _fallLeaves;
    private readonly Dust[] _dust;
    private readonly double _speed;
    private readonly double _bloom;

    public TreeScene(SceneParams? parameters = null)
    {
        _speed = parameters?.GetClamped("speed", 1.0, 0.3, 2.5) ?? 1.0;
        _bloom = parameters?.GetClamped("bloom", 0.4, 0.0, 1.0) ?? 0.4;
        var palette = Math.Clamp(parameters?.GetInt("palette", 0) ?? 0, 0, 2);

        Timeline = new SceneTimeline();
        Timeline.Add("trunk", 0.0, 1.5, SceneEasing.EaseOutCubic);
        Timeline.Add("branches", 0.8, 1.5, SceneEasing.EaseInOutCubic);
        Timeline.Add("canopy", 1.5, 2.4, SceneEasing.EaseInOutCubic);
        Timeline.Add("bloom", 2.5, 2.0, SceneEasing.EaseOutCubic);
        Timeline.Add("fall", 4.2, 1.4, SceneEasing.Linear);
        Duration = Math.Max(6.2, Timeline.Duration) / _speed;

        _trunk = BuildTrunk(out var branchList);
        _branches = branchList;
        _canopy = BuildCanopy(palette);
        _fallLeaves = BuildFallLeaves(palette, out var fallPoints);
        _fallPoints = fallPoints;
        _dust = BuildDust(palette);
        PointCount = _trunk.Length + _branches.Length + _canopy.Length
            + _fallPoints.Length + _dust.Length;
    }

    public string Name => "tree";
    public double Duration { get; }
    public SceneTimeline Timeline { get; }
    public int PointCount { get; }

    private static WoodPoint[] BuildTrunk(out WoodPoint[] branches)
    {
        const int trunkCount = 2200;
        var rng = new Random(20260301);
        var list = new List<WoodPoint>(trunkCount);
        for (var i = 0; i < trunkCount; i++)
        {
            var s = Math.Pow(rng.NextDouble(), 0.85);
            var y = SceneMath.Lerp(0.90, 0.34, s);
            var halfWidth = SceneMath.Lerp(0.046, 0.016, s);
            var offset = (rng.NextDouble() * 2 - 1) * halfWidth;
            var x = 0.5 + offset + Math.Sin(s * 3.1) * 0.010;
            var light = 0.55 + 0.35 * (offset / halfWidth * -0.6 + 0.5) + rng.NextDouble() * 0.12;
            list.Add(new WoodPoint
            {
                S = (float)s,
                X = (float)x,
                Y = (float)y,
                R = (float)Math.Clamp(0.40 * light, 0, 1),
                G = (float)Math.Clamp(0.28 * light, 0, 1),
                B = (float)Math.Clamp(0.16 * light, 0, 1),
                A = (float)(0.72 + 0.20 * light),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Glyph = rng.NextDouble() < 0.35 ? ':' : '.'
            });
        }

        const int branchCount = 18;
        const int perBranch = 100;
        var branchList = new List<WoodPoint>(branchCount * perBranch);
        for (var b = 0; b < branchCount; b++)
        {
            var baseS = 0.24 + 0.68 * ((b + 0.5) / branchCount);
            var side = b % 2 == 0 ? 1.0 : -1.0;
            var baseY = 0.90 + (0.34 - 0.90) * baseS;
            var baseX = 0.5 + Math.Sin(baseS * 3.1) * 0.010;
            var length = 0.10 + 0.12 * rng.NextDouble();
            var rise = 0.06 + 0.12 * rng.NextDouble();
            for (var j = 0; j < perBranch; j++)
            {
                var t = j / (double)(perBranch - 1);
                var along = t * t * 0.4 + t * 0.6;
                var width = 0.007 * (1 - 0.6 * t);
                var px = baseX + side * along * length + (rng.NextDouble() * 2 - 1) * width;
                var py = baseY - along * rise - along * along * 0.02 + (rng.NextDouble() * 2 - 1) * width;
                var shade = 0.55 + rng.NextDouble() * 0.30;
                branchList.Add(new WoodPoint
                {
                    S = (float)t,
                    X = (float)Math.Clamp(px, 0.16, 0.84),
                    Y = (float)Math.Clamp(py, 0.14, 0.86),
                    R = (float)Math.Clamp(0.36 * shade, 0, 1),
                    G = (float)Math.Clamp(0.25 * shade, 0, 1),
                    B = (float)Math.Clamp(0.14 * shade, 0, 1),
                    A = (float)(0.66 + 0.20 * shade),
                    Phase = (float)(rng.NextDouble() * Math.PI * 2),
                    Glyph = rng.NextDouble() < 0.25 ? ':' : '.'
                });
            }
        }
        branches = branchList.ToArray();
        return list.ToArray();
    }

    private CanopyPoint[] BuildCanopy(int palette)
    {
        const int clusters = 24;
        const int perCluster = 1000;
        var rng = new Random(20260302);
        var list = new List<CanopyPoint>(clusters * perCluster);
        for (var k = 0; k < clusters; k++)
        {
            var angle = k * 2.399963;
            var ring = Math.Sqrt((k + 0.5) / clusters) * 0.95;
            var cx = 0.5 + Math.Cos(angle) * ring * 0.30;
            var cy = 0.30 + Math.Sin(angle) * ring * 0.19;
            var clusterDelay = 0.08 + (k / (double)clusters) * 0.72;
            for (var i = 0; i < perCluster; i++)
            {
                var rr = Math.Sqrt(rng.NextDouble());
                var theta = rng.NextDouble() * Math.PI * 2;
                var x = cx + Math.Cos(theta) * rr * 0.085;
                var y = cy + Math.Sin(theta) * rr * 0.072;
                if (x < 0.06 || x > 0.94 || y < 0.03 || y > 0.60)
                    continue;
                var foliage = rng.NextDouble();
                var blossomChance = palette == 2 ? Math.Max(0.30, _bloom * 0.62) : _bloom * 0.30;
                var isBlossom = foliage < blossomChance;
                var roll = rng.NextDouble();
                double r, g, b;
                if (isBlossom)
                {
                    if (roll < 0.45) { r = 1.00; g = 0.62; b = 0.76; }
                    else if (roll < 0.75) { r = 1.00; g = 0.84; b = 0.90; }
                    else { r = 0.98; g = 0.94; b = 0.98; }
                }
                else if (palette == 1)
                {
                    if (roll < 0.45) { r = 0.90; g = 0.48; b = 0.14; }
                    else if (roll < 0.75) { r = 0.96; g = 0.74; b = 0.24; }
                    else { r = 0.76; g = 0.30; b = 0.12; }
                }
                else
                {
                    if (roll < 0.45) { r = 0.20; g = 0.62; b = 0.27; }
                    else if (roll < 0.75) { r = 0.30; g = 0.74; b = 0.33; }
                    else { r = 0.14; g = 0.47; b = 0.23; }
                }
                var shade = 0.70 + rng.NextDouble() * 0.35;
                list.Add(new CanopyPoint
                {
                    X = (float)x,
                    Y = (float)y,
                    R = (float)Math.Clamp(r * shade, 0, 1),
                    G = (float)Math.Clamp(g * shade, 0, 1),
                    B = (float)Math.Clamp(b * shade, 0, 1),
                    A = (float)(isBlossom ? 0.72 + rng.NextDouble() * 0.22 : 0.55 + rng.NextDouble() * 0.30),
                    Size = (float)(isBlossom ? 1.30 : (rng.NextDouble() < 0.16 ? 1.25 : 1.0)),
                    Phase = (float)(rng.NextDouble() * Math.PI * 2),
                    Delay = (float)Math.Clamp(clusterDelay + rr * 0.16, 0, 0.99),
                    Blossom = isBlossom,
                    Glyph = isBlossom ? (rng.NextDouble() < 0.5 ? '+' : '.')
                        : (rng.NextDouble() < 0.10 ? '+' : rng.NextDouble() < 0.35 ? ':' : '.')
                });
            }
        }
        return list.ToArray();
    }

    private FallLeaf[] BuildFallLeaves(int palette, out FallPoint[] fallPoints)
    {
        var rng = new Random(20260303);
        const int leafCount = 14;
        const int perLeaf = 80;
        var leaves = new FallLeaf[leafCount];
        var list = new List<FallPoint>(leafCount * perLeaf);
        for (var i = 0; i < leafCount; i++)
        {
            var startX = 0.26 + rng.NextDouble() * 0.48;
            var startY = 0.25 + rng.NextDouble() * 0.20;
            leaves[i] = new FallLeaf
            {
                StartTime = 4.2 + i * 0.34,
                Period = 4.0 + (i % 3) * 0.45,
                StartX = startX,
                StartY = startY,
                DriftX = (i % 2 == 0 ? 1 : -1) * (0.06 + rng.NextDouble() * 0.06),
                DriftY = 0.34 + rng.NextDouble() * 0.10,
                Phase = rng.NextDouble() * Math.PI * 2,
                Spin = (2.2 + rng.NextDouble() * 2.0) * (i % 2 == 0 ? 1 : -1)
            };
            var isBlossom = palette == 2 && _bloom > 0.55 && i % 3 == 0;
            double r, g, b;
            if (isBlossom) { r = 1.00; g = 0.62; b = 0.76; }
            else if (palette == 1) { r = 0.92; g = 0.50; b = 0.16; }
            else { r = 0.28 + rng.NextDouble() * 0.12; g = 0.64 + rng.NextDouble() * 0.12; b = 0.26; }
            for (var j = 0; j < perLeaf; j++)
            {
                var dx = (rng.NextDouble() * 2 - 1) * 0.016;
                var dy = (rng.NextDouble() * 2 - 1) * 0.011;
                if (Math.Abs(dx) / 0.016 + Math.Abs(dy) / 0.011 > 1.05)
                    continue;
                var shade = 0.78 + rng.NextDouble() * 0.32;
                list.Add(new FallPoint
                {
                    Leaf = i,
                    Dx = (float)(dx + Math.Sign(dx) * 0.004),
                    Dy = (float)dy,
                    R = (float)Math.Clamp(r * shade, 0, 1),
                    G = (float)Math.Clamp(g * shade, 0, 1),
                    B = (float)Math.Clamp(b * shade, 0, 1),
                    A = (float)(0.70 + rng.NextDouble() * 0.24),
                    Phase = (float)(rng.NextDouble() * Math.PI * 2),
                    Glyph = rng.NextDouble() < 0.25 ? '+' : '.'
                });
            }
        }
        fallPoints = list.ToArray();
        return leaves;
    }

    private static Dust[] BuildDust(int palette)
    {
        const int count = 380;
        var rng = new Random(20260304);
        var dust = new Dust[count];
        for (var i = 0; i < count; i++)
        {
            double r, g, b;
            switch (i % 4)
            {
                case 0: r = 1.00; g = 0.90; b = 0.60; break;
                case 1: r = 1.00; g = 0.78; b = 0.88; break;
                case 2: r = 0.82; g = 0.95; b = 0.86; break;
                default: r = palette == 1 ? 0.98 : 0.76; g = palette == 1 ? 0.70 : 0.90; b = palette == 1 ? 0.34 : 0.78; break;
            }
            dust[i] = new Dust
            {
                X = (float)(0.16 + rng.NextDouble() * 0.68),
                Y = (float)(0.07 + rng.NextDouble() * 0.48),
                R = (float)r,
                G = (float)g,
                B = (float)b,
                BaseAlpha = (float)(0.28 + 0.36 * rng.NextDouble()),
                Speed = (float)(0.40 + 0.80 * rng.NextDouble()),
                Phase = (float)(rng.NextDouble() * Math.PI * 2),
                Size = (float)(1.0 + 0.3 * rng.NextDouble()),
                Glyph = rng.NextDouble() < 0.35 ? '+' : '.'
            };
        }
        return dust;
    }

    public void Update(double time, ScenePointBuffer buffer)
    {
        time *= _speed;
        buffer.Clear();
        var trunkE = Timeline.Eased("trunk", time);
        var branchesE = Timeline.Eased("branches", time);
        var canopyE = Timeline.Eased("canopy", time);
        var bloomE = Timeline.Eased("bloom", time);
        var swayAmp = 0.0055 * (0.35 + 0.65 * SceneMath.SmoothStep(canopyE));
        double SwayX(double x, double y)
            => x + Math.Sin(time * 0.85 + y * 6.0 + x * 3.0) * swayAmp * (1.15 - y);

        for (var i = 0; i < _trunk.Length; i++)
        {
            ref readonly var pt = ref _trunk[i];
            if (pt.S > trunkE + 0.005)
                continue;
            var alpha = pt.A * SceneMath.Clamp01((trunkE - pt.S) / 0.06);
            if (alpha <= 0.004)
                continue;
            var x = pt.X + Math.Sin(time * 0.7 + pt.Phase) * 0.0015 * pt.S;
            buffer.Add(x, pt.Y, 0.2, pt.R, pt.G, pt.B, alpha, 1.0, pt.Glyph);
        }

        for (var i = 0; i < _branches.Length; i++)
        {
            ref readonly var pt = ref _branches[i];
            if (pt.S > branchesE + 0.005)
                continue;
            var alpha = pt.A * SceneMath.Clamp01((branchesE - pt.S) / 0.08);
            if (alpha <= 0.004)
                continue;
            buffer.Add(SwayX(pt.X, pt.Y), pt.Y, 0.3, pt.R, pt.G, pt.B, alpha, 1.0, pt.Glyph);
        }

        for (var i = 0; i < _canopy.Length; i++)
        {
            ref readonly var pt = ref _canopy[i];
            var phaseE = pt.Blossom ? bloomE : canopyE;
            var reveal = SceneMath.Clamp01((phaseE - pt.Delay) / 0.22);
            if (reveal <= 0.002)
                continue;
            var twinkle = 0.86 + 0.14 * Math.Sin(time * 1.25 + pt.Phase);
            var alpha = pt.A * reveal * twinkle;
            if (alpha <= 0.004)
                continue;
            buffer.Add(SwayX(pt.X, pt.Y), pt.Y, pt.Blossom ? 0.55 : 0.5,
                pt.R, pt.G, pt.B, alpha, pt.Size, pt.Glyph);
        }

        for (var p = 0; p < _fallLeaves.Length; p++)
        {
            ref readonly var leaf = ref _fallLeaves[p];
            if (time < leaf.StartTime)
                continue;
            var cycle = (time - leaf.StartTime) % leaf.Period;
            var age = cycle / leaf.Period;
            var fade = SceneMath.SmoothStep(SceneMath.Clamp01(age / 0.08))
                * SceneMath.SmoothStep(SceneMath.Clamp01((1 - age) / 0.14));
            if (fade <= 0.004)
                continue;
            var cx = leaf.StartX + Math.Sin(age * Math.PI * 2.3 + leaf.Phase) * 0.028
                + age * leaf.DriftX;
            var cy = leaf.StartY + age * leaf.DriftY + age * age * 0.02;
            var angle = leaf.Phase * 0.2 + age * leaf.Spin;
            var ca = Math.Cos(angle);
            var sa = Math.Sin(angle);
            for (var i = 0; i < _fallPoints.Length; i++)
            {
                ref readonly var pt = ref _fallPoints[i];
                if (pt.Leaf != p)
                    continue;
                var px = cx + pt.Dx * ca - pt.Dy * sa;
                var py = cy + pt.Dx * sa + pt.Dy * ca;
                var twinkle = 0.85 + 0.15 * Math.Sin(time * 1.6 + pt.Phase);
                buffer.Add(px, py, 0.8, pt.R, pt.G, pt.B, pt.A * fade * twinkle, 1.0, pt.Glyph);
            }
        }

        var dustAppear = SceneMath.SmoothStep(SceneMath.Clamp01((time - 1.2) / 3.0));
        if (dustAppear > 0.001)
        {
            for (var i = 0; i < _dust.Length; i++)
            {
                ref readonly var s = ref _dust[i];
                var twinkle = Math.Pow(Math.Max(0, Math.Sin(time * s.Speed * 1.8 + s.Phase)), 2);
                var alpha = s.BaseAlpha * dustAppear * (0.10 + 0.90 * twinkle);
                if (alpha <= 0.01)
                    continue;
                var x = s.X + Math.Sin(time * 0.55 * s.Speed + s.Phase) * 0.016;
                var y = s.Y + Math.Cos(time * 0.42 * s.Speed + s.Phase * 1.6) * 0.014;
                buffer.Add(x, y, 1.0, s.R, s.G, s.B, alpha, s.Size, s.Glyph);
            }
        }
    }
}
