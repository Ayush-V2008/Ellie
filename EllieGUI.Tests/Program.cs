using EllieGUI;

var tests = new (string Name, Action Run)[]
{
    ("parses valid lines and rejects malformed entries", ParseLines),
    ("filters by message text, role, and source", FiltersEntries),
    ("reads only complete appended lines", ReadsAppendedLines)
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

static void Assert(bool condition, string message)
{
    if (!condition)
        throw new InvalidOperationException(message);
}
