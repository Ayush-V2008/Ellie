namespace EllieGUI;

internal sealed record CommandItem(string Phrase, string Detail);
internal sealed record CommandGroup(string Name, IReadOnlyList<CommandItem> Items);

internal static class CommandCatalog
{
    public static IReadOnlyList<CommandGroup> Groups { get; } =
    [
        new("APPS",
        [
            new("Open / launch / start / run <app>",
                "Common built-ins: Calculator, File Explorer, Godot Engine, Notepad, Settings, Spotify, Steam, Visual Studio Code, YouTube Music. Installed Start Menu apps are also indexed."),
            new("Close / quit / exit <app>", "Close a matched running app or window.")
        ]),
        new("SYSTEM",
        [
            new("Volume up / increase volume / volume badhao",
                "Raise system volume; increase/up can include a level from 0 to 100."),
            new("Volume down / decrease volume / volume kam karo",
                "Lower system volume; decrease/down can include a level from 0 to 100."),
            new("Set volume to <0-100>",
                "Set a numeric level. Also: mute, mute volume, mute audio, unmute, unmute audio."),
            new("Brightness up / increase brightness / brightness badhao",
                "Raise internal display brightness by 10; roshni badhao also works."),
            new("Brightness down / decrease brightness / brightness kam karo",
                "Lower internal display brightness by 10; roshni kam karo also works."),
            new("Set brightness to <0-100>", "Set internal display brightness."),
            new("Battery status / check battery",
                "Also: battery percentage/level/status, what's my battery, how much battery is left."),
            new("Lock PC / lock computer / lock screen",
                "Also: lock laptop or lock Windows. Ellie asks for confirmation."),
            new("Shut down / power off / turn off the PC",
                "Also supports computer, laptop, system, or Windows. Ellie asks for confirmation."),
            new("Power saver / battery saver",
                "Turn on, enable, activate, switch to, or start power saver mode."),
            new("Set timer for <N> seconds/minutes/hours",
                "A new timer replaces the existing timer; '<N> minutes ka timer lagao' also works."),
            new("Cancel timer", "Cancel the active timer; 'timer band karo' also works."),
            new("How much time is left?",
                "Read remaining time on the active timer; 'timer mein kitna time bacha hai' also works."),
            new("What time is it? / what is the date? / what day is it?",
                "Read local time, date, or weekday; Hindi time/date/day phrases are also recognized."),
            new("Take a screenshot", "Save a screenshot locally.")
        ]),
        new("MEMORY",
        [
            new("Remember <thing>", "Save a fact or preference to the local profile."),
            new("Forget <thing>", "Remove a matching profile entry; close spelling variants are matched."),
            new("Actually, I like/love/prefer/hate/dislike/don't like <thing>",
                "Correct a saved preference."),
            new("What do you remember?", "Summarize saved profile entries.")
        ]),
        new("VOICE",
        [
            new("Hey Ellie", "Wake phrase. Push-to-talk hotkey: Ctrl+Alt+E."),
            new("Switch to Gemini / Qwen / Auto mode",
                "Also: change, set, go, or use a model/mode to Gemini, Qwen, or Auto."),
            new("Load voice / wake up", "Load the voice model."),
            new("Unload voice / free the GPU / go to sleep", "Unload the voice model."),
            new("What do you see? / look at my screen / read this",
                "Also: what's on my screen, check this, describe my screen, or fix this error."),
            new("Stop / stop listening / that's all / bye Ellie",
                "Also: bye, goodbye Ellie, never mind, dismiss; ends the current follow-up.")
        ]),
        new("FUN",
        [
            new("Play / pause / play pause",
                "Send the matching Windows media key; 'gaana chalao' and 'gaana pause karo' also work."),
            new("Next song / next track", "Skip to the next track; 'agla gaana' also works."),
            new("Previous song / previous track", "Return to the previous track; 'pichla gaana' also works."),
            new("Stop music", "Send the media stop key; 'gaana band karo' also works."),
            new("Search YouTube for <query> / play <query> on YouTube",
                "Also: find, look up, browse, or search a query on YouTube."),
            new("Search Google for <query>", "Also: find, look up, or Google-search a query.")
        ])
    ];

    public static int Count => Groups.Sum(group => group.Items.Count);
}
