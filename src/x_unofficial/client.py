"""Python client for the x.com web app's private API (browser-session auth).

Port of the TypeScript `XWebClient` (src/web/client.ts). Auth is a captured
browser session (auth_token / ct0 / twid cookies + web bearer token); see
`session_for_account` and the login script `tmp-login-browser.mjs` at the
repo root. Zero dependencies (stdlib only).
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

WEB_API = "https://x.com/i/api"

__all__ = ["XWebClient", "XApiError", "session_for_account", "WEB_API"]


class XApiError(Exception):
    def __init__(self, message: str, status: Optional[int] = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


def _load(v: Any) -> Any:
    return json.load(open(v, encoding="utf-8")) if isinstance(v, (str, os.PathLike)) else v


def _has_value(v: Any) -> bool:
    """True if v contains at least one non-null, non-object leaf (real data, not {} / {a: null})."""
    if v is None:
        return False
    if isinstance(v, dict):
        return any(_has_value(x) for x in v.values())
    if isinstance(v, list):
        return any(_has_value(x) for x in v)
    return True


def _has_error_code(body: Any, code: int) -> bool:
    return isinstance(body, dict) and any(e.get("code") == code for e in (body.get("errors") or []))


def _default_transport(url: str, method: str, headers: dict, body: Optional[str] = None) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body.encode() if body else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def session_for_account(account: str, base_dir: str = ".") -> str:
    """Path of the per-account session file (web-session-<account>.json)."""
    p = os.path.join(base_dir, f"web-session-{account}.json")
    if not os.path.exists(p):
        raise FileNotFoundError(f"{p} not found — log in first (node tmp-login-browser.mjs with X_NAME={account})")
    return p


class XWebClient:
    """Client for the x.com web app's private API.

    Like the real web app, sends a fresh random `x-client-transaction-id`
    (base64 of 70 random bytes) with every request.

    :param session: a `WebSession` dict or a path to a session JSON file.
    :param operations: an operation set dict or a path to web-operations.json.
    :param transport: optional callable (url, method, headers, body) -> (status, text);
                      override for tests or proxies.
    :param retries: extra attempts for 226 "automated" rejections (default 3).
    :param retry_base_delay: base seconds for the 226 backoff, doubling per attempt (default 5).
    :param relogin: optional callable invoked on 344 "daily limit" or after 5 silent
                    CreateTweet rejections. It should obtain a fresh session (e.g. run a
                    browser login that rewrites the session file); if it returns a dict it
                    is applied directly, otherwise the session file is reloaded (when the
                    session was loaded from a path).
    :param relogin_delay: seconds to wait before a re-login; doubles after each re-login
                          that is itself rejected with 344 (60, 120, 240). Default 60.
    :param silent_retry_delay: seconds between CreateTweet attempts that X silently
                    rejected (200 + empty tweet_results). Default 3.
    """

    def __init__(
        self,
        session: Any,
        operations: Any,
        transport: Optional[Callable[..., tuple[int, str]]] = None,
        retries: int = 3,
        retry_base_delay: float = 5.0,
        relogin: Optional[Callable[[], Optional[dict]]] = None,
        relogin_delay: float = 60.0,
        silent_retry_delay: float = 3.0,
    ):
        self.session: dict = _load(session)
        self.session_path: Optional[str] = session if isinstance(session, (str, os.PathLike)) else None
        self.ops: dict = _load(operations)
        self._transport = transport or _default_transport
        self.retries = retries
        self.retry_base_delay = retry_base_delay
        self.relogin = relogin
        self.relogin_delay = relogin_delay
        self.silent_retry_delay = silent_retry_delay

    # -- plumbing -------------------------------------------------------------

    def headers(self) -> dict:
        s = self.session
        return {
            "authorization": f"Bearer {s['bearerToken']}",
            "cookie": s["cookieHeader"],
            "x-csrf-token": s["ct0"],
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": s.get("language", "ja"),
            "user-agent": s["userAgent"],
            "content-type": "application/json",
            "accept": "*/*",
            "origin": "https://x.com",
            "referer": "https://x.com/",
            # Per-request anti-bot header: base64 of 70 random bytes, like the web app.
            "x-client-transaction-id": base64.b64encode(os.urandom(70)).decode(),
        }

    def _reload_session(self) -> None:
        if self.session_path:
            self.session.update(_load(self.session_path))

    def _send(self, url: str, method: str, headers: dict, body: Optional[str] = None) -> Any:
        status, text = self._transport(url, method, headers, body)
        try:
            data: Any = json.loads(text) if text else None
        except ValueError:
            data = text
        if status >= 400:
            # X answers 404 with an empty body for some unknown/mismatched GraphQL endpoints.
            hint = (
                " (empty 404: the endpoint or its request shape may have changed, or it requires a header the real client sends)"
                if status == 404 and "/graphql/" in url and (not text or text == "{}")
                else ""
            )
            raise XApiError(f"{method} {url} -> HTTP {status}{hint}", status, data)
        return data

    def operation(self, name: str) -> dict:
        op = self.ops.get("operations", {}).get(name)
        if not op:
            raise KeyError(f"operation not found: {name}")
        return op

    def _extras(self, op: dict) -> tuple[Optional[dict], Optional[dict]]:
        seen = self.ops.get("observed", {}).get(op["name"]) or {}
        features = seen.get("features")
        if features is None and op.get("featureSwitches"):
            features = {f: self.ops.get("featureValues", {}).get(f, False) for f in op["featureSwitches"]}
        field_toggles = seen.get("fieldToggles")
        if field_toggles is None and op.get("fieldToggles"):
            field_toggles = {f: False for f in op["fieldToggles"]}
        return features, field_toggles

    def graphql(self, name: str, variables: Optional[dict] = None) -> Any:
        op = self.operation(name)
        features, field_toggles = self._extras(op)
        # Prefer the exact URL/method/keys observed in real browser traffic; fall back to the classic layout.
        req = op.get("request") or {
            "method": "GET" if op["kind"] == "query" else "POST",
            "url": f"{WEB_API}/graphql/{op['queryId']}/{name}",
            "keys": (
                ["variables", "features", "fieldToggles"]
                if op["kind"] == "query"
                else ["variables", "features", "fieldToggles", "queryId"]
            ),
        }
        variables = {k: v for k, v in (variables or {}).items() if v is not None}
        values: dict[str, Any] = {
            "variables": variables,
            "features": features,
            "fieldToggles": field_toggles,
            "queryId": op["queryId"],
            "id": op["queryId"],
            "operationName": name,
        }

        def pick(keys: list[str]) -> dict:
            return {k: values[k] for k in keys if values.get(k) is not None}

        def do_post(keys: list[str]) -> Any:
            # POST bodies always carry features/fieldToggles (X answers an empty 404 when
            # the keys are missing, even if empty) and queryId, like the web app's own POSTs.
            values.setdefault("features", {})
            values.setdefault("fieldToggles", {})
            return self._send(req["url"], "POST", self.headers(), body=json.dumps(pick(keys)))

        if req["method"] == "GET":
            qs = [(k, values[k] if isinstance(values[k], str) else json.dumps(values[k])) for k in req["keys"] if values.get(k) is not None]
            url = req["url"] + "?" + urllib.parse.urlencode(qs)
            try:
                res = self._send(url, "GET", self.headers())
            except XApiError as e:
                # Some queries (e.g. SearchTimeline) answer an empty 404 to GET; the web app sends them as POST.
                # Retry only when no real request shape was observed: an observed GET that 404s is a genuine failure.
                empty_404 = e.status == 404 and e.body in (None, "", {})
                if empty_404 and not op.get("request"):
                    res = do_post(["variables", "features", "fieldToggles", "queryId"])
                else:
                    raise
        else:
            # Mutating calls can be rejected with 226 "This request looks like it might be
            # automated" (intermittent) or 344 "daily limit" (per-session: re-logging in
            # clears it, but a fresh session created immediately after is rejected too, so
            # wait a bit before re-logging in). Retry 226 with growing backoff; hand 344
            # to the optional `relogin` hook.
            relogins = 0
            attempt = 0
            while True:
                exhausted = attempt >= self.retries
                try:
                    res = do_post(req["keys"])
                    body, thrown = res, None
                except XApiError as e:
                    if not (_has_error_code(e.body, 226) or _has_error_code(e.body, 344)):
                        raise
                    body, thrown = e.body, e
                if not (_has_error_code(body, 226) or _has_error_code(body, 344)):
                    break
                if _has_error_code(body, 344):
                    if self.relogin is None or relogins >= 3:
                        raise thrown or XApiError("344 daily limit (pass a `relogin` hook to re-login automatically)", 200, body)
                    relogins += 1
                    delay = self.relogin_delay * 2 ** (relogins - 1)  # 60s, 120s, 240s
                    print(f"[XWebClient] 344 daily limit: re-login {relogins}/3 in {delay:.0f}s", file=sys.stderr)
                    time.sleep(delay)
                    fresh = self.relogin()
                    if fresh:
                        self.session.update(fresh)
                    else:
                        self._reload_session()
                    continue
                if exhausted:
                    break
                time.sleep(self.retry_base_delay * 2**attempt)
                attempt += 1
        # X often answers 200 with `errors` and an empty `data` (e.g. a rejected post), so treat that as a failure too.
        if (res.get("errors") if isinstance(res, dict) else None) and not _has_value(res.get("data")):
            raise XApiError(
                "; ".join(f"{(e.get('code') or '')} {e.get('message', '')}".strip() for e in res["errors"]), 200, res
            )
        return res.get("data") if isinstance(res, dict) else res

    def relay(self, name: str, query_id: str, variables: dict) -> Any:
        """Call a Relay persisted query (POST /graphql/<queryId>/<name>).

        Relay queries require their `__relay_internal__pv__*` provided
        variables to be present; pass them in `variables` (False is fine).
        """
        variables = {k: v for k, v in variables.items() if v is not None}
        body = json.dumps({"variables": variables, "features": {}, "fieldToggles": {}, "queryId": query_id})
        res = self._send(f"{WEB_API}/graphql/{query_id}/{name}", "POST", self.headers(), body)
        if (res.get("errors") if isinstance(res, dict) else None) and not _has_value(res.get("data")):
            raise XApiError(
                "; ".join(f"{(e.get('code') or '')} {e.get('message', '')}".strip() for e in res["errors"]), 200, res
            )
        return res.get("data") if isinstance(res, dict) else res

    def rest(self, path: str, method: str = "GET", query: Optional[dict] = None, form: Optional[dict] = None) -> Any:
        url = WEB_API + (path if path.startswith("/") else "/" + path)
        if query:
            url += "?" + urllib.parse.urlencode(query)
        if form:
            return self._send(url, "POST", {**self.headers(), "content-type": "application/x-www-form-urlencoded"}, body=urllib.parse.urlencode(form))
        return self._send(url, method, self.headers())

    # -- read -----------------------------------------------------------------

    def me(self) -> Any:
        """The logged-in account (Viewer)."""
        return self.graphql("Viewer", {"withCommunitiesMemberships": True})

    def own_user_id(self) -> str:
        """Own numeric user id: from the session, else looked up via Viewer and cached."""
        if not self.session.get("userId"):
            v = self.me() or {}
            rid = (((v.get("viewer") or {}).get("user_results") or {}).get("result") or {}).get("rest_id")
            if not rid:
                raise RuntimeError("Could not resolve own user id from Viewer")
            self.session["userId"] = rid
        return self.session["userId"]

    def user_by_screen_name(self, screen_name: str) -> Any:
        return self.graphql("UserByScreenName", {"screen_name": screen_name})

    def user_by_id(self, user_id: str) -> Any:
        return self.graphql("UserByRestId", {"userId": user_id})

    def user_tweets(self, user_id: str, count: int = 20, cursor: Optional[str] = None) -> Any:
        return self.graphql("UserTweets", {"userId": user_id, "count": count, "cursor": cursor, "includePromotedContent": False, "withVoice": True})

    def tweet_detail(self, tweet_id: str, cursor: Optional[str] = None) -> Any:
        # withBirdwatchNotes is now a required variable (422 without it).
        return self.graphql(
            "TweetDetail",
            {"focalTweetId": tweet_id, "cursor": cursor, "with_rux_injections": False, "includePromotedContent": False, "withVoice": True, "withBirdwatchNotes": False},
        )

    def get_tweet(self, tweet_id: str) -> Optional[dict]:
        """The tweet with `tweet_id`, or None if it no longer exists (deleted tweets answer with an empty timeline)."""
        d = self.tweet_detail(tweet_id) or {}
        entries = []
        for i in (d.get("threaded_conversation_with_injections_v2") or {}).get("instructions") or []:
            entries.extend(i.get("entries") or [])
        r = None
        for e in entries:
            result = (((e.get("content") or {}).get("itemContent") or {}).get("tweet_results") or {}).get("result")
            if result and result.get("rest_id") == tweet_id:
                r = result
                break
        if not r:
            return None
        legacy = r.get("legacy") or {}
        return {
            "id": r.get("rest_id"),
            "text": legacy.get("full_text", ""),
            "authorId": legacy.get("user_id_str", ""),
            "author": ((((r.get("core") or {}).get("user_results") or {}).get("result") or {}).get("core") or {}).get("screen_name") or legacy.get("user_id_str", ""),
            "createdAt": legacy.get("created_at", ""),
            "raw": r,
        }

    def home_timeline(self, count: int = 20, cursor: Optional[str] = None) -> Any:
        return self.graphql("HomeTimeline", {"count": count, "cursor": cursor, "includePromotedContent": False, "latestControlAvailable": True})

    def latest_timeline(self, count: int = 20, cursor: Optional[str] = None) -> Any:
        return self.graphql("HomeLatestTimeline", {"count": count, "cursor": cursor, "includePromotedContent": False, "latestControlAvailable": True})

    def search(self, raw_query: str, product: str = "Latest", count: int = 20, cursor: Optional[str] = None) -> Any:
        return self.graphql("SearchTimeline", {"rawQuery": raw_query, "count": count, "cursor": cursor, "querySource": "typed_query", "product": product})

    def notifications(self, count: int = 20, cursor: Optional[str] = None, timeline_type: str = "All") -> Any:
        """Notification timeline.

        The web app moved to a Relay persisted query (`notificationsQuery`,
        queryId 4YyU2z69DJqNMTdzPyWHjw); the old `NotificationsTimeline`
        queryId now answers a runtime "Internal server error". Relay requires
        its provided variables to be defined, so send them (False is fine).
        `timeline_type` is one of "All", "Priority", "Mentions".
        The timeline is nested at
        `viewer_v2.user_results.result.notification_timeline.timeline`.
        """
        pv = {
            "__relay_internal__pv__replydownvoteenabledrelayprovider": False,
            "__relay_internal__pv__timelineuserbioautotranslationrelayprovider": False,
            "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider": False,
            "__relay_internal__pv__xclientsfeaturestranslationgroktranslatedpostenabledrelayprovider": False,
            "__relay_internal__pv__xclientsfeaturestranslationnoteautotranslationenabledrelayprovider": False,
            "__relay_internal__pv__xclientsfeaturestweetcomponentsgrokanalyzepostrelayprovider": False,
            "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider": False,
            "__relay_internal__pv__xclientsfeaturestweetliveeventpostcontextliveeventpostcontextenabledrelayprovider": False,
            "__relay_internal__pv__xclientsfeaturestweetsportspostcontextenabledrelayprovider": False,
        }
        return self.relay(
            "notificationsQuery",
            "4YyU2z69DJqNMTdzPyWHjw",
            {**pv, "timelineType": timeline_type, "count": count, "cursor": cursor},
        )

    def bookmarks(self, count: int = 20, cursor: Optional[str] = None) -> Any:
        return self.graphql("Bookmarks", {"count": count, "cursor": cursor, "includePromotedContent": False})

    def likers(self, tweet_id: str, count: int = 20, cursor: Optional[str] = None) -> Any:
        return self.graphql("Favoriters", {"tweetId": tweet_id, "count": count, "cursor": cursor, "includePromotedContent": False})

    def retweeters(self, tweet_id: str, count: int = 20, cursor: Optional[str] = None) -> Any:
        return self.graphql("Retweeters", {"tweetId": tweet_id, "count": count, "cursor": cursor, "includePromotedContent": False})

    # -- write ----------------------------------------------------------------

    def tweet(self, text: str, reply_to: Optional[str] = None, quote_url: Optional[str] = None) -> dict:
        """Posts a tweet and returns {"id", "raw"}.

        X silently rejects (200 + empty tweet_results) the first 1-4 CreateTweet calls
        of a fresh session while it warms up, and *every* call of an exhausted one.
        So: retry up to 5 times; if the rejections persist, re-login once (via the
        `relogin` hook, after `relogin_delay`) and retry.
        """
        variables: dict[str, Any] = {
            "tweet_text": text,
            "dark_request": False,
            "media": {"media_entities": [], "possibly_sensitive": False},
            "semantic_annotation_ids": [],
        }
        if reply_to:
            variables["reply"] = {"in_reply_to_tweet_id": reply_to, "exclude_reply_user_ids": []}
        if quote_url:
            variables["attachment_url"] = quote_url
        last: Optional[XApiError] = None
        relogins = 0
        while True:
            for t in range(5):
                raw = self.graphql("CreateTweet", variables)  # 226/344 handled inside graphql()
                id_ = (
                    (((raw or {}).get("create_tweet") or {}).get("tweet_results") or {}).get("result") or {}
                ).get("rest_id") or (
                    (((raw or {}).get("notetweet_create") or {}).get("tweet_results") or {}).get("result") or {}
                ).get("rest_id")
                if id_:
                    return {"id": id_, "raw": raw}
                last = XApiError("CreateTweet returned no tweet (the post was not created)", 200, raw)
                if t < 4:
                    time.sleep(self.silent_retry_delay)
            # 5 silent rejections in a row: the session is exhausted, not warming up.
            if self.relogin is None or relogins >= 1:
                raise last
            print("[XWebClient] CreateTweet silently rejected 5x: re-logging in", file=sys.stderr)
            time.sleep(self.relogin_delay)
            fresh = self.relogin()
            if fresh:
                self.session.update(fresh)
            else:
                self._reload_session()
            relogins += 1

    def delete_tweet(self, tweet_id: str) -> Any:
        return self.graphql("DeleteTweet", {"tweet_id": tweet_id, "dark_request": False})

    def like(self, tweet_id: str) -> Any:
        return self.graphql("FavoriteTweet", {"tweet_id": tweet_id})

    def unlike(self, tweet_id: str) -> Any:
        return self.graphql("UnfavoriteTweet", {"tweet_id": tweet_id, "dark_request": False})

    def retweet(self, tweet_id: str) -> Any:
        return self.graphql("CreateRetweet", {"tweet_id": tweet_id, "dark_request": False})

    def unretweet(self, tweet_id: str) -> Any:
        return self.graphql("DeleteRetweet", {"source_tweet_id": tweet_id, "dark_request": False})

    def bookmark(self, tweet_id: str) -> Any:
        return self.graphql("CreateBookmark", {"tweet_id": tweet_id})

    def unbookmark(self, tweet_id: str) -> Any:
        return self.graphql("DeleteBookmark", {"tweet_id": tweet_id, "dark_request": False})

    def follow(self, user_id: str) -> Any:
        return self.rest("/1.1/friendships/create.json", method="POST", form={"user_id": user_id, "include_profile_interstitial_type": "1", "skip_status": "true"})

    def unfollow(self, user_id: str) -> Any:
        return self.rest("/1.1/friendships/destroy.json", method="POST", form={"user_id": user_id, "include_profile_interstitial_type": "1", "skip_status": "true"})
