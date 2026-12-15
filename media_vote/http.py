"""A small JSON-over-HTTP client on top of urllib.

Every client in media-vote goes through `Http`. It

- decodes JSON with `utf-8-sig` (Jellyfin prefixes its responses with a BOM),
- never puts a secret into a URL (keys travel in headers only), so URLs can be logged as is,
- records every call (method, URL, HTTP status) in `calls`, for the deletion manifest,
- refuses every method other than GET/HEAD unless `allow_write` is set. Jobs run with writes off
  unless they really need them, and in dry-run mode the destructive clients are built read-only,
  so a bug cannot turn a dry run into a deletion: the request is never sent.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any


class HttpError(Exception):
    def __init__(self, method: str, url: str, status: int | None, message: str):
        super().__init__(f"{method} {url}: {status if status is not None else 'no response'} {message}")
        self.method = method
        self.url = url
        self.status = status
        self.message = message


class WriteBlocked(Exception):
    """A write was attempted through a read-only client, or one outside its allowlist."""


class DataError(Exception):
    """A response that does not have the shape the caller relies on (e.g. no paging info)."""


@dataclass
class Call:
    method: str
    url: str
    status: int | None
    at: float
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"method": self.method, "url": self.url, "status": self.status, "at": self.at, "note": self.note}


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8-sig"))


@dataclass
class Http:
    base: str
    headers: dict[str, str] = field(default_factory=dict)
    allow_write: bool = False
    timeout: float = 60.0
    retries: int = 2
    calls: list[Call] = field(default_factory=list)
    name: str = ""
    # If set, the only writes this client may send: (METHOD, compiled path regex) pairs.
    write_allow: list[tuple[str, Any]] | None = None

    def url(self, path: str, params: dict[str, Any] | None = None) -> str:
        url = self.base.rstrip("/") + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(clean, doseq=True)
        return url

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        form: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        ok: tuple[int, ...] = (200, 201, 202, 204),
        timeout: float | None = None,
    ) -> Response:
        method = method.upper()
        url = self.url(path, params)
        if method not in ("GET", "HEAD"):
            if not self.allow_write:
                self.calls.append(Call(method, url, None, time.time(), "blocked: read-only client"))
                raise WriteBlocked(f"{self.name or self.base}: {method} {url} refused (read-only client)")
            if self.write_allow is not None and not any(
                    m == method and rx.fullmatch(path.split("?")[0]) for m, rx in self.write_allow):
                self.calls.append(Call(method, url, None, time.time(), "blocked: not on the allowlist"))
                raise WriteBlocked(f"{self.name or self.base}: {method} {path} is not on the allowlist")
        data = None
        hdrs = {"Accept": "application/json", **self.headers, **(headers or {})}
        if json_body is not None:
            data = json.dumps(json_body).encode()
            hdrs["Content-Type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        elif method in ("POST", "PUT", "DELETE"):
            data = b""
        # Only idempotent reads are retried: a POST/DELETE that timed out may have been applied.
        attempts = 1 + (self.retries if method in ("GET", "HEAD") else 0)
        last: Exception | None = None
        for attempt in range(attempts):
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                    body = resp.read()
                    status = resp.status
                    rh = {k.lower(): v for k, v in resp.headers.items()}
            except urllib.error.HTTPError as e:
                body = e.read() if e.fp else b""
                status = e.code
                rh = {k.lower(): v for k, v in (e.headers or {}).items()}
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last = e
                self.calls.append(Call(method, url, None, time.time(), f"error: {e}"))
                if attempt + 1 < attempts:
                    time.sleep(min(2**attempt, 5))
                    continue
                raise HttpError(method, url, None, str(e)) from e
            self.calls.append(Call(method, url, status, time.time()))
            # Jellyfin answers 503 for a while after start (its healthcheck is already green).
            if status in (502, 503, 504) and attempt + 1 < attempts:
                time.sleep(min(2**attempt, 5))
                continue
            if status not in ok:
                snippet = body[:300].decode("utf-8", "replace")
                raise HttpError(method, url, status, snippet)
            return Response(status, rh, body)
        raise HttpError(method, url, None, str(last))

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params).json()

    def call_log(self) -> list[dict[str, Any]]:
        return [c.as_dict() for c in self.calls]
