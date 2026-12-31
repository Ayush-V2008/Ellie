using System.Text.RegularExpressions;

namespace EllieGUI;

internal sealed class ChatLogEventParser
{
    private static readonly Regex ScenePick = new(
        @"SCENE_PICK mood=(?<mood>\S+) scene=(?<scene>\S+)",
        RegexOptions.Compiled | RegexOptions.CultureInvariant);
    private static readonly Regex SceneShow = new(
        @"SCENE_SHOW name=(?<scene>\S+)",
        RegexOptions.Compiled | RegexOptions.CultureInvariant);
    private static readonly Regex ArtDrawStart = new(
        @"ART_DRAW_START mood=(?<mood>\S+) topic=(?<topic>.+?) big=",
        RegexOptions.Compiled | RegexOptions.CultureInvariant);
    private static readonly Regex ArtDrawEnd = new(
        @"ART_(?:GENERATED|FALLBACK) .*?mood=(?<mood>\S+)",
        RegexOptions.Compiled | RegexOptions.CultureInvariant);
    private static readonly Regex ArtShow = new(
        @"ART_SHOW mood=(?<mood>\S+) source=(?<source>\S+)",
        RegexOptions.Compiled | RegexOptions.CultureInvariant);
    private static readonly Regex MoodInReply = new(
        @"\b(?<mood>happy|sad|lonely|excited|proud|sleepy|bored|mischievous|affection(?:ate)?)\b",
        RegexOptions.Compiled | RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
    private static readonly Regex OpenCommand = new(
        @"^(?:open|launch|start|run)\s+(?:the\s+)?(?<target>.+)$",
        RegexOptions.Compiled | RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
    private static readonly Regex CloseCommand = new(
        @"^(?:close|quit|exit|kill)\s+(?:the\s+)?(?<target>.+)$",
        RegexOptions.Compiled | RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
    private string? _pendingArtTopic;
    private string? _pendingScene;
    private string? _pickedScene;

    public string? ParseLogLine(string line)
    {
        var match = ScenePick.Match(line);
        if (match.Success)
        {
            var scene = match.Groups["scene"].Value;
            _pickedScene = scene;
            _pendingScene = null;
            return $"Art created · {DisplayName(scene)} · {DisplayName(match.Groups["mood"].Value)}";
        }

        match = SceneShow.Match(line);
        if (match.Success)
        {
            var scene = match.Groups["scene"].Value;
            if (string.Equals(scene, _pickedScene, StringComparison.OrdinalIgnoreCase))
            {
                _pickedScene = null;
                return null;
            }
            _pendingScene = scene;
            return null;
        }

        match = ArtDrawStart.Match(line);
        if (match.Success)
        {
            _pendingArtTopic = match.Groups["topic"].Value.Trim().Trim('\'', '"');
            return null;
        }

        match = ArtDrawEnd.Match(line);
        if (match.Success)
        {
            var mood = match.Groups["mood"].Value;
            var topic = string.IsNullOrWhiteSpace(_pendingArtTopic) ? "Drawing" : _pendingArtTopic;
            _pendingArtTopic = null;
            return $"Art created · {topic} · {DisplayName(mood)}";
        }

        match = ArtShow.Match(line);
        if (match.Success)
        {
            var scene = match.Groups["source"].Value switch
            {
                "particle_face" => "Particle face",
                "draw" => "Mood drawing",
                _ => "Mood art"
            };
            return $"Art created · {scene} · {DisplayName(match.Groups["mood"].Value)}";
        }

        if (line.Contains(" ERROR ", StringComparison.Ordinal)
            || line.Contains(" CRITICAL ", StringComparison.Ordinal))
        {
            var separator = line.IndexOf(": ", StringComparison.Ordinal);
            var message = separator >= 0 ? line[(separator + 2)..] : line.Trim();
            return $"Ellie error · {message.Trim()}";
        }

        return null;
    }

    public string? CompletePendingScene(string reply)
    {
        if (_pendingScene is null)
            return null;

        var scene = _pendingScene;
        _pendingScene = null;
        var match = MoodInReply.Match(reply);
        var mood = match.Success ? DisplayName(match.Groups["mood"].Value) : "mood-reactive";
        return $"Art created · {DisplayName(scene)} · {mood}";
    }

    public static string? ParseAppAction(string userText, string reply)
    {
        var command = (userText ?? "").Trim();
        var response = (reply ?? "").Trim();
        var opening = OpenCommand.Match(command);
        if (opening.Success
            && (response.StartsWith("Opening ", StringComparison.OrdinalIgnoreCase)
                || response.StartsWith("Opened ", StringComparison.OrdinalIgnoreCase)))
            return $"App opened · {TrimEndPunctuation(response[(response.IndexOf(' ') + 1)..])}";

        var closing = CloseCommand.Match(command);
        if (closing.Success
            && response.StartsWith("Closed ", StringComparison.OrdinalIgnoreCase))
            return $"App closed · {TrimEndPunctuation(response[7..])}";

        if ((opening.Success || closing.Success)
            && (response.StartsWith("I couldn't ", StringComparison.OrdinalIgnoreCase)
                || response.StartsWith("Could not ", StringComparison.OrdinalIgnoreCase)
                || response.Contains(" failed", StringComparison.OrdinalIgnoreCase)))
            return $"App action error · {TrimEndPunctuation(response)}";

        return null;
    }

    private static string DisplayName(string value) =>
        string.IsNullOrWhiteSpace(value)
            ? "Unknown"
            : char.ToUpperInvariant(value[0]) + value[1..].Replace('_', ' ');

    private static string TrimEndPunctuation(string value) =>
        value.Trim().TrimEnd('.', '!', '?');
}
