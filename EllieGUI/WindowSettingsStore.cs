using System.Globalization;
using System.IO;
using System.Text.Json;

namespace EllieGUI;

internal sealed record SavedWindowBounds(double Left, double Top, double Width, double Height);

internal sealed class WindowSettingsStore(string path)
{
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase
    };
    private readonly string _path = path;

    public SavedWindowBounds? Read()
    {
        if (!File.Exists(_path))
            return null;

        try
        {
            using var document = JsonDocument.Parse(File.ReadAllText(_path));
            var root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object
                || !TryReadNumber(root, "left", out var left)
                || !TryReadNumber(root, "top", out var top)
                || !TryReadNumber(root, "width", out var width)
                || !TryReadNumber(root, "height", out var height)
                || width <= 0 || height <= 0)
                return null;
            return new SavedWindowBounds(left, top, width, height);
        }
        catch (JsonException)
        {
            return null;
        }
    }

    public void Write(SavedWindowBounds bounds)
    {
        var directory = Path.GetDirectoryName(_path)
            ?? throw new InvalidOperationException("Window settings path has no parent directory.");
        Directory.CreateDirectory(directory);
        var temporaryPath = $"{_path}.{Guid.NewGuid():N}.tmp";
        try
        {
            File.WriteAllText(temporaryPath, JsonSerializer.Serialize(bounds, JsonOptions));
            File.Move(temporaryPath, _path, overwrite: true);
        }
        finally
        {
            if (File.Exists(temporaryPath))
                File.Delete(temporaryPath);
        }
    }

    private static bool TryReadNumber(JsonElement root, string name, out double value)
    {
        value = 0;
        return root.TryGetProperty(name, out var property)
            && property.ValueKind == JsonValueKind.Number
            && property.TryGetDouble(out value)
            && double.IsFinite(value);
    }
}
