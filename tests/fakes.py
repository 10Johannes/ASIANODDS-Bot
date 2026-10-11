"""Fake HTTP transport and API doubles for tests.

The audit found ``AsianOddsClient`` builds its own ``requests.Session`` in
``__init__`` (:139) plus a second, uninjectable one-shot session (:143) used only
by ``GetPlacementInfo`` (:673). That second session is why a naive
``client.session = FakeSession()`` is not enough to test the placement path —
it would still open a real socket.

``FakeSession`` satisfies the same duck type (``request``, ``post``) and is
accepted by both, which makes the whole client testable without touching the
network. ``FakeAsianOddsClient`` goes further and stubs at the domain-method
level for tests that do not care about HTTP shapes.

No production module imports anything from this file.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

__all__ = [
    "FakeResponse",
    "FakeSession",
    "FakeTransport",
    "counting_transport",
]


class FakeResponse:
    """Minimal stand-in for ``requests.Response``.

    ``api.py`` reads ``.status_code``, ``.json()``, ``.text``, ``.content`` and
    ``.headers``. Providing all of them keeps the fakes honest: if production code
    starts reading a new attribute, these fakes raise ``AttributeError`` rather
    than silently returning something plausible.

    ``Content-Length`` is defaulted from the body so the M2 byte metric measures
    something real. It stays overridable because a test may want to simulate a
    server that reports no length at all.
    """

    def __init__(
        self,
        payload: Any = None,
        status_code: int = 200,
        text: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.status_code = status_code
        if text is not None:
            self.text = text
        elif payload is None:
            self.text = ""
        else:
            self.text = json.dumps(payload)
        self._payload = payload
        # api.py sums len(resp.content) for the M2 byte metric.
        self.content = self.text.encode("utf-8")
        # ``headers`` is read by api._response_size (M2), which prefers
        # Content-Length and only falls back to raw.tell(). Absent headers mean
        # M2 measures zero, which is indistinguishable from "no bytes moved" --
        # so tests that care must set it explicitly.
        self.headers: Dict[str, str] = dict(headers or {})
        self.headers.setdefault("Content-Length", str(len(self.content)))
        self.url = "https://fake.local"
        self.reason = "OK" if status_code < 400 else "Error"

    def json(self) -> Any:
        if self._payload is not None:
            return self._payload
        if not self.text:
            raise ValueError("No JSON body")
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<FakeResponse {self.status_code} {self.text[:40]!r}>"


class FakeSession:
    """Duck-typed ``requests.Session``.

    Routes are matched on ``"METHOD url-prefix"`` or just ``"url-prefix"``. The
    first matching route wins, so register specific routes before general ones.
    A route may be a response, a list of responses served in order (useful for
    the F30 poll-amplification tests, which need the same endpoint to return
    different results across iterations), or a callable receiving
    ``(method, url, kwargs)``.

    Every request is recorded on ``.calls`` so tests can assert on request counts
    — which is exactly how metrics M1 (requests per bet lifecycle) and M2 (bytes
    per lifecycle) are measured.
    """

    def __init__(self, default: Optional["FakeResponse"] = None) -> None:
        self._routes: List[Tuple[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self._default = default if default is not None else FakeResponse({"Result": {}})

    def route(self, key: str, response: Any) -> "FakeSession":
        self._routes.append((key, response))
        return self

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        # The call is recorded *before* route resolution so that M1 (request
        # counting) never under-reports, even when a route raises. The response
        # bytes are stamped onto the same record afterwards so ``total_bytes``
        # (M2) is real: an earlier version left ``_response_bytes`` unset, so
        # ``total_bytes`` silently returned 0 for every session and the M2
        # baseline was unmeasurable.
        record: Dict[str, Any] = {
            "method": method.upper(),
            "url": url,
            "kwargs": kwargs,
            "_response_bytes": b"",
        }
        self.calls.append(record)
        full = f"{method.upper()} {url}"
        response: Any = None
        for key, routed in self._routes:
            if key == full or key in url:
                if isinstance(routed, list):
                    if not routed:
                        raise AssertionError(f"FakeSession ran out of queued responses for {key!r}")
                    response = routed.pop(0) if len(routed) > 1 else routed[0]
                elif callable(routed):
                    response = routed(method, url, kwargs)
                else:
                    response = routed
                break
        if response is None:
            response = self._default
        record["_response_bytes"] = getattr(response, "content", b"") or b""
        return response

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self.request("POST", url, **kwargs)

    def close(self) -> None:  # pragma: no cover - parity with requests.Session
        pass

    def mount(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        pass

    # -- metric helpers -------------------------------------------------

    @property
    def call_count(self) -> int:
        return len(self.calls)

    @property
    def total_bytes(self) -> int:
        """Total response bytes — the M2 metric, computed from recorded calls."""
        return sum(len(c.get("_response_bytes", b"")) for c in self.calls)

    def calls_to(self, fragment: str) -> List[Dict[str, Any]]:
        return [c for c in self.calls if fragment in c["url"]]


class FakeTransport:
    """Higher-level double for ``AsianOddsClient``.

    Use this when a test cares about *domain* results (``get_running_bets``,
    ``place_bet``) rather than HTTP shapes. Injects nothing and imports nothing
    from ``api.py``, so it stays stable across the Phase 7 refactor.
    """

    def __init__(self, **stubs: Any) -> None:
        self._stubs: Dict[str, Any] = dict(stubs)
        self.session = FakeSession()
        self._one_shot_session = self.session
        self.calls: List[Tuple[str, tuple, dict]] = []

    def set(self, name: str, value: Any) -> "FakeTransport":
        self._stubs[name] = value
        return self

    def __getattr__(self, name: str) -> Any:
        if name in self._stubs:
            stub = self._stubs[name]
            if callable(stub):
                def _record(*args: Any, **kwargs: Any) -> Any:
                    self.calls.append((name, args, kwargs))
                    return stub(*args, **kwargs)
                return _record
            return stub
        raise AttributeError(f"FakeTransport has no stub for {name!r}")

    # Common defaults so a bare FakeTransport is usable.
    @property
    def is_authenticated(self) -> bool:
        return True

    def ensure_authenticated(self) -> None:
        return None


def counting_transport(session: FakeSession) -> Callable[[], Tuple[int, int]]:
    """Return a callable giving ``(requests, bytes)`` for the M1/M2 metrics."""

    def _counts() -> Tuple[int, int]:
        return (session.call_count, session.total_bytes)

    return _counts