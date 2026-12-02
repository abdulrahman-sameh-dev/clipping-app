"""What Stop does to videos already scheduled on YouTube (mocked calls, no live upload)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from clipping_ai.errors import AIError
from clipping_ai.pipeline import google
from clipping_ai.pipeline.db_routes import register_db_routes
from clipping_ai.pipeline.store import PipelineStore
from clipping_ai.settings import Settings
from clipping_ai.youtube.config import YouTubeSettings

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
VID = "vidAAAAAAAA"


def youtube(privacy: str, publish_at: datetime | None):
    calls: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        calls.append((request.method, request.url.path, body))
        if request.method == "GET":
            status = {"privacyStatus": privacy, "embeddable": True}
            if publish_at:
                status["publishAt"] = publish_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            return httpx.Response(200, json={"items": [{"id": VID, "status": status}]})
        return httpx.Response(200, json={})

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def cancel(privacy, publish_at):
    http, calls = youtube(privacy, publish_at)
    done = google.cancel_video_schedule(VID, lambda: "tok", now=NOW, http=http)
    return done, [c for c in calls if c[0] == "PUT"]


def test_cancel_removes_publish_at_and_keeps_private():
    done, puts = cancel("private", NOW + timedelta(hours=5))
    assert done and len(puts) == 1
    status = puts[0][2]["status"]
    assert status["privacyStatus"] == "private" and "publishAt" not in status
    assert status["embeddable"] is True  # other status fields are sent back unchanged


@pytest.mark.parametrize(
    ("privacy", "when"),
    [
        ("private", NOW - timedelta(minutes=1)),  # overdue: never touched
        ("public", None),  # already live
        ("private", None),  # never scheduled
    ],
)
def test_cancel_refuses_anything_not_waiting_for_a_future_release(privacy, when):
    done, puts = cancel(privacy, when)
    assert done is False and puts == []


def test_overdue_publish_at_cannot_be_moved_to_publish_now():
    http, calls = youtube("private", NOW - timedelta(minutes=1))
    with pytest.raises(AIError):
        google.set_video_publish_at(
            VID, NOW + timedelta(hours=1), lambda: "tok", now=NOW, http=http
        )
    assert not [c for c in calls if c[0] == "PUT"]
    http, calls = youtube("private", NOW + timedelta(hours=3))
    with pytest.raises(AIError):  # a new time in the past would publish at once
        google.set_video_publish_at(
            VID, NOW - timedelta(minutes=5), lambda: "tok", now=NOW, http=http
        )
    assert not [c for c in calls if c[0] == "PUT"]


def make_client(tmp_path: Path, cancel_video):
    store = PipelineStore(tmp_path / "p.db")
    pending = [
        {
            "clip_id": "c1",
            "video_id": VID,
            "channel_id": "UC1",
            "publish_at": (NOW + timedelta(hours=3)).isoformat(),
            "studio_url": None,
        }
    ]
    app = FastAPI()
    register_db_routes(
        app,
        store=store,
        settings=Settings(data_dir=tmp_path),
        yt=YouTubeSettings(),
        http_client=None,
        token_provider=lambda kind: lambda: "tok",
        clip_rows=lambda request: [],
        queue_items=lambda: [],
        pending_videos=lambda: pending,
        cancel_video=cancel_video,
    )
    return TestClient(app), store


def test_stop_alone_lists_pending_videos_and_says_they_stay_scheduled(tmp_path: Path):
    called: list[str] = []
    c, store = make_client(tmp_path, lambda ch, v: called.append(v) or True)
    r = c.put("/api/pipeline/stop", json={"stopped": True}).json()
    assert store.local_stop() and called == []
    assert [v["video_id"] for v in r["still_scheduled"]] == [VID]
    assert "still go public" in r["note"] and "Studio" in r["note"]


def test_stop_with_cancel_reconciles_and_reports_failures(tmp_path: Path):
    c, _ = make_client(tmp_path, lambda ch, v: True)
    r = c.put("/api/pipeline/stop", json={"stopped": True, "cancel_scheduled": True}).json()
    assert r["cancelled"] == [VID] and r["still_scheduled"] == []

    def boom(ch, v):
        raise AIError(google.ErrorCategory.PROVIDER_UNAVAILABLE, "offline", retryable=True)

    c, store = (
        make_client(tmp_path / "x", boom) if (tmp_path / "x").mkdir() is None else (None, None)
    )
    r = c.put("/api/pipeline/stop", json={"stopped": True, "cancel_scheduled": True}).json()
    assert store.local_stop() and r["failed"][0]["error"] == "offline"
    assert [v["video_id"] for v in r["still_scheduled"]] == [VID]
