using System.Windows;

namespace EllieGUI;

public readonly record struct ContentPlacement(
    Rect Bounds,
    bool HeightClamped,
    bool OrbAvoided,
    bool ChatGapPreserved);

/// <summary>
/// Pure placement rules for the content panel. Keeping the math separate from
/// the WPF window makes every side/chat combination deterministic and testable.
/// </summary>
public static class ContentLayout
{
    public const double OrbWindowSize = 92;
    public const double OrbGap = 10;
    public const double WorkAreaEdgeMargin = 4;
    public const double ChatStackGap = 10;
    public const double MinWidth = 220;
    public const double MinHeight = 260;
    public const double MaxWidth = 340;
    public const double MaxHeight = 420;
    private const double Epsilon = 0.01;

    public static ContentPlacement Place(
        Rect workArea,
        double orbLeft,
        double orbTop,
        PopupPanelSide side,
        Rect chatBounds,
        double desiredWidth,
        double desiredHeight)
    {
        var workLeft = workArea.Left + WorkAreaEdgeMargin;
        var workTop = workArea.Top + WorkAreaEdgeMargin;
        var workRight = workArea.Right - WorkAreaEdgeMargin;
        var workBottom = workArea.Bottom - WorkAreaEdgeMargin;
        var width = Clamp(desiredWidth, MinWidth, MaxWidth);
        // The panel must never extend past the usable work area (for example
        // behind the taskbar), even when the natural content is taller than the
        // available space. Clamp height to the work area before placing it.
        var workHeight = Math.Max(1, workBottom - workTop);
        var maxAllowedHeight = Math.Min(MaxHeight, workHeight);
        var minAllowedHeight = Math.Min(MinHeight, maxAllowedHeight);
        var naturalHeight = Math.Clamp(desiredHeight, minAllowedHeight, maxAllowedHeight);
        var orb = new Rect(orbLeft, orbTop, OrbWindowSize, OrbWindowSize);
        var chatOpen = chatBounds.Width > 1 && chatBounds.Height > 1;

        if (chatOpen)
        {
            return PlaceAboveChat(
                workLeft,
                workTop,
                workRight,
                workBottom,
                orb,
                chatBounds,
                width,
                naturalHeight);
        }

        return PlaceOrbSide(
            workLeft,
            workTop,
            workRight,
            workBottom,
            orb,
            side,
            width,
            naturalHeight);
    }

    private static ContentPlacement PlaceOrbSide(
        double workLeft,
        double workTop,
        double workRight,
        double workBottom,
        Rect orb,
        PopupPanelSide side,
        double width,
        double height)
    {
        var opposite = side switch
        {
            PopupPanelSide.Left => PopupPanelSide.Right,
            PopupPanelSide.Right => PopupPanelSide.Left,
            PopupPanelSide.Top => PopupPanelSide.Bottom,
            _ => PopupPanelSide.Top
        };

        // Prefer the configured popup_panel_side. Only when the panel cannot fit
        // on that side do we fall back to the opposite side and then the other
        // two sides, always keeping a clear gap around the orb.
        var sides = new List<PopupPanelSide> { side, opposite };
        foreach (var candidate in new[]
                 {
                     PopupPanelSide.Left,
                     PopupPanelSide.Right,
                     PopupPanelSide.Top,
                     PopupPanelSide.Bottom
                 })
        {
            if (!sides.Contains(candidate))
                sides.Add(candidate);
        }

        foreach (var candidate in sides)
        {
            var bounds = OrbSideBounds(candidate, workLeft, workTop, workRight, workBottom, orb, width, height);
            if (!Overlaps(bounds, orb))
                return new ContentPlacement(bounds, false, true, false);
        }

        // Extremely small work areas: keep the configured side and report honestly.
        var fallback = OrbSideBounds(side, workLeft, workTop, workRight, workBottom, orb, width, height);
        return new ContentPlacement(fallback, false, !Overlaps(fallback, orb), false);
    }

    private static Rect OrbSideBounds(
        PopupPanelSide side,
        double workLeft,
        double workTop,
        double workRight,
        double workBottom,
        Rect orb,
        double width,
        double height)
    {
        double left;
        double top;
        switch (side)
        {
            case PopupPanelSide.Left:
                left = orb.Left - OrbGap - width;
                top = orb.Top + (orb.Height - height) / 2;
                break;
            case PopupPanelSide.Top:
                left = orb.Left + (orb.Width - width) / 2;
                top = orb.Top - OrbGap - height;
                break;
            case PopupPanelSide.Bottom:
                left = orb.Left + (orb.Width - width) / 2;
                top = orb.Bottom + OrbGap;
                break;
            default:
                left = orb.Right + OrbGap;
                top = orb.Top + (orb.Height - height) / 2;
                break;
        }

        return new Rect(
            Clamp(left, workLeft, workRight - width),
            Clamp(top, workTop, workBottom - height),
            width,
            height);
    }

    private static ContentPlacement PlaceAboveChat(
        double workLeft,
        double workTop,
        double workRight,
        double workBottom,
        Rect orb,
        Rect chat,
        double width,
        double naturalHeight)
    {
        var maxLeft = workRight - width;
        var baseLeft = Clamp(chat.Left + (chat.Width - width) / 2, workLeft, maxLeft);

        // The content panel sits directly above the chat panel. Shrink height
        // first so the 10px stack gap fits (down to the normal 260px minimum),
        // and drop below that minimum only when the work area itself is too
        // short to fit both panels.
        var availableAbove = chat.Top - ChatStackGap - workTop;
        if (availableAbove >= 1)
        {
            var height = availableAbove >= MinHeight
                ? Math.Clamp(Math.Min(naturalHeight, availableAbove), MinHeight, MaxHeight)
                : Math.Max(1, Math.Min(naturalHeight, availableAbove));
            var gapTop = chat.Top - ChatStackGap - height;

            // Centered over chat first, then shifted sideways around the orb
            // while preserving the exact 10px gap and the current height.
            foreach (var x in CandidateLefts(baseLeft, orb, width, workLeft, maxLeft))
            {
                var candidate = new Rect(x, gapTop, width, height);
                if (InsideWork(candidate, workLeft, workTop, workRight, workBottom)
                    && !Overlaps(candidate, orb)
                    && !Overlaps(candidate, chat))
                {
                    return Result(candidate, naturalHeight, orb, chat);
                }
            }

            // Still blocked at the orb's height: shrink from the top down so
            // the panel sits under the orb, keeping the 10px chat gap.
            var bottom = chat.Top - ChatStackGap;
            var belowOrbHeight = bottom - (orb.Bottom + OrbGap);
            if (belowOrbHeight >= 1 && belowOrbHeight + 0.5 < height)
            {
                var shrunk = new Rect(baseLeft, bottom - belowOrbHeight, width, belowOrbHeight);
                if (InsideWork(shrunk, workLeft, workTop, workRight, workBottom)
                    && !Overlaps(shrunk, orb)
                    && !Overlaps(shrunk, chat))
                {
                    return Result(shrunk, naturalHeight, orb, chat);
                }
            }
        }

        // Deterministic fallback for tightly packed work areas or chats pinned
        // to the top edge: preserve the 10px gap if any size can, then try the
        // other sides of the orb/chat, always inside the work area.
        var fallback = FindFallback(
            workLeft,
            workTop,
            workRight,
            workBottom,
            orb,
            chat,
            baseLeft,
            width,
            naturalHeight);
        if (fallback is { } found)
            return Result(found, naturalHeight, orb, chat);

        // No non-overlapping position exists in this work area. Return a
        // bounded best effort and expose the failure through the flags.
        var unavoidableHeight = Math.Max(1, Math.Min(naturalHeight, workBottom - workTop));
        var unavoidable = new Rect(
            baseLeft,
            Clamp(chat.Top - ChatStackGap - unavoidableHeight, workTop, workBottom - unavoidableHeight),
            width,
            unavoidableHeight);
        return Result(unavoidable, naturalHeight, orb, chat);
    }

    private static Rect? FindFallback(
        double workLeft,
        double workTop,
        double workRight,
        double workBottom,
        Rect orb,
        Rect chat,
        double baseLeft,
        double width,
        double naturalHeight)
    {
        var heights = new List<double> { naturalHeight };
        var start = Math.Min(naturalHeight, MinHeight);
        for (var h = start; h >= 8; h -= 8)
            heights.Add(h);
        heights.Add(1);

        // Ordered modes: above chat with the exact 10px gap, touching above
        // chat, above/below the orb, below chat, then the remaining corners.
        // For each mode, try taller panels before shorter ones.
        var modes = new Func<double, double>[]
        {
            h => chat.Top - ChatStackGap - h,
            h => chat.Top - 1 - h,
            h => orb.Top - OrbGap - h,
            h => orb.Bottom + OrbGap,
            h => chat.Bottom + ChatStackGap,
            h => chat.Bottom + 1,
            _ => workTop,
            h => workBottom - h
        };

        foreach (var topForHeight in modes)
        {
            foreach (var height in heights)
            {
                var top = topForHeight(height);
                if (top < workTop - Epsilon || top + height > workBottom + Epsilon)
                    continue;
                foreach (var x in CandidateLefts(baseLeft, orb, width, workLeft, workRight - width))
                {
                    var candidate = new Rect(x, top, width, height);
                    if (InsideWork(candidate, workLeft, workTop, workRight, workBottom)
                        && !Overlaps(candidate, orb)
                        && !Overlaps(candidate, chat))
                    {
                        return candidate;
                    }
                }
            }
        }
        return null;
    }

    private static IEnumerable<double> CandidateLefts(
        double baseLeft,
        Rect orb,
        double width,
        double workLeft,
        double maxLeft)
    {
        var candidates = new List<double> { baseLeft };
        var leftOfOrb = orb.Left - OrbGap - width;
        var rightOfOrb = orb.Right + OrbGap;
        if (leftOfOrb >= workLeft - Epsilon)
            candidates.Add(leftOfOrb);
        if (rightOfOrb <= maxLeft + Epsilon)
            candidates.Add(rightOfOrb);
        candidates.Add(workLeft);
        candidates.Add(maxLeft);
        return candidates
            .Select(x => Clamp(x, workLeft, maxLeft))
            .Distinct()
            .OrderBy(x => Math.Abs(x - baseLeft))
            .ToArray();
    }

    private static ContentPlacement Result(Rect bounds, double naturalHeight, Rect orb, Rect chat)
    {
        var heightClamped = bounds.Height + 0.5 < naturalHeight;
        var orbAvoided = !Overlaps(bounds, orb);
        var chatAvoided = !Overlaps(bounds, chat);
        var chatGapPreserved = chatAvoided
            && Math.Abs(bounds.Bottom - (chat.Top - ChatStackGap)) <= 0.5;
        return new ContentPlacement(bounds, heightClamped, orbAvoided, chatGapPreserved);
    }

    private static bool InsideWork(Rect rect, double left, double top, double right, double bottom)
        => rect.Left >= left - Epsilon
           && rect.Top >= top - Epsilon
           && rect.Right <= right + Epsilon
           && rect.Bottom <= bottom + Epsilon;

    // Match WPF's inclusive Rect.IntersectsWith: touching edges count as an
    // overlap so fallback placement always leaves at least a visible gap.
    private static bool Overlaps(Rect first, Rect second)
        => first.Left < second.Right + Epsilon
           && first.Right > second.Left - Epsilon
           && first.Top < second.Bottom + Epsilon
           && first.Bottom > second.Top - Epsilon;

    private static double Clamp(double value, double minimum, double maximum)
        => Math.Clamp(value, minimum, Math.Max(minimum, maximum));
}
