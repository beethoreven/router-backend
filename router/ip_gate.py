"""How many requests one IP may send to the whole service per day, counted before any app sees them.

Render's free plan includes a fixed amount of outbound traffic a month, shared by every app here, and a
refused request (401, 404) also costs a response. So the count covers every URL, unknown ones included.
Past the limit the answer is a 429 with no body and as few headers as possible; the next Taipei day
starts again from zero.

- The IP is read by shared.ip_limit.client_ip (a forged X-Forwarded-For doesn't change it) and is only a
  key in memory: never logged, never stored. The number of remembered IPs is capped there.
- ★ GET /health is never counted or refused: Render's own health check uses it, and refusing that makes
  Render restart the service. Its answer is about as small as the 429.
- ★ Requests an app has authenticated as coming from a trusted sender (LINE's webhook) are not counted and
  still get through when the IP is over its limit: all of LINE's messages come from a few IPs, and a
  refused one is a lost message. The path alone isn't enough, since anyone can post to it. The mount
  declares the path (Mount.signed_paths), the app checks the signature as it always does and then calls
  mark_trusted_sender(); without that mark, a request over the limit gets the bare 429, not the app's answer.
- Refused requests are counted in one log line a minute (shared.rejections), without the IP.
"""

from __future__ import annotations

from typing import Callable, Iterable

from werkzeug.wrappers import Request

from shared import ip_limit
from shared.rejections import RejectionLog

HEALTH_PATH = "/health"
_KIND = "requests"


class DailyIpGate:
    """WSGI middleware around the whole service. The counts belong to this object (one per build())."""

    def __init__(self, app: Callable, *, per_day: int, signed_paths: Iterable[str] = ()):
        self._app = app
        self._per_day = per_day
        self._signed_paths = frozenset(signed_paths)
        self._limiter = ip_limit.Limiter()
        self._rejections = RejectionLog("router")

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == HEALTH_PATH and environ.get("REQUEST_METHOD") in ("GET", "HEAD"):
            return self._app(environ, start_response)
        key = ip_limit.limit_key(ip_limit.client_ip(Request(environ)))
        if ip_limit.take_daily(self._limiter, key, _KIND, self._per_day):
            response = self._app(environ, start_response)
            if environ.get(ip_limit.TRUSTED_SENDER):
                ip_limit.give_back_daily(self._limiter, key, _KIND)
            return response
        if path in self._signed_paths:
            return self._only_if_trusted(environ, start_response)
        return self._refuse(start_response)

    def _refuse(self, start_response):
        self._rejections.note("超過每個 IP 每天的次數")
        start_response("429 Too Many Requests", [("Content-Length", "0")])
        return []

    def _only_if_trusted(self, environ, start_response):
        """Over the limit, on a signed path: let the app check the signature, and pass its answer on only
        if it marked the request."""
        answer = []

        def hold(status, headers, exc_info=None):
            answer[:] = [status, headers]
            return lambda _data: None

        body = self._app(environ, hold)
        if environ.get(ip_limit.TRUSTED_SENDER) and answer:
            start_response(*answer)
            return body
        if hasattr(body, "close"):
            body.close()
        return self._refuse(start_response)
