using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace EllieGUI;

internal sealed record ControlState(
    [property: JsonPropertyName("enabled")] bool Enabled,
    [property: JsonPropertyName("changed_by")] string ChangedBy,
    [property: JsonPropertyName("ts")] DateTimeOffset Timestamp);

internal sealed class ControlStateStore(string path)
{
    public static ControlState Disabled { get; } =
        new(false, "ui", DateTimeOffset.MinValue);

    private readonly string _path = path;

    public ControlState Read()
    {
        if (!File.Exists(_path))
            return Disabled;

        using var document = JsonDocument.Parse(File.ReadAllText(_path));
        var root = document.RootElement;
        if (root.ValueKind != JsonValueKind.Object
            || !root.TryGetProperty("enabled", out var enabledValue)
            || enabledValue.ValueKind is not (JsonValueKind.True or JsonValueKind.False)
            || !root.TryGetProperty("changed_by", out var changedByValue)
            || changedByValue.ValueKind != JsonValueKind.String
            || !root.TryGetProperty("ts", out var timestampValue)
            || timestampValue.ValueKind != JsonValueKind.String
            || !DateTimeOffset.TryParse(
                timestampValue.GetString(),
                CultureInfo.InvariantCulture,
                DateTimeStyles.RoundtripKind,
                out var timestamp))
            throw new JsonException("PC Control state must contain enabled, changed_by, and ts.");

        var changedBy = changedByValue.GetString();
        if (changedBy is not ("ui" or "voice"))
            throw new JsonException("PC Control changed_by must be 'ui' or 'voice'.");
        return new ControlState(enabledValue.GetBoolean(), changedBy, timestamp);
    }

    public ControlState WriteFromUi(bool enabled)
    {
        var state = new ControlState(enabled, "ui", DateTimeOffset.UtcNow);
        var directory = Path.GetDirectoryName(_path)
            ?? throw new InvalidOperationException("PC Control state path has no parent directory.");
        Directory.CreateDirectory(directory);
        var temporaryPath = $"{_path}.{Guid.NewGuid():N}.tmp";
        try
        {
            File.WriteAllText(temporaryPath, JsonSerializer.Serialize(state));
            File.Move(temporaryPath, _path, overwrite: true);
        }
        finally
        {
            if (File.Exists(temporaryPath))
                File.Delete(temporaryPath);
        }
        return state;
    }

    public static bool IsIndicatorVisible(ControlState state) => state.Enabled;
}
