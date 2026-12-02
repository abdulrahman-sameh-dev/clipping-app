"""Routes for the shared "Clipping DB" sheet and the local stop switch.

`PUT /api/pipeline/db` saves the sheet link, `GET` shows the state (and with `?check=1` reads the
sheet to verify its layout and Settings), `POST /api/pipeline/db/push` copies events, analytics,
channel numbers, clip states and queue statuses into it. `PUT /api/pipeline/stop` is the local
stop switch that the background worker obeys.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from clipping_ai.errors import AIError, ErrorCategory
from clipping_ai.pipeline import google, sheet_db
from clipping_ai.pipeline.store import PipelineStore
from clipping_ai.settings import Settings
from clipping_ai.youtube.config import YouTubeSettings


class DbBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sheet_url: str = Field(min_length=1, max_length=2000)  # the LINKS file
    analytics_sheet_url: str | None = Field(default=None, max_length=2000)  # the ANALYTICS file


class StopBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stopped: bool
    cancel_scheduled: bool = False


def make_db(
    store: PipelineStore,
    settings: Settings,
    yt: YouTubeSettings,
    token_provider: Callable[[str], Callable[[], str]],
    http_client: httpx.Client | None,
) -> tuple[sheet_db.SheetDB, sheet_db.SheetDB]:
    """(links file, analytics file). With no separate analytics link both are the same file, so
    the old single-sheet setup keeps working, but each side only touches its own tabs."""
    url = store.db_sheet_url()
    if not url:
        raise AIError(
            ErrorCategory.INVALID_REQUEST,
            "Save the Clipping links sheet link first.",
            retryable=False,
        )
    if not google.is_authorised(settings.data_dir, "sheets_write", google.DEFAULT_CHANNEL, yt):
        raise AIError(
            ErrorCategory.INVALID_REQUEST,
            "Sign in to Google Sheets with write access first (Connections, or "
            "`uv run clipping-ai pipeline auth sheets_write`).",
            provider="google",
            retryable=False,
        )
    provider = token_provider("sheets_write")
    links = sheet_db.SheetDB(url, provider, http=http_client, tabs=sheet_db.LINKS_TABS)
    other = store.analytics_sheet_url() or url
    analytics = sheet_db.SheetDB(other, provider, http=http_client, tabs=sheet_db.ANALYTICS_TABS)
    return links, analytics


def push_all(
    store: PipelineStore,
    db: tuple[sheet_db.SheetDB, sheet_db.SheetDB],
    *,
    clip_rows: list[dict[str, Any]],
    queue_items: list[dict[str, Any]],
) -> dict[str, int]:
    """Copy everything pending to the sheet. Each part is independent: one failing part is
    logged locally and reported, and the others still run."""
    links, analytics = db
    counts: dict[str, int] = {}
    errors: dict[str, str] = {}
    parts: dict[str, Callable[[], int]] = {
        "events": lambda: sheet_db.push_events(store, analytics),
        "analytics": lambda: sheet_db.push_history(store, analytics),
        "channel": lambda: sheet_db.push_channel_stats(store, analytics),
        "clips": lambda: sheet_db.push_clips(analytics, clip_rows),
        "queue": lambda: sheet_db.push_queue_status(links, queue_items),
    }
    for name, run in parts.items():
        try:
            counts[name] = run()
        except AIError as exc:
            errors[name] = exc.message
            store.log_event("error", "sheet_push_failed", name, exc.message)
    if errors:
        counts["errors"] = len(errors)
    return {**counts}


def register_db_routes(
    app: FastAPI,
    *,
    store: PipelineStore,
    settings: Settings,
    yt: YouTubeSettings,
    http_client: httpx.Client | None,
    token_provider: Callable[[str], Callable[[], str]],
    clip_rows: Callable[[Request], list[dict[str, Any]]],
    queue_items: Callable[[], list[dict[str, Any]]],
    pending_videos: Callable[[], list[dict[str, Any]]],
    cancel_video: Callable[[str, str], bool],
) -> None:
    def state(check: bool) -> dict[str, Any]:
        url = store.db_sheet_url()
        out: dict[str, Any] = {
            "sheet_url": url or None,
            "analytics_sheet_url": store.analytics_sheet_url() or None,
            "write_connected": google.is_authorised(
                settings.data_dir, "sheets_write", google.DEFAULT_CHANNEL, yt
            ),
            "local_stop": store.local_stop(),
            "recent_events": store.recent_events(20),
        }
        if check and url:
            links, analytics = make_db(store, settings, yt, token_provider, http_client)
            remote = sheet_db.read_settings(links)
            out["layout_problems"] = {
                "links": links.layout_problems(),
                "analytics": analytics.layout_problems(),
            }
            out["remote"] = {
                "ok": remote.ok,
                "reason": remote.reason,
                "paused": remote.paused,
                "publishing_allowed": remote.publishing_allowed,
                "per_day": remote.per_day,
                "allowed_sources_only": remote.allowed_sources_only,
                "max_clip_seconds": remote.max_clip_seconds,
            }
        return out

    @app.get("/api/pipeline/db")
    def db_state(check: bool = False) -> dict[str, Any]:
        return state(check)

    @app.put("/api/pipeline/db")
    def db_set(body: DbBody) -> dict[str, Any]:
        google.sheet_ref(body.sheet_url)  # validates host and shape
        if body.analytics_sheet_url:
            google.sheet_ref(body.analytics_sheet_url)
            store.set_analytics_sheet_url(body.analytics_sheet_url.strip())
        store.set_db_sheet_url(body.sheet_url.strip())
        store.log_event("info", "db_sheet_set")
        return state(False)

    @app.post("/api/pipeline/db/push")
    def db_push(request: Request) -> dict[str, Any]:
        db = make_db(store, settings, yt, token_provider, http_client)
        return {
            "pushed": push_all(store, db, clip_rows=clip_rows(request), queue_items=queue_items())
        }

    @app.put("/api/pipeline/stop")
    def stop(body: StopBody) -> dict[str, Any]:
        """Stop only prevents NEW scheduling. Videos already uploaded private with a publishAt
        stay scheduled on YouTube and go public at that time unless cancelled: they are listed
        here, and `cancel_scheduled=true` removes their publishAt (they stay private)."""
        store.set_local_stop(body.stopped)
        store.log_event("warn" if body.stopped else "info", "local_stop", None, str(body.stopped))
        out: dict[str, Any] = {"local_stop": store.local_stop()}
        if not body.stopped:
            return out
        pending = pending_videos()
        cancelled: list[str] = []
        failed: list[dict[str, str]] = []
        if body.cancel_scheduled:
            for video in pending:
                try:
                    done = cancel_video(video["channel_id"], video["video_id"])
                except AIError as exc:
                    failed.append({"video_id": video["video_id"], "error": exc.message})
                    store.log_event("error", "cancel_failed", video["video_id"], exc.message)
                    continue
                if done:
                    cancelled.append(video["video_id"])
                    store.log_event("warn", "schedule_cancelled", video["video_id"])
                else:
                    failed.append({"video_id": video["video_id"], "error": "not scheduled now"})
        out.update(
            {
                "pending_before": pending,
                "cancelled": cancelled,
                "failed": failed,
                "still_scheduled": [v for v in pending if v["video_id"] not in cancelled],
                "note": "Stop prevents new scheduling only. Videos already scheduled on YouTube "
                "still go public at their time. To cancel one by hand: YouTube Studio > Content "
                "> the video > Visibility > Private (or change the date).",
            }
        )
        return out
