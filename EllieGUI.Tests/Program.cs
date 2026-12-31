using System.IO;
using System.Windows;
using EllieGUI;

var tests = new (string Name, Action Run)[]
{
    ("parses valid lines and rejects malformed entries", ParseLines),
    ("parses art and error events from the existing log", ParsesChatLogEvents),
    ("reports successful app actions from chat exchanges", ParsesAppActions),
    ("filters by message text, role, and source", FiltersEntries),
    ("reads only complete appended lines", ReadsAppendedLines),
    ("writes UI toggle state and reflects voice changes", ReadsExternalControlChanges),
    ("repairs invalid PC Control metadata without enabling control", RepairsInvalidControlMetadata),
    ("shows the orb indicator only while enabled", ShowsIndicatorOnlyWhenEnabled),
    ("persists panel position and size", PersistsWindowBounds),
    ("stacks content above chat on all four sides", StacksContentAboveChatAllSides),
    ("shrinks above-chat content before dropping below minimum", ShrinksAboveChatContent),
    ("keeps content off the orb when chat is bottom-anchored", BottomChatAvoidsOrb),
    ("returns content to the configured orb side when chat closes", ClosedChatUsesOrbSide),
    ("keeps content inside a small work area", SmallWorkAreaStaysInside),
    ("clamps content height inside short work areas above taskbar", ShortWorkAreaClampsHeight),
    ("fallback never overlaps chat or orb when the top edge is tight", TightTopEdgeNeverOverlaps),
    ("procedural bouquet timeline and point budget are valid", BouquetTimelineAndBudget),
    ("procedural bouquet animates through every phase within panel bounds", BouquetPhasesAndBounds),
    ("procedural scene registry resolves reusable scene names", ProceduralSceneRegistryTests),
    ("procedural scenes keep the point budget and stay in panel bounds", AllScenesBudgetAndBounds),
    ("procedural scene parameters animate safely within ranges", SceneParameterRanges)
};

foreach (var (name, run) in tests)
{
    run();
    Console.WriteLine($"PASS {name}");
}

static void ParseLines()
{
    var entry = ChatHistoryStore.ParseLine(
        """{"ts":"2026-12-29T12:30:00Z","role":"you","text":"Hello","source":"typed"}""");
    Assert(entry is not null && entry.Role == "you" && entry.Text == "Hello", "valid line not parsed");
    Assert(ChatHistoryStore.ParseLine("not json") is null, "malformed line was accepted");
    Assert(ChatHistoryStore.ParseLine(
        """{"ts":"2026-12-29T12:30:00Z","role":"other","text":"Hello","source":"typed"}""") is null,
        "unsupported role was accepted");
}

static void ParsesChatLogEvents()
{
    var parser = new ChatLogEventParser();
    Assert(parser.ParseLogLine(
        "2026-12-31 12:30:00 INFO assistant: SCENE_PICK mood=happy scene=heart comfort=False")
        == "Art created · Heart · Happy", "scene event should retain its mood");
    Assert(parser.ParseLogLine(
        "2026-12-31 12:30:01 INFO assistant: ART_DRAW_START mood=playful topic='little star' big=False")
        is null, "draw start should wait for the art result");
    Assert(parser.ParseLogLine(
        "2026-12-31 12:30:02 INFO assistant: ART_GENERATED source=gemini_generated mood=playful big=False")
        == "Art created · little star · Playful", "draw result should include topic and mood");
    Assert(parser.ParseLogLine(
        "2026-12-31 12:30:03 ERROR assistant: chat failed")
        == "Ellie error · chat failed", "error event should show its message");
    Assert(parser.ParseLogLine(
        "2026-12-31 12:30:04 INFO assistant: SCENE_SHOW name=tree")
        is null, "scene display should wait for the reply mood");
    Assert(parser.CompletePendingScene("I'm feeling sad, so I grew a tree.")
        == "Art created · Tree · Sad", "explicit scene should use the mood in its reply");
}

static void ParsesAppActions()
{
    Assert(ChatLogEventParser.ParseAppAction("open notepad", "Opening Notepad.")
        == "App opened · Notepad", "successful open should create a system line");
    Assert(ChatLogEventParser.ParseAppAction("kill notepad", "Closed Notepad.")
        == "App closed · Notepad", "successful close should create a system line");
    Assert(ChatLogEventParser.ParseAppAction("open notepad", "I couldn't find that app.")
        == "App action error · I couldn't find that app",
        "failed app action should create an error line");
    Assert(ChatLogEventParser.ParseAppAction("hello", "Hi there.") is null,
        "ordinary conversation should not create an app event");
}

static void FiltersEntries()
{
    var entries = new[]
    {
        ChatHistoryStore.ParseLine(
            """{"ts":"2026-12-29T12:30:00Z","role":"you","text":"Hello Ellie","source":"typed"}""")!,
        ChatHistoryStore.ParseLine(
            """{"ts":"2026-12-29T12:31:00Z","role":"ellie","text":"Welcome back","source":"voice"}""")!
    };

    Assert(ChatHistoryStore.Filter(entries, "HELLO").Count == 1, "text filter should ignore case");
    Assert(ChatHistoryStore.Filter(entries, "ellie").Count == 2, "role and text should be searchable");
    Assert(ChatHistoryStore.Filter(entries, "voice").Single().Role == "ellie", "source filter failed");
}

static void ReadsAppendedLines()
{
    var path = Path.Combine(Path.GetTempPath(), $"ellie-history-{Guid.NewGuid():N}.jsonl");
    try
    {
        File.WriteAllText(path,
            """{"ts":"2026-12-29T12:30:00Z","role":"you","text":"First","source":"typed"}""" + "\n");
        var store = new ChatHistoryStore(path);
        Assert(store.LoadInitial().Count == 1, "initial history was not loaded");

        File.AppendAllText(path,
            """{"ts":"2026-12-29T12:31:00Z","role":"ellie","text":"Second","source":"voice"}""" + "\n"
            + """{"ts":"2026-12-29T12:32:00Z","role":"you","text":"Partial","source":"typed"}""");
        var firstPoll = store.ReadAppended();
        Assert(firstPoll.Count == 1 && firstPoll[0].Text == "Second",
            "poll should add only complete appended lines");
        Assert(store.Entries.Count == 2, "poll replaced or duplicated prior history");

        File.AppendAllText(path, "\n");
        var secondPoll = store.ReadAppended();
        Assert(secondPoll.Count == 1 && secondPoll[0].Text == "Partial",
            "pending line should append when completed");
        Assert(store.Entries.Count == 3, "completed line was not appended");
    }
    finally
    {
        File.Delete(path);
    }
}

static void ReadsExternalControlChanges()
{
    var directory = CreateTestDirectory();
    try
    {
        var path = Path.Combine(directory, "control_state.json");
        var store = new ControlStateStore(path);
        Assert(!store.Read().Enabled, "missing state should default to off");

        var written = store.WriteFromUi(true);
        using (var document = System.Text.Json.JsonDocument.Parse(File.ReadAllText(path)))
        {
            var root = document.RootElement;
            Assert(root.GetProperty("enabled").GetBoolean(), "toggle did not write enabled state");
            Assert(root.GetProperty("changed_by").GetString() == "ui", "toggle writer was not marked UI");
            Assert(root.GetProperty("ts").ValueKind == System.Text.Json.JsonValueKind.String,
                "toggle timestamp was not written");
        }
        Assert(written.Enabled && store.Read().ChangedBy == "ui", "UI state was not readable");
        store.WriteFromUi(false);
        Assert(!store.Read().Enabled && store.Read().ChangedBy == "ui",
            "toggle did not write the disabled state");

        File.WriteAllText(path,
            """{"enabled":false,"changed_by":"voice","ts":"2026-12-29T12:30:00Z"}""");
        var external = store.Read();
        Assert(!external.Enabled && external.ChangedBy == "voice",
            "external voice change was not reflected");
    }
    finally
    {
        Directory.Delete(directory, recursive: true);
    }
}

static void RepairsInvalidControlMetadata()
{
    var directory = CreateTestDirectory();
    try
    {
        var path = Path.Combine(directory, "control_state.json");
        File.WriteAllText(path,
            """{"enabled":true,"changed_by":"startup","ts":"2026-12-29T12:30:00Z"}""");

        var repaired = new ControlStateStore(path).Read();
        Assert(!repaired.Enabled, "invalid metadata must fail closed");
        Assert(repaired.ChangedBy == "ui", "invalid metadata was not normalized to UI");
        Assert(!new ControlStateStore(path).Read().Enabled,
            "repaired state must remain disabled on disk");
    }
    finally
    {
        Directory.Delete(directory, recursive: true);
    }
}

static void ShowsIndicatorOnlyWhenEnabled()
{
    Assert(!ControlStateStore.IsIndicatorVisible(ControlStateStore.Disabled),
        "indicator should be hidden by default");
    Assert(ControlStateStore.IsIndicatorVisible(
            new ControlState(true, "voice", DateTimeOffset.UtcNow)),
        "indicator should show when enabled");
    Assert(!ControlStateStore.IsIndicatorVisible(
            new ControlState(false, "voice", DateTimeOffset.UtcNow)),
        "indicator should hide when disabled");
}

static string CreateTestDirectory()
{
    var directory = Path.Combine(Path.GetTempPath(), $"ellie-control-{Guid.NewGuid():N}");
    Directory.CreateDirectory(directory);
    return directory;
}

static void PersistsWindowBounds()
{
    var directory = CreateTestDirectory();
    try
    {
        var store = new WindowSettingsStore(Path.Combine(directory, "gui_window_settings.json"));
        Assert(store.Read() is null, "missing window settings should return defaults");
        var expected = new SavedWindowBounds(123, 234, 987, 765);
        store.Write(expected);
        Assert(store.Read() == expected, "window position or size did not round-trip");
    }
    finally
    {
        Directory.Delete(directory, recursive: true);
    }
}

static Rect WorkArea() => new(0, 0, 1536, 824);

static void StacksContentAboveChatAllSides()
{
    const double orbLeft = 733;
    const double orbTop = 678;
    var orb = new Rect(orbLeft, orbTop, ContentLayout.OrbWindowSize, ContentLayout.OrbWindowSize);
    var chats = new Dictionary<PopupPanelSide, Rect>
    {
        [PopupPanelSide.Right] = new(837, 650, 340, 140),
        [PopupPanelSide.Left] = new(383, 650, 340, 140),
        [PopupPanelSide.Top] = new(609, 526, 340, 140),
        [PopupPanelSide.Bottom] = new(609, 782, 340, 42)
    };

    foreach (var (side, chat) in chats)
    {
        var placement = ContentLayout.Place(
            WorkArea(), orbLeft, orbTop, side, chat, 340, 420);
        var bounds = placement.Bounds;
        Assert(placement.OrbAvoided, $"{side}: content overlaps orb at {bounds}");
        Assert(!bounds.IntersectsWith(chat), $"{side}: content overlaps chat at {bounds}");
        Assert(placement.ChatGapPreserved, $"{side}: 10px chat gap was not preserved");
        Assert(Math.Abs(bounds.Bottom - (chat.Top - ContentLayout.ChatStackGap)) < 0.01,
            $"{side}: content bottom {bounds.Bottom} is not 10px above chat top {chat.Top}");
        AssertInside(bounds, WorkArea(), $"{side} chat open");
        if (side == PopupPanelSide.Top)
            Assert(Math.Abs(bounds.Height - 420) < 0.01, "Top: tall content should not shrink");
    }
}

static void ShrinksAboveChatContent()
{
    var chat = new Rect(609, 320, 340, 140);
    var placement = ContentLayout.Place(
        WorkArea(), 200, 700, PopupPanelSide.Right, chat, 340, 420);
    // Space above chat = 320 - 10 - 4 = 306: taller than 260, so height is
    // clamped to the available space rather than overlapping chat.
    Assert(Math.Abs(placement.Bounds.Height - 306) < 0.01,
        $"expected 306px shrink, got {placement.Bounds.Height}");
    Assert(placement.HeightClamped, "height clamp flag missing");
    Assert(placement.ChatGapPreserved, "gap should remain 10px after shrinking");
    Assert(Math.Abs(placement.Bounds.Top - 4) < 0.01, "top should sit at work-area edge");
    Assert(Math.Abs(placement.Bounds.Bottom - 310) < 0.01, "bottom should stay 10px above chat");

    // Space above chat = 256 - 10 - 4 = 242, below the normal 260px minimum.
    // The panel must keep the gap and never overlap chat, so it may only drop
    // below 260px in this infeasible case.
    chat = new Rect(609, 256, 340, 140);
    placement = ContentLayout.Place(
        WorkArea(), 200, 700, PopupPanelSide.Right, chat, 340, 420);
    Assert(placement.ChatGapPreserved, "tight-space fallback lost the chat gap");
    Assert(!placement.Bounds.IntersectsWith(chat), "tight-space fallback overlapped chat");
    Assert(placement.Bounds.Bottom <= chat.Top - ContentLayout.ChatStackGap + 0.01,
        "content must remain above chat");
    Assert(placement.Bounds.Height <= 242.01 && placement.Bounds.Height >= 1,
        $"expected height <= 242, got {placement.Bounds.Height}");
    AssertInside(placement.Bounds, WorkArea(), "tight above-chat");
}

static void BottomChatAvoidsOrb()
{
    var chat = new Rect(609, 782, 340, 38);
    var placement = ContentLayout.Place(
        WorkArea(), 733, 678, PopupPanelSide.Bottom, chat, 340, 420);
    Assert(placement.OrbAvoided, "bottom chat placement overlaps orb");
    Assert(placement.ChatGapPreserved, "bottom chat placement lost 10px gap");
    Assert(Math.Abs(placement.Bounds.Bottom - (chat.Top - ContentLayout.ChatStackGap)) < 0.01,
        "bottom chat placement bottom edge moved");
    AssertInside(placement.Bounds, WorkArea(), "bottom chat");
}

static void ClosedChatUsesOrbSide()
{
    // Tall content needs 420px plus a 10px gap. Use an orb height where the
    // configured side fits for each orientation so every side is exercised.
    var orbYBySide = new Dictionary<PopupPanelSide, double>
    {
        [PopupPanelSide.Right] = 678,
        [PopupPanelSide.Left] = 678,
        [PopupPanelSide.Top] = 678,
        [PopupPanelSide.Bottom] = 100
    };
    foreach (var (side, orbTop) in orbYBySide)
    {
        const double orbLeft = 733;
        var orb = new Rect(orbLeft, orbTop, ContentLayout.OrbWindowSize, ContentLayout.OrbWindowSize);
        Func<Rect, bool> matches = side switch
        {
            PopupPanelSide.Right => b => Math.Abs(b.Left - (orb.Right + ContentLayout.OrbGap)) < 0.01,
            PopupPanelSide.Left => b => Math.Abs(b.Right - (orb.Left - ContentLayout.OrbGap)) < 0.01,
            PopupPanelSide.Top => b => Math.Abs(b.Bottom - (orb.Top - ContentLayout.OrbGap)) < 0.01,
            _ => b => Math.Abs(b.Top - (orb.Bottom + ContentLayout.OrbGap)) < 0.01
        };
        var placement = ContentLayout.Place(
            WorkArea(), orbLeft, orbTop, side, Rect.Empty, 340, 420);
        Assert(!placement.ChatGapPreserved, $"{side}: chat gap should be off when chat closed");
        Assert(placement.OrbAvoided && !placement.Bounds.IntersectsWith(orb),
            $"{side}: closed-chat content overlaps orb at {placement.Bounds}");
        AssertInside(placement.Bounds, WorkArea(), $"{side} closed");
        Assert(matches(placement.Bounds), $"{side}: did not use configured side at {placement.Bounds}");
    }

    // Near the right edge the configured Right side has no room, so the
    // closed-chat panel must fall back without covering the orb.
    var edgeOrb = new Rect(1420, 420, 92, 92);
    var edge = ContentLayout.Place(
        WorkArea(), edgeOrb.Left, edgeOrb.Top, PopupPanelSide.Right, Rect.Empty, 340, 420);
    Assert(edge.OrbAvoided && !edge.Bounds.IntersectsWith(edgeOrb),
        "right-edge fallback overlapped orb");
    AssertInside(edge.Bounds, WorkArea(), "right-edge fallback");
}

static void SmallWorkAreaStaysInside()
{
    var work = new Rect(0, 0, 800, 600);
    var orb = new Rect(354, 254, 92, 92);
    var chats = new[]
    {
        new Rect(458, 240, 300, 120),
        new Rect(58, 240, 284, 120),
        new Rect(250, 202, 300, 40),
        new Rect(250, 358, 300, 40)
    };
    foreach (var side in new[]
             {
                 PopupPanelSide.Left, PopupPanelSide.Right,
                 PopupPanelSide.Top, PopupPanelSide.Bottom
             })
    {
        foreach (var chat in chats)
        {
            // Skip chat positions that are themselves off-screen.
            if (chat.Right > work.Width || chat.Bottom > work.Height)
                continue;
            var placement = ContentLayout.Place(work, orb.Left, orb.Top, side, chat, 340, 420);
            AssertInside(placement.Bounds, work, $"{side} small chat={chat}");
            Assert(!placement.Bounds.IntersectsWith(chat),
                $"{side}: small work area content overlaps chat={chat} at {placement.Bounds}");
            Assert(placement.OrbAvoided && !placement.Bounds.IntersectsWith(orb),
                $"{side}: small work area content overlaps orb at {placement.Bounds}");
        }

        var closed = ContentLayout.Place(work, orb.Left, orb.Top, side, Rect.Empty, 340, 420);
        AssertInside(closed.Bounds, work, $"{side} small closed");
        Assert(closed.OrbAvoided && !closed.Bounds.IntersectsWith(orb),
            $"{side}: small closed content overlaps orb at {closed.Bounds}");
    }
}

static void ShortWorkAreaClampsHeight()
{
    // Work areas shorter than the natural 420px panel (or even shorter than
    // the 260px minimum) must still contain the content entirely, never
    // extending behind the taskbar or off the screen.
    foreach (var height in new[] { 180.0, 240.0, 300.0, 360.0 })
    {
        var work = new Rect(0, 40, 1200, height);
        var orb = new Rect(720, 40 + height - 120, 92, 92);
        foreach (var side in new[]
                 {
                     PopupPanelSide.Left, PopupPanelSide.Right,
                     PopupPanelSide.Top, PopupPanelSide.Bottom
                 })
        {
            var closed = ContentLayout.Place(work, orb.Left, orb.Top, side, Rect.Empty, 340, 420);
            AssertInside(closed.Bounds, work, $"{side} short work={height} closed");
            Assert(closed.Bounds.Bottom <= work.Bottom + 0.01,
                $"{side} short work={height}: panel crosses taskbar at {closed.Bounds}");
            var chat = new Rect(700, 40 + height - 90, 300, 40);
            var open = ContentLayout.Place(work, orb.Left, orb.Top, side, chat, 340, 420);
            AssertInside(open.Bounds, work, $"{side} short work={height} chat");
            Assert(open.Bounds.Bottom <= work.Bottom + 0.01,
                $"{side} short work={height}: chat panel crosses taskbar at {open.Bounds}");
        }
    }
}

static void TightTopEdgeNeverOverlaps()
{
    // Chat very near the top: only a sliver of room above. The fallback must
    // stay inside the work area without covering chat or orb.
    var orb = new Rect(733, 700, 92, 92);
    foreach (var chatTop in new[] { 0.0, 2.0, 12.0, 30.0, 120.0, 255.0, 256.0, 320.0 })
    {
        var chat = new Rect(837, chatTop, 340, 140);
        var placement = ContentLayout.Place(
            WorkArea(), orb.Left, orb.Top, PopupPanelSide.Right, chat, 340, 420);
        AssertInside(placement.Bounds, WorkArea(), $"chatTop={chatTop}");
        Assert(!placement.Bounds.IntersectsWith(chat),
            $"chatTop={chatTop}: overlap chat at {placement.Bounds}");
        Assert(placement.OrbAvoided && !placement.Bounds.IntersectsWith(orb),
            $"chatTop={chatTop}: overlap orb at {placement.Bounds}");
    }
}

static void BouquetTimelineAndBudget()
{
    var scene = new BouquetScene();
    Assert(scene.Name == "bouquet", "scene name");
    Assert(scene.Timeline.Phases.Count == 6, "expected six bouquet phases");
    string[] names = { "stems", "leaves", "buds", "bloom", "gather", "petals" };
    foreach (var name in names)
        Assert(scene.Timeline.Find(name) is not null, $"missing phase {name}");
    Assert(scene.Duration is >= 8.0 and <= 12.0, $"duration out of range: {scene.Duration}");
    Assert(scene.PointCount is >= 25000 and <= 40000,
        $"point budget out of range: {scene.PointCount}");
    Assert(scene.Timeline.Eased("bloom", 0) == 0, "bloom should start closed");
    Assert(scene.Timeline.Eased("bloom", scene.Duration) >= 0.999, "bloom should finish open");
    Assert(scene.Timeline.Eased("stems", scene.Duration) >= 0.999, "stems should finish grown");
    Assert(scene.Timeline.Eased("gather", scene.Duration) >= 0.999, "gather should finish");

    var buffer = new ScenePointBuffer();
    scene.Update(12.0, buffer);
    Assert(buffer.Count is >= 25000 and <= 40000,
        $"active points out of range: {buffer.Count} (total {scene.PointCount})");
    for (var i = 0; i < buffer.Count; i++)
    {
        ref var p = ref buffer.Points[i];
        Assert(float.IsFinite(p.X) && float.IsFinite(p.Y), $"non-finite point {i}");
        Assert(p.X >= -0.01f && p.X <= 1.01f && p.Y >= -0.01f && p.Y <= 1.01f,
            $"point {i} out of panel: {p.X},{p.Y}");
        Assert(p.R is >= 0 and <= 1 && p.G is >= 0 and <= 1 && p.B is >= 0 and <= 1,
            $"point {i} color out of range");
        Assert(p.A is > 0 and <= 1 && p.Size > 0, $"point {i} alpha/size invalid");
        Assert(p.Glyph is '.' or ':' or '+' or '*', $"unexpected glyph {p.Glyph}");
    }
}

static void BouquetPhasesAndBounds()
{
    var scene = new BouquetScene();
    var a = new ScenePointBuffer();
    var b = new ScenePointBuffer();
    scene.Update(0.0, a);
    Assert(a.Count == 0, "scene should start empty");
    scene.Update(2.4, a);
    var early = a.Count;
    scene.Update(5.6, b);
    var blooming = b.Count;
    Assert(early > 3000 && early < blooming,
        $"expected stems/leaves stage to grow into bloom ({early} -> {blooming})");
    var counts = new List<int>();
    for (var t = 0.0; t <= 13.0; t += 0.25)
    {
        scene.Update(t, a);
        counts.Add(a.Count);
        for (var i = 0; i < a.Count; i++)
        {
            ref var p = ref a.Points[i];
            Assert(p.X >= -0.01f && p.X <= 1.01f && p.Y >= -0.01f && p.Y <= 1.01f,
                $"t={t:0.00} point {i} out of panel: {p.X},{p.Y}");
        }
    }
    Assert(counts[^1] >= 25000, $"final idle point count too low: {counts[^1]}");

    // Same time produces deterministic geometry.
    scene.Update(6.9, a);
    scene.Update(6.9, b);
    Assert(a.Count == b.Count, "deterministic count mismatch");
    for (var i = 0; i < a.Count; i++)
    {
        Assert(Math.Abs(a.Points[i].X - b.Points[i].X) < 1e-5f
               && Math.Abs(a.Points[i].Y - b.Points[i].Y) < 1e-5f,
            $"non-deterministic point {i}");
    }
}

static void ProceduralSceneRegistryTests()
{
    foreach (var name in new[] { "bouquet", "galaxy", "tree", "heart", "rain" })
        Assert(ProceduralSceneRegistry.IsKnown(name), $"{name} should be known");
    Assert(ProceduralSceneRegistry.IsKnown(" Bouquet "), "scene names should trim/case-fold");
    Assert(!ProceduralSceneRegistry.IsKnown("unknown"), "unknown scene accepted");
    Assert(ProceduralSceneRegistry.Create("unknown") is null, "unknown scene created");
    var scene = ProceduralSceneRegistry.Create("bouquet");
    Assert(scene is BouquetScene && scene.Name == "bouquet", "bouquet scene not created");
}

static void AllScenesBudgetAndBounds()
{
    foreach (var name in ProceduralSceneRegistry.SceneNames)
    {
        var scene = ProceduralSceneRegistry.Create(name);
        Assert(scene is not null, $"{name} scene not created");
        Assert(scene!.Name == name, $"{name} name mismatch: {scene.Name}");
        Assert(scene.PointCount is >= 25000 and <= 40000,
            $"{name} point budget out of range: {scene.PointCount}");
        Assert(scene.Timeline.Phases.Count >= 3, $"{name} needs at least 3 phases");
        Assert(scene.Duration is >= 3.0 and <= 20.0, $"{name} duration out of range: {scene.Duration}");
        var buffer = new ScenePointBuffer();
        for (var t = 0.0; t <= scene.Duration + 1.5; t += 0.5)
        {
            scene.Update(t, buffer);
            Assert(buffer.Count <= 40000, $"{name} t={t:0.0} exceeded buffer: {buffer.Count}");
            for (var i = 0; i < buffer.Count; i++)
            {
                ref var p = ref buffer.Points[i];
                Assert(float.IsFinite(p.X) && float.IsFinite(p.Y), $"{name} t={t:0.0} non-finite point {i}");
                Assert(p.X >= -0.01f && p.X <= 1.01f && p.Y >= -0.01f && p.Y <= 1.01f,
                    $"{name} t={t:0.0} point {i} out of panel: {p.X},{p.Y}");
                Assert(p.R is >= 0 and <= 1 && p.G is >= 0 and <= 1 && p.B is >= 0 and <= 1,
                    $"{name} t={t:0.0} color out of range at {i}");
                Assert(p.A is > 0 and <= 1 && p.Size > 0, $"{name} t={t:0.0} alpha/size invalid at {i}");
            }
        }
        scene.Update(scene.Duration + 2.0, buffer);
        Assert(buffer.Count >= 25000, $"{name} final idle count too low: {buffer.Count}");
    }
}

static void SceneParameterRanges()
{
    var defaults = new BouquetScene();
    var custom = new BouquetScene(new SceneParams(new Dictionary<string, double>
    {
        ["roses"] = 6, ["palette"] = 2, ["ribbon"] = 1, ["speed"] = 1.3
    }));
    Assert(custom.PointCount is >= 25000 and <= 40000,
        $"parameterized bouquet point count out of range: {custom.PointCount}");
    Assert(custom.PointCount < defaults.PointCount, "fewer roses should use fewer points");
    Assert(custom.Duration < defaults.Duration, "faster bouquet should finish sooner");
    var buffer = new ScenePointBuffer();
    custom.Update(custom.Duration + 1.0, buffer);
    Assert(buffer.Count > 20000, $"parameterized bouquet idle too empty: {buffer.Count}");
    for (var i = 0; i < buffer.Count; i++)
    {
        ref var p = ref buffer.Points[i];
        Assert(p.X >= -0.01f && p.X <= 1.01f && p.Y >= -0.01f && p.Y <= 1.01f,
            $"parameterized bouquet point {i} out of panel: {p.X},{p.Y}");
    }

    foreach (var name in new[] { "galaxy", "tree", "heart", "rain" })
    {
        var parameters = new SceneParams(new Dictionary<string, double>
        {
            ["palette"] = 2, ["speed"] = 1.6, ["tilt"] = 0.4, ["bloom"] = 0.9,
            ["pulse"] = 1.4, ["intensity"] = 1.4
        });
        var scene = ProceduralSceneRegistry.Create(name, parameters);
        Assert(scene is not null, $"{name} with parameters not created");
        Assert(scene!.PointCount is >= 25000 and <= 40000,
            $"{name} with parameters point budget out of range: {scene.PointCount}");
        for (var t = 0.0; t <= scene.Duration + 1.5; t += 0.45)
        {
            scene.Update(t, buffer);
            for (var i = 0; i < buffer.Count; i++)
            {
                ref var p = ref buffer.Points[i];
                Assert(p.X >= -0.01f && p.X <= 1.01f && p.Y >= -0.01f && p.Y <= 1.01f,
                    $"{name} params t={t:0.00} point {i} out of panel: {p.X},{p.Y}");
            }
        }
    }
}

static void AssertInside(Rect bounds, Rect work, string context)
{
    Assert(bounds.Width >= ContentLayout.MinWidth - 0.01
           && bounds.Width <= ContentLayout.MaxWidth + 0.01,
        $"{context}: width out of range: {bounds.Width}");
    Assert(bounds.Height >= 1 && bounds.Height <= ContentLayout.MaxHeight + 0.01,
        $"{context}: height out of range: {bounds.Height}");
    Assert(bounds.Left >= work.Left - 0.01 && bounds.Top >= work.Top - 0.01
           && bounds.Right <= work.Right + 0.01 && bounds.Bottom <= work.Bottom + 0.01,
        $"{context}: bounds outside work area: {bounds}");
}

static void Assert(bool condition, string message)
{
    if (!condition)
        throw new InvalidOperationException(message);
}
