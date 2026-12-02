"""Clipping DB sheet: layout check, strict fail-closed settings, writes as text. No network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from clipping_ai.errors import AIError
from clipping_ai.pipeline import sheet_db
from clipping_ai.pipeline.sheet_db import SheetDB, parse_settings, read_settings
from clipping_ai.pipeline.store import PipelineStore

URL = "https://docs.google.com/spreadsheets/d/SHEET1/edit"
GOOD = [
    {"key": "paused", "value": "FALSE"},
    {"key": "per_day", "value": "1"},
    {"key": "publish_hour", "value": "18"},
    {"key": "allowed_sources_only", "value": "TRUE"},
    {"key": "banned_keywords", "value": "music, موسيقى؛ خلاف"},
    {"key": "max_clip_seconds", "value": "90"},
]


class FakeSheets:
    """A tiny Google Sheets: tabs as lists of rows, enough for values/append/batchUpdate."""

    def __init__(self, tabs: dict[str, list[list[str]]]) -> None:
        self.tabs = tabs
        self.calls: list[tuple[str, str, Any]] = []
        self.fail: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok"
        path = request.url.path.split("/spreadsheets/SHEET1", 1)[1]
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if self.fail:
            return httpx.Response(self.fail, json={"error": {"status": "PERMISSION_DENIED"}})
        if path == "":
            return httpx.Response(
                200, json={"sheets": [{"properties": {"title": t}} for t in self.tabs]}
            )
        if path.endswith(":append"):
            tab = path.split("/values/")[1].split("!")[0].strip("'")
            self.tabs[tab].extend(body["values"])
            assert request.url.params["valueInputOption"] == "RAW"
            return httpx.Response(200, json={})
        if path == "/values:batchUpdate":
            assert body["valueInputOption"] == "RAW"
            for item in body["data"]:
                tab, cells = item["range"].split("!")
                first = cells.split(":")[0]
                col = ord(first[0]) - 65
                row = int(first[1:]) - 1
                for r, values in enumerate(item["values"]):
                    line = self.tabs[tab][row + r]
                    line.extend([""] * (col + len(values) - len(line)))
                    line[col : col + len(values)] = values
            return httpx.Response(200, json={})
        if path.startswith("/values/"):
            tab = path.split("/values/")[1].strip("'").replace("%27", "")
            return httpx.Response(200, json={"values": self.tabs[tab]})
        return httpx.Response(404, json={})


def make(tabs: dict[str, list[list[str]]]) -> tuple[SheetDB, FakeSheets]:
    fake = FakeSheets(tabs)
    db = SheetDB(URL, lambda: "tok", http=httpx.Client(transport=httpx.MockTransport(fake.handler)))
    return db, fake


def empty_layout() -> dict[str, list[list[str]]]:
    return {tab: [list(header)] for tab, header in sheet_db.TABS.items()}


def test_layout_ok_then_reports_missing_tab_and_changed_header():
    tabs = empty_layout()
    db, _ = make(tabs)
    assert db.layout_problems() == []
    del tabs["Events"]
    tabs["Queue"][0][0] = "url"
    problems = db.layout_problems()
    assert "Missing tab: Events" in problems
    assert any(p.startswith("Tab Queue") for p in problems)


def test_settings_strict_and_fail_closed():
    ok = parse_settings(GOOD)
    assert ok.ok and not ok.paused and ok.publishing_allowed
    assert ok.banned_keywords == ("music", "موسيقى", "خلاف")
    paused = parse_settings([{"key": "paused", "value": "TRUE"}, *GOOD[1:]])
    assert paused.ok and not paused.publishing_allowed
    # anything unclear: blocked
    for rows in (
        [],
        GOOD[1:],  # no paused row
        [{"key": "paused", "value": "maybe"}, *GOOD[1:]],
        [GOOD[0], {"key": "per_day", "value": "5"}, *GOOD[2:]],
        [GOOD[0], {"key": "per_day", "value": "x"}, *GOOD[2:]],
        [GOOD[0], GOOD[1], {"key": "publish_hour", "value": "25"}, *GOOD[3:]],
    ):
        result = parse_settings(rows)
        assert not result.ok and result.paused and not result.publishing_allowed, rows


def test_read_settings_unreadable_sheet_means_paused():
    db, fake = make(empty_layout())
    fake.fail = 403
    result = read_settings(db)
    assert result.paused and not result.publishing_allowed and "could not be read" in result.reason


def test_events_pushed_as_text_once(tmp_path: Path):
    store = PipelineStore(tmp_path / "p.db")
    store.log_event("info", "uploaded", "clip1", "=HYPERLINK(evil)")
    db, fake = make(empty_layout())
    assert sheet_db.push_events(store, db) == 1
    assert sheet_db.push_events(store, db) == 0  # already synced
    row = fake.tabs["Events"][1]
    assert row[2] == "uploaded" and row[4] == "=HYPERLINK(evil)"  # sent RAW, not a formula
    assert all(call[0] != "DELETE" for call in fake.calls)


def test_analytics_history_keeps_dated_rows_and_pushes(tmp_path: Path):
    store = PipelineStore(tmp_path / "p.db")
    row = {
        "video_id": "abcdefghijk", "clip_id": "c1", "views": 5, "minutes_watched": 1.5,
        "avg_view_seconds": 12.0, "likes": 1, "comments": 0, "subscribers_gained": 0,
    }  # fmt: skip
    store.save_analytics([row])
    store.save_analytics([{**row, "views": 9}])  # same day: replaces
    assert [h["views"] for h in store.history("abcdefghijk")] == [9]
    db, fake = make(empty_layout())
    assert sheet_db.push_history(store, db) == 1
    assert fake.tabs["Analytics"][1][3] == "9"
    assert sheet_db.push_history(store, db) == 0


def test_clips_upsert_and_queue_status_writeback():
    tabs = empty_layout()
    tabs["Queue"].append(["https://youtu.be/dQw4w9WgXcQ?si=x", "t", "", "Amgad Samir"])
    db, fake = make(tabs)
    assert (
        sheet_db.push_clips(db, [{"clip_id": "c1", "title": "A", "publish_state": "scheduled"}])
        == 1
    )
    assert sheet_db.push_clips(db, [{"clip_id": "c1", "title": "A", "publish_state": "live"}]) == 1
    assert len(fake.tabs["Clips"]) == 2 and fake.tabs["Clips"][1][4] == "live"
    item = {
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "status": "sent",
        "clip_ids": "c1",
    }
    assert sheet_db.push_queue_status(db, [item, {"url": "https://youtu.be/zzzzzzzzzzz"}]) == 1
    assert fake.tabs["Queue"][1][6] == "sent" and fake.tabs["Queue"][1][7] == "c1"
    assert fake.tabs["Queue"][1][3] == "Amgad Samir"  # columns the tool does not own are kept


def test_allowed_sources():
    tabs = empty_layout()
    tabs["Sources"] += [
        ["Amgad Samir", "", "allowed"],
        ["Other", "", "blocked"],
        ["Paused", "", "paused"],
    ]
    db, _ = make(tabs)
    assert sheet_db.read_allowed_sources(db) == {"amgad samir"}


def test_google_error_names_the_reason():
    from clipping_ai.pipeline.google import _google_error

    response = httpx.Response(
        403,
        json={
            "error": {
                "status": "PERMISSION_DENIED",
                "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}],
            }
        },
    )
    error = _google_error(response, "analytics")
    assert isinstance(error, AIError)
    assert "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in error.message


def test_links_and_analytics_boundary():
    assert set(sheet_db.LINKS_TABS) | set(sheet_db.ANALYTICS_TABS) == set(sheet_db.TABS)
    assert not set(sheet_db.LINKS_TABS) & set(sheet_db.ANALYTICS_TABS)
    fake = FakeSheets({"Queue": [list(sheet_db.TABS["Queue"])]})
    links = SheetDB(
        URL,
        lambda: "tok",
        http=httpx.Client(transport=httpx.MockTransport(fake.handler)),
        tabs=sheet_db.LINKS_TABS,
    )
    problems = links.layout_problems()
    assert any("Sources" in p for p in problems)
    assert not any("Clips" in p or "Events" in p for p in problems)
