"""Plain HTTP for the sentry: standard library only. Everything that talks to the network goes through one `Http` object, so a test
(or a dry run) swaps that object and never touches a socket."""

import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional


class NetError(Exception):
    """The other side could not be reached at all (refused, timed out, reset, bad address). An HTTP error status is NOT this: it is a Response."""


class Response:
    def __init__(self, status: int, content: bytes = b""):
        self.status = status
        self.content = content

    @property
    def ok(self) -> bool:
        return self.status == 200

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))


class Http:
    def request(self, method: str, url: str, headers: Optional[Dict[str, str]] = None, body: Optional[bytes] = None,
                timeout: float = 5.0) -> Response:
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return Response(r.status, r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, e.read() if e.fp else b"")
        except Exception as e:                                   # URLError, socket.timeout, ValueError (bad URL), ...
            raise NetError("%s: %s" % (type(e).__name__, e))

    def get(self, url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 5.0) -> Response:
        return self.request("GET", url, headers, None, timeout)

    def send_json(self, method: str, url: str, payload: Any, headers: Optional[Dict[str, str]] = None,
                  timeout: float = 5.0) -> Response:
        h = dict(headers or {})
        h["Content-Type"] = "application/json"
        return self.request(method, url, h, json.dumps(payload).encode("utf-8"), timeout)

    def post_json(self, url: str, payload: Any, headers: Optional[Dict[str, str]] = None, timeout: float = 5.0) -> Response:
        return self.send_json("POST", url, payload, headers, timeout)

    def put_json(self, url: str, payload: Any, headers: Optional[Dict[str, str]] = None, timeout: float = 5.0) -> Response:
        return self.send_json("PUT", url, payload, headers, timeout)
