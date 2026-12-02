"""The shared "Clipping DB" Google Sheet: the bridge between this tool and the assistant.

The tool writes what it does (events, analytics, clip states) into the sheet. The owner or the
assistant writes what to do (queue links, allowed sources, the pause switch) into it. Reading
the Settings tab is fail-closed: if the sheet cannot be read or a value is unclear, publishing
is treated as paused.

Cells are written as plain text (valueInputOption=RAW), so a title that starts with "=" can
never become a formula. Rows are only appended or updated, never deleted. The token is the
"sheets_write" sign-in (see google.py) and is never logged.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from clipping_ai.errors import AIError, ErrorCategory
from clipping_ai.pipeline.google import SHEETS_API, _google_error, sheet_ref
from clipping_ai.pipeline.sheet import canonical_key

TABS: dict[str, list[str]] = {
    "Queue": [
        "link", "title", "notes", "source_channel", "added_by", "added_at", "status",
        "clip_ids", "publish_at", "youtube_url", "check_result",
    ],
    "Sources": ["channel_name", "channel_url", "status", "notes", "added_at"],
    "Clips": [
        "clip_id", "queue_link", "title", "scheduled_at", "publish_state", "youtube_video_id",
        "youtube_url", "checks_passed", "notes",
    ],
    "Analytics": [
        "date", "video_id", "clip_id", "views", "minutes_watched", "avg_view_seconds", "likes",
        "comments", "subscribers_gained",
    ],
    "Channel": ["date", "subscribers", "total_views", "views_28d", "watch_hours_28d"],
    "Events": ["ts", "level", "event", "clip_or_link", "detail"],
    "Settings": ["key", "value"],
}  # fmt: skip
_TRUE = {"true", "1", "yes", "y", "نعم"}
_FALSE = {"false", "0", "no", "n", "لا"}
_COLUMNS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_SEPARATORS = re.compile(r"[,;\n،؛]")


def _col(index: int) -> str:
    return _COLUMNS[index]


def _bad(message: str) -> AIError:
    return AIError(ErrorCategory.INVALID_REQUEST, message, provider="sheet", retryable=False)


# Two files with a hard boundary. LINKS: what goes IN (candidate links, allowed sources, and the
# control switches Instinct writes). ANALYTICS: what comes OUT (clip states, numbers, events).
LINKS_TABS = ("Queue", "Sources", "Settings")
ANALYTICS_TABS = ("Clips", "Analytics", "Channel", "Events")


class SheetDB:
    """Thin client for one spreadsheet. `token_provider` returns a fresh access token."""

    def __init__(
        self,
        sheet_url: str,
        token_provider: Callable[[], str],
        *,
        http: httpx.Client | None = None,
        tabs: tuple[str, ...] | None = None,
    ) -> None:
        self.expected_tabs = tuple(tabs) if tabs else tuple(TABS)
        self.sheet_id, _ = sheet_ref(sheet_url)
        self._token_provider = token_provider
        self._http = http

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: Any = None,
        what: str = "sheet",
    ) -> Any:
        owns = self._http is None
        client = self._http or httpx.Client()
        try:
            response = client.request(
                method,
                f"{SHEETS_API}/{self.sheet_id}{path}",
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {self._token_provider()}"},
                timeout=30.0,
            )
        except httpx.HTTPError as exc:
            raise AIError(
                ErrorCategory.PROVIDER_UNAVAILABLE,
                "Could not reach Google Sheets. Check the internet connection.",
                provider="google",
                retryable=True,
            ) from exc
        finally:
            if owns:
                client.close()
        if response.status_code != 200:
            raise _google_error(response, what)
        return response.json()

    def tabs(self) -> list[str]:
        meta = self._call("GET", "", params={"fields": "sheets.properties.title"})
        return [str(s.get("properties", {}).get("title", "")) for s in meta.get("sheets", [])]

    def values(self, tab: str) -> list[list[str]]:
        rng = quote(f"'{tab}'", safe="")
        data = self._call(
            "GET",
            f"/values/{rng}",
            params={"majorDimension": "ROWS", "valueRenderOption": "FORMATTED_VALUE"},
        )
        return [[str(c) for c in row] for row in data.get("values") or []]

    def table(self, tab: str) -> list[dict[str, str]]:
        """Rows as dicts keyed by the header row. Short rows are padded."""
        rows = self.values(tab)
        if not rows:
            return []
        header = [h.strip() for h in rows[0]]
        out = []
        for row in rows[1:]:
            padded = row + [""] * (len(header) - len(row))
            out.append(dict(zip(header, padded, strict=False)))
        return out

    def append(self, tab: str, rows: list[list[Any]]) -> int:
        if not rows:
            return 0
        rng = quote(f"'{tab}'!A1", safe="")
        self._call(
            "POST",
            f"/values/{rng}:append",
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            body={"values": [["" if c is None else str(c) for c in row] for row in rows]},
            what="sheet write",
        )
        return len(rows)

    def update_cells(self, updates: list[tuple[str, list[list[Any]]]]) -> None:
        """Overwrite given A1 ranges, e.g. ("Queue!G5:H5", [["scheduled", "abc"]])."""
        if not updates:
            return
        self._call(
            "POST",
            "/values:batchUpdate",
            body={
                "valueInputOption": "RAW",
                "data": [
                    {
                        "range": rng,
                        "values": [["" if c is None else str(c) for c in row] for row in values],
                    }
                    for rng, values in updates
                ],
            },
            what="sheet write",
        )

    def layout_problems(self) -> list[str]:
        """Missing tabs or changed headers. Empty list means the sheet matches the layout."""
        problems: list[str] = []
        present = self.tabs()
        for tab, header in ((t, TABS[t]) for t in self.expected_tabs):
            if tab not in present:
                problems.append(f"Missing tab: {tab}")
                continue
            first = (self.values(f"{tab}") or [[]])[0]
            if [h.strip() for h in first[: len(header)]] != header:
                problems.append(f"Tab {tab}: header row does not match {', '.join(header)}")
        return problems


@dataclass(frozen=True)
class RemoteSettings:
    """The Settings tab, read strictly. `ok` is False when anything is missing or unclear,
    and then `paused` is True: publishing must not run."""

    ok: bool
    reason: str
    paused: bool = True
    per_day: int = 1
    publish_hour: int = 18
    allowed_sources_only: bool = True
    banned_keywords: tuple[str, ...] = field(default_factory=tuple)
    max_clip_seconds: int = 90

    @property
    def publishing_allowed(self) -> bool:
        return self.ok and not self.paused


def _blocked(reason: str) -> RemoteSettings:
    return RemoteSettings(ok=False, reason=reason, paused=True)


def _flag(value: str) -> bool | None:
    text = value.strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return None


def parse_settings(rows: list[dict[str, str]]) -> RemoteSettings:
    """Strict parse of Settings rows. Required: paused, allowed_sources_only, per_day,
    publish_hour, max_clip_seconds. banned_keywords may be empty."""
    raw = {r.get("key", "").strip(): r.get("value", "").strip() for r in rows if r.get("key")}
    for key in ("paused", "allowed_sources_only", "per_day", "publish_hour", "max_clip_seconds"):
        if key not in raw or raw[key] == "":
            return _blocked(f"Settings is missing a value for {key}.")
    paused = _flag(raw["paused"])
    only = _flag(raw["allowed_sources_only"])
    if paused is None:
        return _blocked("Settings: paused must be TRUE or FALSE.")
    if only is None:
        return _blocked("Settings: allowed_sources_only must be TRUE or FALSE.")
    try:
        per_day = int(float(raw["per_day"]))
        hour = int(float(raw["publish_hour"]))
        max_clip = int(float(raw["max_clip_seconds"]))
    except ValueError:
        return _blocked("Settings: per_day, publish_hour and max_clip_seconds must be numbers.")
    if not 1 <= per_day <= 2:
        return _blocked("Settings: per_day must be 1 or 2.")
    if not 0 <= hour <= 23:
        return _blocked("Settings: publish_hour must be 0 to 23.")
    if not 10 <= max_clip <= 600:
        return _blocked("Settings: max_clip_seconds must be 10 to 600.")
    words = tuple(
        w.strip().lower() for w in _SEPARATORS.split(raw.get("banned_keywords", "")) if w.strip()
    )
    return RemoteSettings(
        ok=True,
        reason="",
        paused=paused,
        per_day=per_day,
        publish_hour=hour,
        allowed_sources_only=only,
        banned_keywords=words,
        max_clip_seconds=max_clip,
    )


def read_settings(db: SheetDB) -> RemoteSettings:
    """Fail-closed: any error reading the sheet returns a paused, not-ok result."""
    try:
        return parse_settings(db.table("Settings"))
    except AIError as exc:
        return _blocked(f"The Settings tab could not be read: {exc.message}")


def read_allowed_sources(db: SheetDB) -> set[str]:
    """Lower-case names of channels whose status is `allowed`. Raises on read errors."""
    return {
        r.get("channel_name", "").strip().lower()
        for r in db.table("Sources")
        if r.get("status", "").strip().lower() == "allowed" and r.get("channel_name", "").strip()
    }


def push_events(store: Any, db: SheetDB, *, limit: int = 200) -> int:
    events = store.pending_events(limit)
    if not events:
        return 0
    db.append(
        "Events",
        [[e["ts"], e["level"], e["event"], e["ref"] or "", e["detail"] or ""] for e in events],
    )
    store.mark_events_synced([e["id"] for e in events])
    return len(events)


def push_history(store: Any, db: SheetDB, *, limit: int = 500) -> int:
    rows = store.pending_history(limit)
    if not rows:
        return 0
    db.append(
        "Analytics",
        [
            [
                r["day"], r["video_id"], r["clip_id"] or "", r["views"],
                round(r["minutes_watched"], 1), round(r["avg_view_seconds"], 1), r["likes"],
                r["comments"], r["subscribers_gained"],
            ]
            for r in rows
        ],
    )  # fmt: skip
    store.mark_history_synced([(r["video_id"], r["day"]) for r in rows])
    return len(rows)


def push_channel_stats(store: Any, db: SheetDB) -> int:
    rows = store.pending_channel_stats()
    if not rows:
        return 0
    db.append(
        "Channel",
        [
            [r["day"], r["subscribers"], r["total_views"], r["views_28d"], r["watch_hours_28d"]]
            for r in rows
        ],
    )
    store.mark_channel_stats_synced([(r["day"], r["channel_id"]) for r in rows])
    return len(rows)


def push_clips(db: SheetDB, clips: list[dict[str, Any]]) -> int:
    """Insert or update one row per clip_id in the Clips tab. Each dict has the Clips columns."""
    header = TABS["Clips"]
    existing = db.values("Clips")
    index = {row[0]: n for n, row in enumerate(existing, start=1) if n > 1 and row}
    updates: list[tuple[str, list[list[Any]]]] = []
    fresh: list[list[Any]] = []
    for clip in clips:
        values = [clip.get(h, "") for h in header]
        row_no = index.get(str(clip.get("clip_id")))
        if row_no:
            updates.append((f"Clips!A{row_no}:{_col(len(header) - 1)}{row_no}", [values]))
        else:
            fresh.append(values)
    db.update_cells(updates)
    db.append("Clips", fresh)
    return len(updates) + len(fresh)


def push_queue_status(db: SheetDB, items: list[dict[str, Any]]) -> int:
    """Write the tool's columns of Queue rows whose link is the same video as `item["url"]`.

    Only the keys present in an item are written (status, clip_ids, publish_at, youtube_url,
    check_result), one cell each, so other columns and values the owner typed are never
    overwritten. Items that are not in the sheet are skipped."""
    header = TABS["Queue"]
    writable = header[header.index("status") :]
    existing = db.values("Queue")
    by_key = {
        canonical_key(row[0]): n
        for n, row in enumerate(existing, start=1)
        if n > 1 and row and row[0].strip()
    }
    updates: list[tuple[str, list[list[Any]]]] = []
    matched = 0
    for item in items:
        row_no = by_key.get(canonical_key(item["url"]))
        if not row_no:
            continue
        matched += 1
        for name in writable:
            if name in item:
                updates.append((f"Queue!{_col(header.index(name))}{row_no}", [[item[name]]]))
    db.update_cells(updates)
    return matched
