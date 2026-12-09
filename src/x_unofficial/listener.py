"""Continuous event listener: polls X timelines and emits events.

The web API has no push channel, so "waiting for events" here means a
long-running poller: every `interval` seconds it fetches the configured
timelines (notifications / home / own tweets), diffs them against what it has
already seen, and calls the registered handlers for each new item. The loop
runs until interrupted (Ctrl+C / `Listener.stop()`).

    from x_unofficial import XWebClient, Listener, session_for_account

    x = XWebClient(session_for_account("stderr_log"), "web-operations.json")
    l = Listener(x, sources=("notifications", "home"))
    l.on("notification", print)
    l.on("tweet", print)
    l.run()            # blocks; events arrive on the handlers

Handlers receive an `Event` (kind, source, data, raw). Unhandled kinds are
logged to stderr at debug level when X_DEBUG=1.
"""
from __future__ import annotations

import os
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

__all__ = ["Event", "Listener"]

Handler = Callable[["Event"], None]


@dataclass
class Event:
    kind: str          # "notification" | "home_item" | "tweet" | "error" | "start" | "stop"
    source: str        # "notifications" | "home" | "own_tweets"
    data: Any          # normalized item (dict) or error message
    raw: Any = None    # the raw GraphQL fragment
    ts: float = field(default_factory=time.time)


def _timeline(data: Any) -> dict:
    """The timeline part of a response.

    Timelines are nested differently per query:
    - notifications: viewer_v2.user_results.result.notification_timeline.timeline
    - home / latest: home.home_timeline_urt
    - user tweets:   user.result.timeline
    """
    d = data or {}
    if isinstance(d, dict) and "instructions" in d:
        return d
    candidates = [
        (((d.get("viewer_v2") or {}).get("user_results") or {}).get("result") or {}).get("notification_timeline", {}).get("timeline"),
        (d.get("home") or {}).get("home_timeline_urt"),
        ((d.get("user") or {}).get("result") or {}).get("timeline"),
    ]
    for c in candidates:
        if isinstance(c, dict) and "instructions" in c:
            return c
    return {}


def _entries(data: Any) -> list[dict]:
    """The entry list of a timeline response (instructions[].entries[])."""
    out: list[dict] = []
    for i in _timeline(data).get("instructions") or []:
        out.extend(i.get("entries") or [])
    return out


def _tweet_of(entry: dict) -> Optional[dict]:
    result = (((entry.get("content") or {}).get("itemContent") or {}).get("tweet_results") or {}).get("result")
    return result or None


def _tweet_view(r: dict) -> dict:
    # Tweet fragments come in two shapes: legacy (legacy.full_text, favorite_count)
    # and the newer one (details.full_text, counts.favorite_count).
    legacy = r.get("legacy") or {}
    details = r.get("details") or {}
    counts = r.get("counts") or {}
    core = r.get("core") or {}
    user = (((core.get("user_results") or {}).get("result") or {}).get("core") or {})
    return {
        "id": r.get("rest_id"),
        "text": legacy.get("full_text", details.get("full_text", "")),
        "author": user.get("screen_name") or legacy.get("user_id_str", ""),
        "authorId": legacy.get("user_id_str", ""),
        "createdAt": legacy.get("created_at", ""),
        "likes": legacy.get("favorite_count", counts.get("favorite_count")),
        "raw": r,
    }


class Listener:
    """Polls the given sources forever and emits events for new items.

    :param client: an `XWebClient`.
    :param sources: any of "notifications", "home" (home timeline), "latest"
                    (latest home), "own_tweets". Default: notifications + home.
    :param interval: seconds between polls (default 30).
    :param count: items fetched per poll (default 20).
    """

    def __init__(self, client: Any, sources: tuple[str, ...] = ("notifications", "home"), interval: float = 30.0, count: int = 20):
        self.client = client
        self.sources = tuple(sources)
        self.interval = interval
        self.count = count
        self._handlers: dict[str, list[Handler]] = {}
        self._seen: dict[str, set[str]] = {}
        self._stop = False

    # -- API ------------------------------------------------------------------

    def on(self, kind: str, handler: Handler) -> "Listener":
        """Register a handler for an event kind ("notification", "home_item", "tweet", "error", ...)."""
        self._handlers.setdefault(kind, []).append(handler)
        return self

    def stop(self) -> None:
        self._stop = True

    def run(self, first_poll: bool = True) -> None:
        """Block until `stop()` (or Ctrl+C). The first poll only seeds `seen`
        (no events) unless `first_poll` is True, in which case existing items
        are also emitted once."""
        self._emit(Event("start", "listener", {"sources": list(self.sources), "interval": self.interval}))
        try:
            signal.signal(signal.SIGINT, lambda *_: self.stop())
            signal.signal(signal.SIGTERM, lambda *_: self.stop())
        except ValueError:
            pass  # not in the main thread
        first = first_poll
        while not self._stop:
            for source in self.sources:
                if self._stop:
                    break
                try:
                    self._poll(source, first)
                except Exception as e:  # keep the loop alive; report via "error" events
                    self._emit(Event("error", source, str(e)))
                first = False
            if self._stop:
                break
            # sleep in small slices so stop() is responsive
            slept = 0.0
            while not self._stop and slept < self.interval:
                time.sleep(min(1.0, self.interval - slept))
                slept += 1.0
        self._emit(Event("stop", "listener", None))

    # -- internals --------------------------------------------------------------

    def _fetch(self, source: str) -> Any:
        c = self.client
        if source == "notifications":
            return c.notifications(self.count)
        if source == "home":
            return c.home_timeline(self.count)
        if source == "latest":
            return c.latest_timeline(self.count)
        if source == "own_tweets":
            return c.user_tweets(c.own_user_id(), self.count)
        raise ValueError(f"unknown source: {source}")

    def _poll(self, source: str, first: bool) -> None:
        data = self._fetch(source)
        seen = self._seen.setdefault(source, set())
        new: list[tuple[str, str, dict, dict]] = []
        for entry in _entries(data):
            if source == "notifications":
                # Items are TimelineTimelineItem wrapping a TimelineNotification:
                # icon (heart_icon, ...), rich_message (text), template (actor + target tweet).
                item = entry.get("content") or {}
                inner = item.get("content") or {}
                if inner.get("__typename") != "TimelineNotification":
                    continue
                key = entry.get("entry_id") or (inner.get("url") or {}).get("url") or id(entry)
                if key in seen:
                    continue
                seen.add(key)
                tpl = inner.get("template") or {}
                tweet = None
                for t in tpl.get("target_objects") or []:
                    r = (t.get("id_results") or {}).get("result")
                    if r and r.get("rest_id"):
                        tweet = _tweet_view(r)
                        break
                actors = [
                    (((u.get("id_results") or {}).get("result") or {}).get("core") or {}).get("screen_name")
                    for u in tpl.get("from_users") or []
                ]
                new.append((
                    "notification", source,
                    {
                        "type": inner.get("icon") or tpl.get("__typename") or "",
                        "message": (inner.get("rich_message") or {}).get("text", ""),
                        "actors": [a for a in actors if a],
                        "tweet": tweet,
                        "timestamp": inner.get("timestamp_ms"),
                        "id": key,
                    },
                    inner,
                ))
            else:
                r = _tweet_of(entry)
                if not r or not r.get("rest_id"):
                    continue
                key = r["rest_id"]
                if key in seen:
                    continue
                seen.add(key)
                kind = "tweet" if source == "own_tweets" else "home_item"
                new.append((kind, source, _tweet_view(r), entry))
        # keep the set bounded
        if len(seen) > 2000:
            self._seen[source] = set(list(seen)[-1000:])
        for kind, src, view, raw in new:
            if first or kind != "start":
                self._emit(Event(kind, src, view, raw))

    def _emit(self, e: Event) -> None:
        handlers = self._handlers.get(e.kind, [])
        if not handlers and os.environ.get("X_DEBUG"):
            print(f"[listener] unhandled event {e.kind} ({e.source})", file=sys.stderr)
        for h in handlers:
            try:
                h(e)
            except Exception as ex:
                print(f"[listener] handler for {e.kind} raised: {ex}", file=sys.stderr)
