using System.IO;
using System.Globalization;
using System.Text;
using System.Text.Json;

namespace EllieGUI;

internal sealed record ChatHistoryEntry(
    DateTimeOffset Timestamp,
    string Role,
    string Text,
    string Source);

internal sealed class ChatHistoryStore(string path)
{
    public const int InitialLimit = 50;
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);
    private readonly string _path = path;
    private readonly List<byte> _pendingBytes = [];
    private long _readOffset;
    private DateTime _lastWriteTimeUtc;
    private bool _loaded;

    public IReadOnlyList<ChatHistoryEntry> Entries { get; private set; } = [];

    public IReadOnlyList<ChatHistoryEntry> LoadInitial()
    {
        var initial = File.Exists(_path)
            ? File.ReadLines(_path).Select(ParseLine).Where(entry => entry is not null)
                .Select(entry => entry!).TakeLast(InitialLimit).ToArray()
            : [];
        Entries = initial;
        _readOffset = File.Exists(_path) ? new FileInfo(_path).Length : 0;
        _lastWriteTimeUtc = File.Exists(_path) ? File.GetLastWriteTimeUtc(_path) : default;
        _loaded = true;
        return Entries;
    }

    public IReadOnlyList<ChatHistoryEntry> ReadAppended()
    {
        if (!_loaded)
            throw new InvalidOperationException("Chat history must be loaded before polling.");
        if (!File.Exists(_path))
            return [];

        var info = new FileInfo(_path);
        info.Refresh();
        if (info.Length < _readOffset)
        {
            _readOffset = info.Length;
            _lastWriteTimeUtc = info.LastWriteTimeUtc;
            _pendingBytes.Clear();
            return [];
        }
        if (info.Length == _readOffset && info.LastWriteTimeUtc == _lastWriteTimeUtc)
            return [];

        var appended = new List<ChatHistoryEntry>();
        using (var stream = new FileStream(
                   _path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
        {
            stream.Seek(_readOffset, SeekOrigin.Begin);
            var buffer = new byte[4096];
            int count;
            while ((count = stream.Read(buffer, 0, buffer.Length)) > 0)
            {
                _readOffset += count;
                for (var index = 0; index < count; index++)
                    _pendingBytes.Add(buffer[index]);
            }
        }

        var lineStart = 0;
        for (var index = 0; index < _pendingBytes.Count; index++)
        {
            if (_pendingBytes[index] != (byte)'\n')
                continue;

            var lineLength = index - lineStart;
            if (lineLength > 0 && _pendingBytes[index - 1] == (byte)'\r')
                lineLength--;
            try
            {
                var line = StrictUtf8.GetString(_pendingBytes.Skip(lineStart).Take(lineLength).ToArray());
                var entry = ParseLine(line);
                if (entry is not null)
                    appended.Add(entry);
            }
            catch (DecoderFallbackException)
            {
                // Ignore an invalid line while keeping later complete lines readable.
            }
            lineStart = index + 1;
        }

        if (lineStart > 0)
            _pendingBytes.RemoveRange(0, lineStart);

        _lastWriteTimeUtc = File.GetLastWriteTimeUtc(_path);
        if (appended.Count > 0)
            Entries = Entries.Concat(appended).TakeLast(InitialLimit).ToArray();
        return appended;
    }

    public static IReadOnlyList<ChatHistoryEntry> Filter(
        IEnumerable<ChatHistoryEntry> entries, string query)
    {
        var term = query.Trim();
        if (term.Length == 0)
            return entries.ToArray();

        return entries.Where(entry =>
                entry.Text.Contains(term, StringComparison.OrdinalIgnoreCase)
                || entry.Role.Contains(term, StringComparison.OrdinalIgnoreCase)
                || entry.Source.Contains(term, StringComparison.OrdinalIgnoreCase)
                || entry.Timestamp.ToLocalTime().ToString("g", CultureInfo.CurrentCulture)
                    .Contains(term, StringComparison.OrdinalIgnoreCase))
            .ToArray();
    }

    internal static ChatHistoryEntry? ParseLine(string line)
    {
        try
        {
            using var document = JsonDocument.Parse(line);
            var root = document.RootElement;
            if (!root.TryGetProperty("ts", out var timestampValue)
                || timestampValue.ValueKind != JsonValueKind.String
                || !DateTimeOffset.TryParse(
                    timestampValue.GetString(),
                    CultureInfo.InvariantCulture,
                    DateTimeStyles.AssumeUniversal,
                    out var timestamp)
                || !root.TryGetProperty("role", out var roleValue)
                || roleValue.ValueKind != JsonValueKind.String
                || !root.TryGetProperty("text", out var textValue)
                || textValue.ValueKind != JsonValueKind.String
                || !root.TryGetProperty("source", out var sourceValue)
                || sourceValue.ValueKind != JsonValueKind.String)
                return null;

            var role = roleValue.GetString();
            if (role is not ("you" or "ellie"))
                return null;
            return new ChatHistoryEntry(
                timestamp,
                role,
                textValue.GetString()!,
                sourceValue.GetString()!);
        }
        catch (JsonException)
        {
            return null;
        }
    }
}
