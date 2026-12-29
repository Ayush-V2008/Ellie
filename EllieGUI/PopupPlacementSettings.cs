using System.IO;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Windows;

namespace EllieGUI;

internal enum PopupPanelSide
{
    Top,
    Bottom,
    Left,
    Right
}

internal static class PopupPlacementSettings
{
    public const double OrbWindowSize = 92;
    private const double DefaultGap = 12;

    public static (double X, double Y)? ReadAnchor(string path)
    {
        try
        {
            using var document = JsonDocument.Parse(File.ReadAllText(path, Encoding.UTF8));
            var root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object
                || !root.TryGetProperty("popup_anchor_x", out var xValue)
                || !root.TryGetProperty("popup_anchor_y", out var yValue)
                || xValue.ValueKind != JsonValueKind.Number
                || yValue.ValueKind != JsonValueKind.Number
                || !xValue.TryGetDouble(out var x)
                || !yValue.TryGetDouble(out var y)
                || !double.IsFinite(x)
                || !double.IsFinite(y)
                || x is < 0 or > 1
                || y is < 0 or > 1)
                return null;
            return (x, y);
        }
        catch (FileNotFoundException)
        {
            return null;
        }
        catch (DirectoryNotFoundException)
        {
            return null;
        }
        catch (JsonException)
        {
            return null;
        }
    }

    public static PopupPanelSide ReadPanelSide(string path)
    {
        try
        {
            using var document = JsonDocument.Parse(File.ReadAllText(path, Encoding.UTF8));
            var root = document.RootElement;
            if (root.ValueKind == JsonValueKind.Object
                && root.TryGetProperty("popup_panel_side", out var sideValue)
                && sideValue.ValueKind == JsonValueKind.String
                && Enum.TryParse<PopupPanelSide>(sideValue.GetString(), ignoreCase: true, out var side)
                && Enum.IsDefined(side))
                return side;
        }
        catch (FileNotFoundException)
        {
        }
        catch (DirectoryNotFoundException)
        {
        }
        catch (JsonException)
        {
        }
        return PopupPanelSide.Right;
    }

    public static string FindSettingsPath()
    {
        var directory = new DirectoryInfo(AppContext.BaseDirectory);
        while (directory is not null)
        {
            if (File.Exists(Path.Combine(directory.FullName, "ellie.py")))
                return Path.Combine(directory.FullName, "config.json");
            directory = directory.Parent;
        }
        return Path.Combine(Environment.CurrentDirectory, "config.json");
    }

    public static (double X, double Y) DefaultAnchor(Rect workArea)
    {
        var maxLeft = Math.Max(0, workArea.Width - OrbWindowSize - DefaultGap);
        var maxTop = Math.Max(0, workArea.Height - OrbWindowSize - DefaultGap);
        return (
            workArea.Width <= 0 ? 0 : maxLeft / workArea.Width,
            workArea.Height <= 0 ? 0 : maxTop / workArea.Height);
    }

    public static void SaveAnchor(string path, double x, double y)
    {
        JsonObject settings;
        try
        {
            settings = File.Exists(path)
                ? JsonNode.Parse(File.ReadAllText(path, Encoding.UTF8)) as JsonObject ?? new JsonObject()
                : new JsonObject();
        }
        catch (JsonException)
        {
            settings = new JsonObject();
        }

        settings["popup_anchor_x"] = x;
        settings["popup_anchor_y"] = y;
        var temporaryPath = $"{path}.{Guid.NewGuid():N}.tmp";
        File.WriteAllText(
            temporaryPath,
            settings.ToJsonString(new JsonSerializerOptions { WriteIndented = true }) + Environment.NewLine,
            new UTF8Encoding(encoderShouldEmitUTF8Identifier: false));
        File.Move(temporaryPath, path, overwrite: true);
    }

    public static void SavePanelSide(string path, PopupPanelSide side)
    {
        JsonObject settings;
        try
        {
            settings = File.Exists(path)
                ? JsonNode.Parse(File.ReadAllText(path, Encoding.UTF8)) as JsonObject ?? new JsonObject()
                : new JsonObject();
        }
        catch (JsonException)
        {
            settings = new JsonObject();
        }

        settings["popup_panel_side"] = side.ToString().ToUpperInvariant();
        var temporaryPath = $"{path}.{Guid.NewGuid():N}.tmp";
        File.WriteAllText(
            temporaryPath,
            settings.ToJsonString(new JsonSerializerOptions { WriteIndented = true }) + Environment.NewLine,
            new UTF8Encoding(encoderShouldEmitUTF8Identifier: false));
        File.Move(temporaryPath, path, overwrite: true);
    }

    public static Point ToPosition((double X, double Y) anchor, Rect workArea)
    {
        var maxLeft = Math.Max(0, workArea.Width - OrbWindowSize);
        var maxTop = Math.Max(0, workArea.Height - OrbWindowSize);
        return new Point(
            Math.Clamp(anchor.X * workArea.Width, 0, maxLeft),
            Math.Clamp(anchor.Y * workArea.Height, 0, maxTop));
    }
}
