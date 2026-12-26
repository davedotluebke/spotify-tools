"""
Layout of the nightly Song of the Day email.

build_nightly_email() turns a plain dict describing the day into a subject, a
plain-text body and an HTML body. It does no I/O; song_of_the_day.py collects the
data and sends the result.
"""
from __future__ import annotations

from html import escape
from typing import Any, Callable, Dict, List, Optional, Tuple

ADD_ICON_CID = "add-song"
ADD_ICON_TEXT = "Add this song instead"

SOURCE_ICONS = {"auto": "🤖", "user": "👤", "replaced": "🔁"}

_MUTED = "color:#6b7280;"
_CELL = "padding:6px 8px 6px 0;vertical-align:top;"


def _title(track: Dict[str, Any]) -> str:
    return f"{track['track_name']} — {track['artist']}"


def _title_html(track: Dict[str, Any]) -> str:
    return f"<b>{escape(track['track_name'])}</b> — {escape(track['artist'])}"


def _plays(count: int) -> str:
    return f"{count} play{'' if count == 1 else 's'}"


def _candidate_detail(candidate: Dict[str, Any]) -> str:
    """E.g. "64% chance, 4 plays, liked today"."""
    parts = []
    if candidate.get("probability") is None:
        parts.append("backup")
    else:
        parts.append(f"{candidate['probability']:.0%} chance")
    if candidate["plays"]:
        parts.append(_plays(candidate["plays"]))
    if candidate.get("liked"):
        parts.append("liked today")
    return ", ".join(parts)


def build_subject(report: Dict[str, Any]) -> str:
    profile = report["profile_name"]
    prefix = "SotD:" if profile == "default" else f"SotD [{profile}]:"
    if report["error"] and not report["added"]:
        return f"🚨 {prefix} Error on Day {report['day_number']}"
    newest = (report["added"] or report["recent"])[-1:]
    if newest:
        return f"🎵 {prefix} Added {newest[0]['track_name']} by {newest[0]['artist']}"
    return f"🎵 {prefix} Day {report['day_number']}"


def _headings(report: Dict[str, Any]) -> Dict[str, str]:
    added = report["added"]
    if added:
        added_heading = "Added tonight"
        candidates = "Top candidates"
    else:
        added_heading = "Nothing added tonight"
        candidates = "Top candidates, if a song had been needed"
    return {
        "recent": "Before tonight" if added else "Most recent songs",
        "added": added_heading,
        "candidates": candidates,
        "listened": f"Everything you listened to ({len(report['listened'])})",
    }


def _notes(report: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Return (replacement notes, problem notes) as plain text."""
    replaced = [
        f"You replaced {_title(r['original'])} with {_title(r)}."
        for r in report["replacements"]
    ]
    problems = [
        f"Couldn't add {_title(f)} instead: {f['reason']}."
        for f in report["failed_replacements"]
    ]
    for v in report["cooldown_violations"]:
        between = v["entries_between"]
        problems.append(
            f"{_title(v)} is on the playlist twice with only {between} other "
            f"song{'' if between == 1 else 's'} in between "
            f"(the cooldown is {report['cooldown']})."
        )
    if report["error"]:
        problems.append(report["error"])
    return replaced, problems


def _build_text(report: Dict[str, Any]) -> str:
    headings = _headings(report)
    replaced, problems = _notes(report)
    lines = [
        f"Song of the Day: {report['date_text']} (Day {report['day_number']})",
        report["playlist_name"],
    ]
    if report["dry_run"]:
        lines.append("DRY RUN: no changes made")
    lines += [""] + [f"🔁 {n}" for n in replaced] + [f"⚠️ {n}" for n in problems]

    lines += ["", headings["recent"]]
    for t in report["recent"]:
        mark = "  <-- replaced" if t["highlight"] else ""
        lines.append(f"  {SOURCE_ICONS[t['source']]} {_title(t)}{mark}")

    lines += ["", headings["added"]]
    lines += [f"  🤖 {_title(t)}" for t in report["added"]]

    lines += ["", headings["candidates"]]
    for i, c in enumerate(report["candidates"], 1):
        chosen = ", chosen" if c["chosen"] else ""
        lines.append(f"  {i}. {_title(c)} ({_candidate_detail(c)}{chosen})")
    if not report["candidates"]:
        lines.append("  (none)")

    lines += ["", headings["listened"]]
    for t in report["listened"]:
        times = f" (x{t['plays']})" if t["plays"] > 1 else ""
        lines.append(f"  {t['time_text']}  {_title(t)}{times}")
    if not report["listened"]:
        lines.append("  (nothing recorded)")
    return "\n".join(lines)


def _build_html(
    report: Dict[str, Any], link_for: Callable[[Dict[str, Any]], Optional[str]]
) -> str:
    headings = _headings(report)
    replaced, problems = _notes(report)
    out = [
        "<html><body style=\"font:15px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',"
        "sans-serif;max-width:600px;\">",
        f"<p style=\"margin:0;font-size:20px;\"><b>Song of the Day</b></p>"
        f"<p style=\"margin:0 0 12px;{_MUTED}\">{report['date_text']} "
        f"(Day {report['day_number']}) · {escape(report['playlist_name'])}</p>",
    ]
    if report["dry_run"]:
        out.append("<p><i>Dry run: no changes made</i></p>")

    def note(text: str, background: str) -> None:
        out.append(f"<p style=\"margin:0 0 8px;padding:8px 12px;border-radius:6px;"
                   f"background:{background};color:#1f2937;\">{text}</p>")

    for r, text in zip(report["replacements"], replaced):
        note(f"🔁 You replaced {_title_html(r['original'])} with {_title_html(r)}.",
             "#fef3c7")
    for text in problems:
        note(f"⚠️ {escape(text)}", "#fee2e2")

    def section(heading: str, rows: List[str], empty: str = "") -> None:
        out.append(f"<p style=\"margin:20px 0 4px;font-size:16px;\"><b>{heading}</b></p>")
        if rows:
            out.append("<table cellspacing=\"0\" style=\"width:100%;"
                       "border-collapse:collapse;\">" + "\n".join(rows) + "</table>")
        elif empty:
            out.append(f"<p style=\"margin:0;{_MUTED}\">{empty}</p>")

    def row(lead: str, track: Dict[str, Any], detail: str = "", style: str = "",
            linked: bool = True) -> str:
        url = link_for(track) if linked else None
        button = ""
        if url:
            button = (f"<a href=\"{escape(url)}\" title=\"{ADD_ICON_TEXT}\">"
                      f"<img src=\"cid:{ADD_ICON_CID}\" width=\"24\" height=\"24\" "
                      f"border=\"0\" alt=\"{ADD_ICON_TEXT}\"></a>")
        if detail:
            detail = f" <span style=\"{_MUTED}\">{escape(detail)}</span>"
        return (f"<tr style=\"{style}\"><td width=\"1\" style=\"{_CELL}white-space:nowrap;"
                f"{_MUTED}\">{lead}</td><td style=\"{_CELL}\">{_title_html(track)}{detail}"
                f"</td><td width=\"32\" style=\"padding:4px;\">{button}</td></tr>")

    section(headings["recent"], [
        row(SOURCE_ICONS[t["source"]], t,
            style="background:#fef3c7;color:#1f2937;" if t["highlight"] else "")
        for t in report["recent"]
    ], "The playlist was empty.")
    section(headings["added"], [
        row("🤖", t, style="font-size:17px;", linked=False) for t in report["added"]
    ], "The playlist already had enough songs, so there is nothing to replace.")
    section(headings["candidates"], [
        row(f"{i}.", c, _candidate_detail(c) + (" · chosen" if c["chosen"] else ""),
            linked=not c["chosen"])
        for i, c in enumerate(report["candidates"], 1)
    ], "No eligible songs.")
    section(headings["listened"], [
        row(t["time_text"], t, f"×{t['plays']}" if t["plays"] > 1 else "",
            linked=not t["chosen"])
        for t in report["listened"]
    ], "Nothing recorded.")

    out.append(f"<p style=\"margin:20px 0 0;font-size:13px;{_MUTED}\">"
               "🤖 chosen automatically · 👤 added by you · 🔁 replaced from an email</p>")
    out.append("</body></html>")
    return "\n".join(out)


def build_nightly_email(
    report: Dict[str, Any],
    link_for: Callable[[Dict[str, Any]], Optional[str]] = lambda track: None,
) -> Tuple[str, str, str]:
    """
    Return (subject, plain text, HTML) for the nightly email.

    `link_for` returns the "Add this song instead" URL for a track, or None to leave
    the icon out.
    """
    return build_subject(report), _build_text(report), _build_html(report, link_for)
