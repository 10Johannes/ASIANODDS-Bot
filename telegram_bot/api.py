from __future__ import annotations
import asyncio
import hashlib
import json
import socket
import threading
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
import re
import requests
from requests.adapters import HTTPAdapter

from .metrics import endpoint_of, record_request
from urllib3.util.retry import Retry

# Prefer IPv4 — avoids intermittent getaddrinfo failures on Windows with broken IPv6 DNS.
try:
    import urllib3.util.connection as _urllib3_connection

    def _allowed_gai_family() -> int:
        return socket.AF_INET

    _urllib3_connection.allowed_gai_family = _allowed_gai_family
except Exception:
    pass

DEFAULT_LOGIN_URL = "https://webapi.asianodds88.com/AsianOddsService/Login"


def _raise_if_maintenance_response(data: Dict[str, Any], endpoint: str) -> None:
    from .maintenance import AsianOddsMaintenanceError, response_indicates_maintenance

    is_maint, reason = response_indicates_maintenance(data)
    if is_maint:
        raise AsianOddsMaintenanceError(
            reason or f"AsianOdds API maintenance ({endpoint})"
        )


def _build_http_session() -> requests.Session:
    """HTTP session with retries for safe (read-only) requests only.

    ``POST`` is deliberately **not** retried by the transport. A PlaceBet whose
    response is lost can still have been accepted by the bookmaker; re-sending
    the identical body (same ``PlaceBetId``) creates a second ticket under the
    same ``BetPlacementReference``. That is exactly the observed double-bet
    shape: two tickets 6-9 seconds apart sharing one reference. Read-only GETs
    are safe to retry; every POST either has its own bounded retry loop (login)
    or is sent one-shot (PlaceBet, GetPlacementInfo).
    """
    session = requests.Session()
    retry = Retry(
        total=5,
        connect=5,
        read=3,
        backoff_factor=1.5,
        status_forcelist=(429, 502, 503, 504),
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _response_size(resp: requests.Response) -> int:
    """Response body size in bytes, for M2.

    Prefers the ``Content-Length`` header and falls back to the materialised
    content. Deliberately never raises and never forces a body read: ``raw`` is
    not always populated (a streamed or error response can have ``raw is None``),
    and touching ``resp.content`` on a response the caller has not consumed would
    change behaviour for a metric.

    When neither is available the value is 0, which means "unknown" -- and unknown
    is preferable to a wrong number when the number is being used to attribute
    bandwidth.
    """
    try:
        header = resp.headers.get("Content-Length")
        if header is not None:
            return int(header)
    except (AttributeError, TypeError, ValueError):
        pass
    try:
        raw = getattr(resp, "raw", None)
        length = getattr(raw, "tell", None)
        if callable(length):
            return max(0, int(length()))
    except (AttributeError, TypeError, ValueError, OSError):
        pass
    return 0


def _estimate_body_bytes(kwargs: Dict[str, Any]) -> int:
    """Approximate request bytes sent, for M2's outbound half.

    Counts all three shapes this API uses, not just ``json=``:

    * ``json=`` -- the POST bodies (PlaceBet, GetPlacementInfo, ...).
    * ``data=`` -- form payloads, if any endpoint ever uses one.
    * ``params=`` -- **query strings on the GET endpoints.** These are real bytes
      on the wire and are the entire request payload for endpoints like
      ``GetMatches?sport=1``. Counting only ``json=`` would report zero outbound
      bytes for every GET, which reads as "these calls are free" -- exactly the
      wrong conclusion when sizing F30.

    The figure excludes the request line, headers and auth tokens, so it is a
    lower bound on true wire bytes. That is stated here rather than dressed up:
    the point is attribution between endpoints, not byte-exact accounting.
    """
    total = 0

    body = kwargs.get("json")
    if body is not None:
        try:
            total += len(json.dumps(body, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            pass

    params = kwargs.get("params")
    if isinstance(params, dict):
        for key, value in params.items():
            try:
                total += len(f"{key}={value}".encode("utf-8")) + 1  # +1 for '&'
            except (TypeError, ValueError):
                continue
    elif isinstance(params, str):
        total += len(params.encode("utf-8"))

    data = kwargs.get("data")
    if isinstance(data, (bytes, bytearray)):
        total += len(data)
    elif isinstance(data, str):
        total += len(data.encode("utf-8"))

    return total


def _wrap_network_error(exc: requests.exceptions.RequestException) -> Exception:
    err = str(exc)
    if "getaddrinfo failed" in err or "NameResolutionError" in err or "Failed to resolve" in err:
        return Exception(
            "Cannot reach AsianOdds API (DNS lookup failed for webapi.asianodds88.com). "
            "Check your internet connection, disable VPN/proxy if misconfigured, or try "
            "flushing DNS (ipconfig /flushdns) and using DNS 8.8.8.8 / 1.1.1.1."
        )
    if isinstance(exc, requests.exceptions.Timeout):
        return Exception("AsianOdds API request timed out. Check your network and try again.")
    return exc


# ---------------------------------------------------------------------------
# Documented AsianOdds error taxonomy (plan §FIX-09).
#
# The raw ``Code`` is deliberately preserved on the exception so callers can log
# or branch on it; the category is the semantic meaning. Positive codes are
# informational and never raise. ``retryable`` is advisory only: -200 (bet may
# still be in transit) is explicitly NOT retryable because a blind retry can
# double-place; -5000 is an internal error that may be retried with backoff.
# ---------------------------------------------------------------------------

ERROR_AUTH = "AUTH"
ERROR_RETRY = "RETRY"
ERROR_WAIT = "WAIT"
ERROR_UNKNOWN = "UNKNOWN"
ERROR_REJECT = "REJECT"
ERROR_MAINTENANCE = "MAINTENANCE"
ERROR_EMPTY_HISTORY = "EMPTY_HISTORY"
ERROR_INFO = "INFO"


class AsianOddsErrorInfo(NamedTuple):
    """Semantic classification of an AsianOdds API response code."""

    category: str
    retryable: bool
    wait_seconds: Optional[float] = None


_WAIT_SECONDS_RE = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s\b)", re.IGNORECASE
)
_WAIT_BARE_RE = re.compile(
    r"(?:wait|retry|try\s+again|after)\D{0,24}?(\d+(?:\.\d+)?)", re.IGNORECASE
)


def parse_wait_seconds(message: Optional[str]) -> Optional[float]:
    """Extract the wait interval carried by documented rate-limit messages."""
    text = str(message or "").strip()
    if not text:
        return None
    match = _WAIT_SECONDS_RE.search(text)
    if match is None:
        match = _WAIT_BARE_RE.search(text)
    if match is None:
        return None
    try:
        value = float(match.group(1))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def classify_api_error(code: Any, message: Optional[str] = "") -> AsianOddsErrorInfo:
    """Map an AWA response code to its documented semantic category."""
    try:
        code_int = int(code)
    except (TypeError, ValueError):
        return AsianOddsErrorInfo(ERROR_UNKNOWN, False)

    if code_int >= 0:
        # 200/300/400/... are informational or partial-success states, not errors.
        return AsianOddsErrorInfo(ERROR_INFO, False)

    if code_int == -1:
        return AsianOddsErrorInfo(ERROR_AUTH, False)
    if code_int == -100:
        return AsianOddsErrorInfo(ERROR_RETRY, True)
    if code_int == -200:
        # Bet acceptance is not ready: the bet may already be in transit.
        return AsianOddsErrorInfo(ERROR_UNKNOWN, False)
    if code_int == -810:
        return AsianOddsErrorInfo(ERROR_WAIT, True, parse_wait_seconds(message))
    if code_int == -1000:
        return AsianOddsErrorInfo(ERROR_EMPTY_HISTORY, False)
    if -1216 <= code_int <= -1200:
        # GetPlacementInfo failures: upstream price data is not ready yet.
        return AsianOddsErrorInfo(ERROR_RETRY, True)
    if -1305 <= code_int <= -1300:
        return AsianOddsErrorInfo(ERROR_REJECT, False)
    if code_int == -1601:
        return AsianOddsErrorInfo(ERROR_MAINTENANCE, True)
    if code_int == -5000:
        return AsianOddsErrorInfo(ERROR_UNKNOWN, True)
    return AsianOddsErrorInfo(ERROR_UNKNOWN, False)


class AsianOddsApiError(Exception):
    """Base class for semantic API errors raised from a parsed JSON body."""

    def __init__(
        self,
        code: int,
        message: str,
        endpoint: str = "",
        info: Optional[AsianOddsErrorInfo] = None,
    ) -> None:
        self.code = code
        self.message = message
        self.endpoint = endpoint
        self.info = info if info is not None else classify_api_error(code, message)
        super().__init__(message)


class AsianOddsAuthError(AsianOddsApiError):
    pass


class AsianOddsRetryError(AsianOddsApiError):
    pass


class AsianOddsWaitError(AsianOddsApiError):
    pass


class AsianOddsUnknownError(AsianOddsApiError):
    pass


class AsianOddsRejectedError(AsianOddsApiError):
    pass


class AsianOddsEmptyHistoryError(AsianOddsApiError):
    pass


def _api_error_message(data: Any) -> str:
    """Collect the human-readable part of an error response for logs/tests."""
    parts: List[str] = []
    if isinstance(data, dict):
        for key in ("Message", "TextMessage", "Error", "Reason", "detail", "message"):
            value = data.get(key)
            if value:
                parts.append(str(value))
        result = data.get("Result")
        if isinstance(result, dict):
            for key in ("TextMessage", "Message", "Error", "Reason", "detail", "message"):
                value = result.get(key)
                if value:
                    parts.append(str(value))
        elif result is not None:
            parts.append(str(result))
    elif data is not None:
        parts.append(str(data))

    combined = " ".join(p for p in parts if p).strip()
    if combined:
        return combined
    try:
        return json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(data)


def _raise_api_error(code: int, message: str, endpoint: str) -> None:
    info = classify_api_error(code, message)
    detail = f"AsianOdds API error (Code {code}, {info.category}): {message}"
    if info.category == ERROR_WAIT and info.wait_seconds is not None:
        detail += f" [wait {info.wait_seconds:g}s]"

    error_type: type[AsianOddsApiError] = AsianOddsApiError
    if info.category == ERROR_AUTH:
        error_type = AsianOddsAuthError
    elif info.category == ERROR_RETRY:
        error_type = AsianOddsRetryError
    elif info.category == ERROR_WAIT:
        error_type = AsianOddsWaitError
    elif info.category == ERROR_UNKNOWN:
        error_type = AsianOddsUnknownError
    elif info.category == ERROR_REJECT:
        error_type = AsianOddsRejectedError
    elif info.category == ERROR_EMPTY_HISTORY:
        error_type = AsianOddsEmptyHistoryError
    # MAINTENANCE is raised by maintenance.AsianOddsMaintenanceError via
    # _raise_if_maintenance_response() before this point.
    raise error_type(code, detail, endpoint, info)


def extract_bet_placement_reference(data: Any) -> str:
    """Canonical PlaceBet reference: flat field first, nested list for legacy.

    The documented success shape is ``Result.BetPlacementReference``. Older
    responses (and existing tests) use ``Result.PlacementData[]``; accept both
    without rewriting the response body the caller receives.
    """
    result = data.get("Result") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        return ""
    flat = str(result.get("BetPlacementReference") or "").strip()
    if flat:
        return flat
    placements = result.get("PlacementData")
    records = placements if isinstance(placements, list) else [placements]
    for record in records:
        if isinstance(record, dict):
            ref = str(record.get("BetPlacementReference") or "").strip()
            if ref:
                return ref
    return ""


_MD5_HEX_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _password_md5_digest(password: str) -> str:
    """
    Return the MD5 hex digest required by the AsianOdds Login endpoint.

    Accepts either a plain-text password (hashed here) or a value that is
    already a 32-character MD5 hex string (used as-is, lowercased).
    """
    value = password.strip()
    if _MD5_HEX_RE.fullmatch(value):
        return value.lower()
    return hashlib.md5(value.encode()).hexdigest()


class AsianOddsClient:
    """
    Client for AsianOdds Web API.
    
    Authentication flow:
    1. Login once per bot run (get AOToken, AOKey, and service URL)
    2. Register (authorize the token within 60 seconds) — required, verified live
    3. Use AOToken header for all subsequent requests
    
    The session has no fixed lifetime — only an inactivity timeout (default 4
    minutes, configurable via session_timeout_seconds) that any API call resets.
    The client re-logs-in proactively once the inactivity window is nearly up,
    so requests are not wasted on an expired session; the 401/403 handler in
    _request remains as a backstop (e.g. IP change).
    
    Rate limits for GetFeeds:
    - Live Market (0): minimum 5 seconds between calls
    - Today Market (1): minimum 10 seconds between calls
    - Early Market (2): minimum 20 seconds between calls
    """
    
    LOGIN_URL = DEFAULT_LOGIN_URL

    # Minimum interval (seconds) between GetFeeds calls per market type
    _FEEDS_RATE_LIMITS: Dict[int, float] = {
        0: 5.0,   # Live
        1: 10.0,  # Today
        2: 20.0,  # Early
    }

    # F30 (plan §4.1): the account-wide bet lists (GetRunningBets /
    # GetNonRunningBets) are large. A short TTL lets one operation that walks
    # both lists reuse a single download instead of paying for it twice. The
    # guard against double-placement must NEVER read through this cache -- it
    # needs the freshest list or a just-placed bet is invisible (F31).
    _BETS_CACHE_TTL = 3.0

    # Login/Register are slow on the server side (measured 20-30s, occasionally
    # exceeding 30s) and occasionally fail transiently ("Login token error").
    _AUTH_MAX_ATTEMPTS = 3
    _AUTH_BACKOFF_SECONDS = 5.0

    # Server-side session inactivity timeout. Any successful API call resets it;
    # once the window is nearly up we re-login proactively. Default 4 minutes.
    SESSION_TIMEOUT_SECONDS = 240.0
    # Relogin when this much of the inactivity window remains, to cover the
    # ~20-50s login/register round trip before the session would actually die.
    _SESSION_TIMEOUT_BUFFER_SECONDS = 60.0
    
    def __init__(
        self,
        username: str,
        password: str,
        session: Optional[requests.Session] = None,
        one_shot_session: Optional[requests.Session] = None,
        odds_format: str = "00",  # 00=European/Decimal, MY=Malaysian, HK=Hong Kong
        default_bookies: str = "ALL",
        login_url: Optional[str] = None,
        session_timeout_seconds: Optional[float] = None,
    ) -> None:
        self.username = username.strip()
        self.password = password
        self.password_md5 = _password_md5_digest(password)
        self.session = session or _build_http_session()
        # One-shot POST used for the slow GetPlacementInfo call: the retrying
        # adapter on self.session would retry 502/read-timeouts up to 5x and turn
        # a single ~60s upstream failure into a multi-minute hang.
        # Injectable so tests can fake this path too -- it was a second,
        # uninjectable socket until the test seam landed.
        self._one_shot_session = one_shot_session if one_shot_session is not None else requests.Session()
        self.login_url = (login_url or self.LOGIN_URL).strip()
        self.odds_format = odds_format
        self.default_bookies = default_bookies
        try:
            self._session_timeout_seconds = max(
                0.0, float(session_timeout_seconds if session_timeout_seconds is not None else self.SESSION_TIMEOUT_SECONDS)
            )
        except (TypeError, ValueError):
            self._session_timeout_seconds = self.SESSION_TIMEOUT_SECONDS
        
        # Auth state
        self._ao_token: Optional[str] = None
        self._ao_key: Optional[str] = None
        self._service_url: Optional[str] = None
        self._last_activity: float = 0
        self._is_registered: bool = False
        # Serialize auth so concurrent callers (main loop + maintenance pings)
        # don't clobber each other's tokens mid-flight.
        self._auth_lock = threading.RLock()
        # True while login/register are in progress; suppresses the 401/403
        # auto-relogin in _request to avoid recursion.
        self._in_auth_call = False

        # Rate limiting: track last GetFeeds call time per market type
        self._last_feeds_call: Dict[int, float] = {}
        # Short-lived GetFeeds cache to avoid duplicate calls (resolver + enrich)
        self._feeds_cache: Dict[tuple, tuple[float, Dict[str, Any]]] = {}
        # F1 (plan §4.2): ``get_feeds_sync`` now runs on a worker thread, so the
        # feeds cache and the rate-limit clock are touched from more than one
        # thread. One lock guards both; ``_feeds_inflight`` single-flights
        # concurrent fetches for the same cache key so a burst (mirror poller +
        # resolver) cannot stampede the API.
        self._feeds_lock = threading.Lock()
        self._feeds_inflight: Dict[tuple, Dict[str, Any]] = {}

        # F30: short-lived cache for the account-wide bet lists. Own lock because
        # the acceptance poll runs on a worker thread (asyncio.to_thread) while
        # the main loop may touch the same client.
        self._bets_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._bets_cache_lock = threading.Lock()
    
    @property
    def is_authenticated(self) -> bool:
        """Whether we hold valid auth tokens for a session that is still fresh.

        The server-side session has no fixed lifetime — only an inactivity
        timeout (default 4 minutes; any API call resets it). While the bot runs
        it polls feeds/maintenance constantly, so the session usually never
        expires. If a request does come in after the session has sat idle for
        ~the timeout, we report it as unauthenticated so ``ensure_authenticated``
        performs a clean, proactive re-login instead of burning the request on an
        expired session (the 401/403 handler in ``_request`` is the backstop).
        """
        if not (self._ao_token and self._service_url):
            return False
        timeout = self._session_timeout_seconds - self._SESSION_TIMEOUT_BUFFER_SECONDS
        if timeout > 0 and self._last_activity and (time.time() - self._last_activity) >= timeout:
            return False
        return True
    
    def _update_activity(self) -> None:
        """Update last activity timestamp."""
        self._last_activity = time.time()
    
    def _get_headers(self, include_auth: bool = True) -> Dict[str, str]:
        """Build request headers."""
        headers = {"Accept": "application/json"}
        if include_auth and self._ao_token:
            headers["AOToken"] = self._ao_token
        if include_auth and self._ao_key:
            headers["AOKey"] = self._ao_key
        return headers

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """HTTP request with clearer errors for DNS/network failures.

        On 401/403 (server de-authorized us: IP change, session dropped) a fresh
        login is attempted once and the request is retried. Guarded so the auth
        calls themselves never recurse.

        Instrumentation (plan §1.3) wraps the single ``session.request`` call:
        this is the only choke point for every API call on the shared session, so
        counting here gives M1/M2/M9 per endpoint without touching any of the
        ~25 endpoint methods. Each attempt is recorded separately, including the
        401 retry -- a retry is a real request the bookmaker served.
        """
        headers = dict(kwargs.get("headers") or {})
        kwargs["headers"] = headers
        had_token = bool(headers.get("AOToken"))
        auth_retried = False
        endpoint = endpoint_of(url)
        while True:
            started = time.perf_counter()
            try:
                resp = self.session.request(method, url, **kwargs)
            except requests.exceptions.RequestException as exc:
                record_request(
                    endpoint,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    bytes_out=_estimate_body_bytes(kwargs),
                    ok=False,
                )
                raise _wrap_network_error(exc) from exc
            record_request(
                endpoint,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                bytes_in=_response_size(resp),
                # Note: _request has already folded any ``params=`` into the URL
                # inside ``requests``, so this measures the body/params it was
                # handed -- a lower bound on wire bytes, not the total.
                bytes_out=_estimate_body_bytes(kwargs),
                ok=resp.status_code < 400,
            )
            if (
                had_token
                and not auth_retried
                and not self._in_auth_call
                and resp.status_code in (401, 403)
            ):
                auth_retried = True
                self.relogin()
                kwargs["headers"] = self._get_headers()
                continue
            return resp

    def _get(self, url: str, **kwargs: Any) -> requests.Response:
        return self._request("GET", url, **kwargs)

    def _post(self, url: str, **kwargs: Any) -> requests.Response:
        return self._request("POST", url, **kwargs)
    
    def _parse_response(self, resp: requests.Response, endpoint: str) -> Dict[str, Any]:
        """Parse JSON response with error handling."""
        try:
            data = resp.json()
        except requests.exceptions.JSONDecodeError as e:
            error_msg = f"Invalid JSON response from {endpoint}: {e}"
            if resp.text:
                error_msg += f"\nResponse text: {resp.text[:500]}"
            raise Exception(error_msg) from e
        
        _raise_if_maintenance_response(data, endpoint)

        if not isinstance(data, dict):
            raise Exception(
                f"Unexpected response type from {endpoint}: expected dict, got {type(data).__name__}"
                f"\nResponse: {str(data)[:500]}"
            )

        # Check for API-level errors. Positive codes are informational; only
        # negative codes raise, now with the documented semantic taxonomy.
        code = data.get("Code", 0)
        try:
            code_int = int(code)
        except (TypeError, ValueError):
            code_int = 0
        if code_int < 0:
            _raise_api_error(code_int, _api_error_message(data), endpoint)

        return data
    
    def login(self) -> Dict[str, Any]:
        """
        Authenticate with AsianOdds and get tokens.
        Must call register() within 60 seconds after login to authorize the token.
        """
        params = {
            "username": self.username,
            "password": self.password_md5,
        }
        
        resp = self._get(
            self.login_url,
            params=params,
            headers={"Accept": "application/json"},
            timeout=60,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "Login")
        result = data.get("Result", {})
        
        if not result.get("SuccessfulLogin"):
            raise Exception(f"Login failed: {result.get('TextMessage', 'Unknown error')}")
        
        self._ao_token = result.get("Token")
        self._ao_key = result.get("Key")
        self._service_url = result.get("Url", "").rstrip("/")
        self._is_registered = False
        
        if not self._ao_token or not self._service_url:
            raise Exception("Login succeeded but missing Token or URL in response")
        
        self._update_activity()
        return data
    
    def register(self) -> Dict[str, Any]:
        """
        Complete authorization after login. Must be called within 60 seconds of
        login; without it the login token is not authorized server-side
        (IsLoggedIn returns "CurrentlyLoggedIn: false"). Returns "Login token
        error" if called twice on the same token.
        """
        if not self._service_url or not self._ao_token or not self._ao_key:
            raise Exception("Must login before registering")
        
        url = f"{self._service_url}/Register"
        params = {"username": self.username}
        
        resp = self._get(
            url,
            params=params,
            headers=self._get_headers(),
            timeout=60,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "Register")
        result = data.get("Result", {})
        
        if not result.get("Success"):
            raise Exception(f"Registration failed: {result.get('TextMessage', 'Unknown error')}")
        
        self._is_registered = True
        self._update_activity()
        return data
    
    def _authenticate_once(self) -> None:
        """Login + register. Caller must hold ``_auth_lock``.

        Register is required: the docs and live API confirm the login token is
        only authorized after Register (IsLoggedIn returns "CurrentlyLoggedIn:
        false" otherwise). Both happen once per bot run; the session is then
        kept alive indefinitely via keepalive pings.
        """
        self.login()
        self.register()

    def _authenticate_with_retries(self, *, force: bool) -> None:
        """Login + register (with retries), serialized under ``_auth_lock``.

        ``login()``/``register()`` take ~20-50s server-side and intermittently
        fail (read timeouts, HTTP 500), so a single attempt is not enough for a
        robust auth. Also prevents concurrent callers (feed loop plus the 30s
        maintenance ping) from racing and invalidating each other's tokens.
        """
        with self._auth_lock:
            if not force and self.is_authenticated:
                return
            last_exc: Optional[Exception] = None
            self._in_auth_call = True
            try:
                for attempt in range(self._AUTH_MAX_ATTEMPTS):
                    try:
                        self._authenticate_once()
                        return
                    except Exception as exc:  # noqa: BLE001 - any failure -> retry
                        last_exc = exc
                        if attempt < self._AUTH_MAX_ATTEMPTS - 1:
                            time.sleep(self._AUTH_BACKOFF_SECONDS * (attempt + 1))
            finally:
                self._in_auth_call = False
            raise Exception(
                f"Authentication failed after {self._AUTH_MAX_ATTEMPTS} attempts: {last_exc}"
            )

    def ensure_authenticated(self) -> None:
        """Ensure we have a valid authenticated session (login once per run)."""
        self._authenticate_with_retries(force=False)

    def relogin(self) -> None:
        """Force a fresh login, ignoring whether we already hold tokens.

        Used when the server de-authorizes our session (401/403: IP change,
        session dropped server-side) — the official docs say to log in again to
        regain access.
        """
        self._authenticate_with_retries(force=True)
    
    def is_logged_in(self) -> Dict[str, Any]:
        """Check if session is still active. Also resets the inactivity timeout."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/IsLoggedIn"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "IsLoggedIn")
        self._update_activity()
        return data
    
    def logout(self) -> Dict[str, Any]:
        """Logout and invalidate the session."""
        if not self._service_url:
            return {"Code": 0, "Result": {"Success": True}}
        
        url = f"{self._service_url}/Logout"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "Logout")
        
        # Clear auth state
        self._ao_token = None
        self._ao_key = None
        self._service_url = None
        self._is_registered = False
        
        return data
    
    # =========================================================================
    # Betting Methods
    # =========================================================================
    
    def get_sports(self) -> Dict[str, Any]:
        """Get list of available sports."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetSports"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetSports")
        self._update_activity()
        return data
    
    def get_leagues(
        self,
        *,
        sports_type: Optional[int] = None,
        market_type_id: int = 1,  # 0=Live, 1=Today, 2=Early
        bookies: Optional[str] = None,
        since: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Get leagues for a sport."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetLeagues"
        params: Dict[str, Any] = {
            "marketTypeId": market_type_id,
        }
        if sports_type is not None:
            params["sportsType"] = sports_type
        if bookies:
            params["bookies"] = bookies
        elif self.default_bookies:
            params["bookies"] = self.default_bookies
        if since is not None and since > 0:
            params["since"] = since
        
        resp = self._get(
            url,
            params=params,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetLeagues")
        self._update_activity()
        return data
    
    def get_matches(
        self,
        *,
        sports_type: Optional[int] = None,
        market_type_id: int = 1,  # 0=Live, 1=Today, 2=Early
        bookies: Optional[str] = None,
        leagues: Optional[str] = None,
        since: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Get matches/fixtures."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetMatches"
        params: Dict[str, Any] = {
            "marketTypeId": market_type_id,
        }
        if sports_type is not None:
            params["sportsType"] = sports_type
        if bookies:
            params["bookies"] = bookies
        elif self.default_bookies:
            params["bookies"] = self.default_bookies
        if leagues:
            params["leagues"] = leagues
        if since is not None and since > 0:
            params["since"] = since
        
        resp = self._get(
            url,
            params=params,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetMatches")
        self._update_activity()
        return data
    
    def _wait_for_feeds_rate_limit_sync(self, market_type_id: int) -> None:
        """Sleep if needed to respect AsianOdds GetFeeds rate limits.

        Blocking counterpart of the old async wait: it runs on the worker thread
        that :meth:`get_feeds_sync` occupies, never on the event loop. Only the
        read of ``_last_feeds_call`` is lock-guarded; the wait itself stays
        best-effort (the pre-F1 code never reserved the interval up front).
        """
        min_interval = self._FEEDS_RATE_LIMITS.get(market_type_id, 10.0)
        with self._feeds_lock:
            last_call = self._last_feeds_call.get(market_type_id, 0)
        elapsed = time.time() - last_call
        if elapsed < min_interval:
            time.sleep(min_interval - elapsed)

    async def get_feeds(
        self,
        *,
        sports_type: int,
        market_type_id: int = 1,  # 0=Live, 1=Today, 2=Early
        bookies: Optional[str] = None,
        leagues: Optional[str] = None,
        odds_format: Optional[str] = None,
        since: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Get odds/feeds for matches (async facade; see :meth:`get_feeds_sync`).

        F1 (plan §4.2): the body is synchronous ``requests`` I/O plus
        ``ensure_authenticated`` (which can ``time.sleep`` through an auth
        backoff and relogin). Running that inline froze the event loop for the
        whole call -- minutes in the worst case. ``asyncio.to_thread`` hands it to
        a worker thread; the coroutine name is preserved so every
        ``await client.get_feeds(...)`` call site is unchanged.
        """
        return await asyncio.to_thread(
            self.get_feeds_sync,
            sports_type=sports_type,
            market_type_id=market_type_id,
            bookies=bookies,
            leagues=leagues,
            odds_format=odds_format,
            since=since,
        )

    def get_feeds_sync(
        self,
        *,
        sports_type: int,
        market_type_id: int = 1,  # 0=Live, 1=Today, 2=Early
        bookies: Optional[str] = None,
        leagues: Optional[str] = None,
        odds_format: Optional[str] = None,
        since: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Blocking GetFeeds. Always runs off the event loop (see :meth:`get_feeds`).

        Rate limits (enforced automatically):
        - Live Market (0): 5 seconds between calls
        - Today Market (1): 10 seconds between calls
        - Early Market (2): 20 seconds between calls

        Concurrent callers for the same cache key are single-flighted: one
        thread fetches, the rest wait and then reuse the fresh cache entry, so a
        burst cannot stampede the API.
        """
        self.ensure_authenticated()

        cache_key = (sports_type, market_type_id, bookies or self.default_bookies, leagues, odds_format or self.odds_format, since)
        ttl = self._FEEDS_RATE_LIMITS.get(market_type_id, 10.0)

        # Fresh-cache fast path and single-flight leader election. ``cached``
        # holds the (possibly stale) entry the 429-exhaustion path falls back to,
        # matching pre-F1 behaviour.
        cached: Optional[tuple] = None
        while True:
            with self._feeds_lock:
                cached = self._feeds_cache.get(cache_key)
                if cached is not None and time.time() - cached[0] < ttl:
                    return cached[1]
                slot = self._feeds_inflight.get(cache_key)
                if slot is None:
                    slot = {"event": threading.Event(), "error": None}
                    self._feeds_inflight[cache_key] = slot
                    break
            # Another thread is already fetching this key: wait for it, then
            # either reuse its result (fresh cache) or re-raise its failure.
            slot["event"].wait()
            if slot["error"] is not None:
                raise slot["error"]

        try:
            return self._fetch_feeds(
                cache_key,
                cached,
                market_type_id,
                sports_type,
                bookies,
                leagues,
                odds_format,
                since,
            )
        except BaseException as exc:
            slot["error"] = exc
            raise
        finally:
            with self._feeds_lock:
                self._feeds_inflight.pop(cache_key, None)
                slot["event"].set()

    def _fetch_feeds(
        self,
        cache_key: tuple,
        cached: Optional[tuple],
        market_type_id: int,
        sports_type: int,
        bookies: Optional[str],
        leagues: Optional[str],
        odds_format: Optional[str],
        since: Optional[int],
    ) -> Dict[str, Any]:
        """Single-flight leader: rate-limit wait, request, retries, caching."""
        # Respect rate limits before making the request
        self._wait_for_feeds_rate_limit_sync(market_type_id)

        url = f"{self._service_url}/GetFeeds"
        params: Dict[str, Any] = {
            "sportsType": sports_type,
            "marketTypeId": market_type_id,
            "oddsFormat": odds_format or self.odds_format,
        }
        if bookies:
            params["bookies"] = bookies
        elif self.default_bookies:
            params["bookies"] = self.default_bookies
        if leagues:
            params["leagues"] = leagues
        if since is not None and since > 0:
            params["since"] = since

        # Retry logic for 429 rate limit responses and expired sessions.
        max_retries = 3
        auth_retried = False
        while True:
            resp = None
            for attempt in range(max_retries + 1):
                resp = self._get(
                    url,
                    params=params,
                    headers=self._get_headers(),
                    timeout=60,
                )

                if resp.status_code == 429:
                    if attempt < max_retries:
                        # Back off: use the rate limit interval + extra buffer
                        backoff = self._FEEDS_RATE_LIMITS.get(market_type_id, 10.0) * (attempt + 2)
                        time.sleep(backoff)
                        continue
                    if cached is not None:
                        with self._feeds_lock:
                            self._last_feeds_call[market_type_id] = time.time()
                        return cached[1]
                    break
                break

            # Server rejected our session; force a fresh login and retry once.
            if resp.status_code in (401, 403) and not auth_retried:
                auth_retried = True
                self.relogin()
                continue
            break

        # Record the time of this successful call for rate limiting
        with self._feeds_lock:
            self._last_feeds_call[market_type_id] = time.time()

        resp.raise_for_status()

        data = self._parse_feeds_response(resp, market_type_id, url, params)
        with self._feeds_lock:
            self._feeds_cache[cache_key] = (time.time(), data)
        self._update_activity()
        return data

    def _parse_feeds_response(
        self,
        resp: requests.Response,
        market_type_id: int,
        url: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Parse GetFeeds, honouring the documented ``-810`` wait interval."""
        for attempt in range(2):
            try:
                return self._parse_response(resp, "GetFeeds")
            except AsianOddsWaitError as exc:
                wait_seconds = exc.info.wait_seconds
                if attempt or wait_seconds is None:
                    raise
                # The server told us exactly how long to stay away. Respect it
                # before the single retry instead of hammering the feed endpoint.
                with self._feeds_lock:
                    self._last_feeds_call[market_type_id] = time.time()
                time.sleep(wait_seconds)
                next_resp = self._get(
                    url,
                    params=params,
                    headers=self._get_headers(),
                    timeout=60,
                )
                if next_resp.status_code in (401, 403):
                    self.relogin()
                    next_resp = self._get(
                        url,
                        params=params,
                        headers=self._get_headers(),
                        timeout=60,
                    )
                next_resp.raise_for_status()
                resp = next_resp
        raise AssertionError("unreachable")  # pragma: no cover

    def get_placement_info(
        self,
        *,
        game_id: int,
        game_type: str,  # H=Handicap, O=OverUnder, X=1X2
        is_full_time: int,  # 1=FullTime, 0=HalfTime
        bookies: str,
        market_type_id: int,
        odds_format: Optional[str] = None,
        odds_name: str,  # HomeOdds, AwayOdds, OverOdds, UnderOdds, DrawOdds
        sports_type: int,
        timeout: int = 60,
    ) -> Dict[str, Any]:
        """
        Get placement info (min/max stake, current odds) before placing a bet.

        Sent as a one-shot POST (no urllib3 retry adapter) with a generous read
        timeout: GetPlacementInfo can legitimately take 30-60s server-side (it
        aggregates prices from all bookies, like Login/Register), and the upstream
        often answers 502 after ~60s during degrades. A bounded one-shot call lets
        failures surface here promptly instead of hanging for minutes inside the
        requests Retry adapter.
        """
        self.ensure_authenticated()

        url = f"{self._service_url}/GetPlacementInfo"
        body = {
            "GameId": int(game_id),
            "GameType": game_type,
            "IsFullTime": int(is_full_time),
            "Bookies": bookies,
            "MarketTypeId": int(market_type_id),
            "OddsFormat": odds_format or self.odds_format,
            "OddsName": odds_name,
            "SportsType": int(sports_type),
            "Timeout": timeout,
        }
        # Body Timeout is the documented server-side wait. Keep the client read
        # deadline strictly longer than it, with a floor for slow upstreams.
        try:
            read_timeout = max(70.0, float(timeout) + 45.0)
        except (TypeError, ValueError):
            read_timeout = 70.0

        auth_retried = False
        endpoint = endpoint_of(url)
        while True:
            started = time.perf_counter()
            try:
                resp = self._one_shot_session.post(
                    url,
                    json=body,
                    headers=self._get_headers(),
                    timeout=(15, read_timeout),
                )
            except requests.exceptions.RequestException as exc:
                # Instrumented separately from _request: this path bypasses the
                # shared session by design (bounded timeout, no Retry adapter),
                # so without an explicit hook here GetPlacementInfo would be
                # invisible in /metrics -- and it is one of the most expensive
                # calls in the pipeline.
                record_request(
                    endpoint,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    bytes_out=_estimate_body_bytes({"json": body}),
                    ok=False,
                )
                raise _wrap_network_error(exc) from exc
            record_request(
                endpoint,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                bytes_in=_response_size(resp),
                bytes_out=_estimate_body_bytes({"json": body}),
                ok=resp.status_code < 500,
            )

            if resp.status_code in (401, 403) and not auth_retried:
                auth_retried = True
                self.relogin()
                continue

            if resp.status_code >= 500:
                snippet = (resp.text or "")[:300].strip().replace("\n", " ")
                raise Exception(
                    f"GetPlacementInfo upstream error (HTTP {resp.status_code}): {snippet or 'no body'}"
                    f" [game {game_id} {odds_name}]"
                )
            break

        resp.raise_for_status()

        data = self._parse_response(resp, "GetPlacementInfo")
        self._update_activity()
        return data
    
    def place_bet(
        self,
        *,
        game_id: int,
        game_type: str,  # H=Handicap, O=OverUnder, X=1X2
        is_full_time: int,  # 1=FullTime, 0=HalfTime
        market_type_id: int,
        odds_format: Optional[str] = None,
        odds_name: str,  # HomeOdds, AwayOdds, OverOdds, UnderOdds, DrawOdds
        sports_type: int,
        bookie_odds: str,  # e.g., "ISN:-0.84,SBO:-0.75"
        amount: float,
        place_bet_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Place a single bet.
        
        Note: It's recommended to call get_placement_info() before placing a bet.
        """
        self.ensure_authenticated()

        place_bet_id_value = ""
        if place_bet_id is not None:
            place_bet_id_value = str(place_bet_id).strip()
            if len(place_bet_id_value) > 40:
                raise ValueError("PlaceBetId must be at most 40 characters")

        url = f"{self._service_url}/PlaceBet"
        body: Dict[str, Any] = {
            "GameId": int(game_id),
            "GameType": game_type,
            "IsFullTime": int(is_full_time),
            "MarketTypeId": int(market_type_id),
            "OddsFormat": odds_format or self.odds_format,
            "OddsName": odds_name,
            "SportsType": int(sports_type),
            "BookieOdds": bookie_odds,
            "Amount": amount,
        }
        if place_bet_id_value:
            body["PlaceBetId"] = place_bet_id_value

        # PlaceBet is money-moving and therefore NEVER retried at the transport
        # layer. The shared session's Retry adapter used to retry POST on a read
        # timeout / 429 / 502, which silently sent the same PlaceBetId again and
        # produced two tickets under one BetPlacementReference. A one-shot POST
        # keeps the "at most one PlaceBet request per attempt" invariant: any
        # ambiguous transport failure surfaces to the caller, which stops instead
        # of re-sending (see telegram_bot._place_bet_immediately).
        #
        # A 401/403 is the one safe re-send: the server rejected the request
        # before processing it, so retrying after a fresh login cannot double-
        # place. Mirrors get_placement_info's auth retry.
        auth_retried = False
        endpoint = endpoint_of(url)
        while True:
            started = time.perf_counter()
            try:
                resp = self._one_shot_session.post(
                    url,
                    json=body,
                    headers=self._get_headers(),
                    timeout=(15, 60),
                )
            except requests.exceptions.RequestException as exc:
                record_request(
                    endpoint,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    bytes_out=_estimate_body_bytes({"json": body}),
                    ok=False,
                )
                raise _wrap_network_error(exc) from exc
            record_request(
                endpoint,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                bytes_in=_response_size(resp),
                bytes_out=_estimate_body_bytes({"json": body}),
                ok=resp.status_code < 400,
            )
            if resp.status_code in (401, 403) and not auth_retried:
                auth_retried = True
                self.relogin()
                continue
            break

        resp.raise_for_status()

        data = self._parse_response(resp, "PlaceBet")
        self._update_activity()
        
        # Check for placement errors
        result = data.get("Result", {})
        if isinstance(result, dict) and result.get("PlacementData") is None and data.get("Code") != 0:
            raise Exception(f"Bet placement failed: {result}")

        # F30: a successful placement changes the account-wide bet lists, so any
        # cached snapshot is now stale. Invalidate immediately rather than wait
        # out the TTL.
        self.invalidate_bets_cache()

        return data
    
    def get_market_count(
        self,
        *,
        sports_type: int,
        market_type_id: int = 1,
    ) -> Dict[str, Any]:
        """Get count of available markets."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetMarketCount"
        params = {
            "sportsType": sports_type,
            "marketTypeId": market_type_id,
        }
        
        resp = self._get(
            url,
            params=params,
            headers=self._get_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetMarketCount")
        self._update_activity()
        return data
    
    # =========================================================================
    # Bet Details Methods
    # =========================================================================
    
    def get_bets(self) -> Dict[str, Any]:
        """Get all bets (running and non-running). Max 150 bets returned."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetBets"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetBets")
        self._update_activity()
        return data
    
    def get_running_bets(self) -> Dict[str, Any]:
        """
        Get currently running bets. Max 50 bets returned.
        
        Response: {"Code": 0, "Data": [{bet}, ...]}
        Bet fields: HomeName, AwayName, BetType, Bookie, Odds, Stake, Status,
                    HdpOrGoal, GameType, LeagueName, KickoffTime, ReferenceNumber,
                    BetPlacementReference, Currency, SportsType, Term
        """
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetRunningBets"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetRunningBets")
        self._update_activity()
        return data
    
    def parse_running_bets(self, data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """
        Extract the list of running bets from a GetRunningBets or GetBets response.
        
        Response format: {"Code": 0, "Data": [...]} or {"Code": 300, "Data": null} (empty)
        BetType values:
          HDP: "HDP Home", "HDP Away"
          1X2: "1" (Home), "2" (Away), "X" (Draw)
          O/U: "Over", "Under"
        """
        # Code 300 = empty (no bets)
        if data.get("Code") == 300:
            return []
        # Documented format: {"Code": 0, "Data": [...]}
        if isinstance(data.get("Data"), list):
            return data["Data"]
        # Legacy/fallback: {"Result": {"RunningBets": [...]}}
        result = data.get("Result", {})
        if isinstance(result, dict):
            bets = result.get("RunningBets") or result.get("Bets") or []
            if isinstance(bets, list):
                return bets
        return []
    
    def get_non_running_bets(self) -> Dict[str, Any]:
        """
        Get non-running bets (pending, void, settled, etc.). Max 100 returned.

        See: https://ac88dev.atlassian.net/wiki/spaces/AWA/pages/352157772/2.4.+GetNonRunningBets

        Response: {"Code": 0, "Data": [{bet}, ...]} or {"Code": 300, "Data": null} (empty)
        Status values include: Pending, Won, Lost, Void, Rejected, Cancelled
        """
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetNonRunningBets"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetNonRunningBets")
        self._update_activity()
        return data

    # -- F30: short-lived account-wide bet-list cache ------------------------

    def _cached_bets_list(self, key: str, fetch: Any) -> Dict[str, Any]:
        """Return ``fetch()`` from cache when fresh, else fetch and store it."""
        now = time.time()
        with self._bets_cache_lock:
            entry = self._bets_cache.get(key)
            if entry is not None and (now - entry[0]) < self._BETS_CACHE_TTL:
                return entry[1]
        data = fetch()
        with self._bets_cache_lock:
            self._bets_cache[key] = (time.time(), data)
        return data

    def get_running_bets_cached(self) -> Dict[str, Any]:
        """``get_running_bets`` served from a snapshot at most ``_BETS_CACHE_TTL`` old.

        Deliberately separate from :meth:`get_running_bets`: the duplicate guard
        (``is_duplicate_running_bet``) must always read the uncached list, because
        a stale snapshot hides a bet that was just placed (F31).
        """
        return self._cached_bets_list("running", self.get_running_bets)

    def get_non_running_bets_cached(self) -> Dict[str, Any]:
        """``get_non_running_bets`` served from a short-lived snapshot (F30)."""
        return self._cached_bets_list("non_running", self.get_non_running_bets)

    def invalidate_bets_cache(self) -> None:
        """Drop any cached bet lists (called after a successful PlaceBet)."""
        with self._bets_cache_lock:
            self._bets_cache.clear()
    
    def get_bet_by_reference(self, reference: str) -> Dict[str, Any]:
        """Get bet details by placement reference."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetBetByReference"
        params = {"betReference": reference}
        
        resp = self._get(
            url,
            params=params,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetBetByReference")
        self._update_activity()
        return data

    def get_bet_by_reference_result(
        self, reference: str
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        """Look up a bet by reference, returning ``(Code, bet-or-None)``.

        The raw ``Code`` is returned rather than collapsed to a bool because the
        callers must be able to tell the cases apart (F32, plan section 3.2):

          * ``Code == 0`` with a dict   -> the bet exists.
          * ``Code == 0`` with ``None`` -> the API answered and the bet is not
            there (the reference is unknown/expired).
          * ``Code == -200`` -> the bet is still in transit. That is *not* "not
            placed"; it is exactly the ambiguous case F40 exists for, so it must
            map to UNKNOWN rather than CLEAR.
          * any other ``Code`` (401 auth, 429 rate limit, 5xx, ...) -> the lookup
            failed; also UNKNOWN.

        HTTP-level failures still raise (``raise_for_status``); callers treat a
        raise as UNKNOWN too. A malformed body yields ``(-1, None)`` -- UNKNOWN,
        never a silent "not found".
        """
        self.ensure_authenticated()

        url = f"{self._service_url}/GetBetByReference"
        params = {"betReference": reference}

        resp = self._get(
            url,
            params=params,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()

        try:
            data = resp.json()
        except requests.exceptions.JSONDecodeError:
            return (-1, None)

        code = data.get("Code", 0)
        if code != 0:
            return (int(code) if isinstance(code, int) else -1, None)

        self._update_activity()
        if isinstance(data.get("Data"), dict):
            return (0, data["Data"])
        if isinstance(data.get("Data"), list) and data["Data"]:
            first = data["Data"][0]
            return (0, first if isinstance(first, dict) else None)
        result = data.get("Result")
        if isinstance(result, dict):
            return (0, result)
        return (0, None)

    def get_bet_by_reference_optional(self, reference: str) -> Optional[Dict[str, Any]]:
        """Backwards-compatible wrapper: the bet dict only when ``Code == 0``.

        Prefer :meth:`get_bet_by_reference_result` anywhere the caller needs to
        distinguish "not found" from "lookup failed" (F32).
        """
        code, bet = self.get_bet_by_reference_result(reference)
        return bet if code == 0 else None

    def find_bet_by_placement_reference(
        self, reference: str, *, use_cache: bool = True
    ) -> Optional[Dict[str, Any]]:
        """Find a bet by its BetPlacementReference.

        Prefers the targeted ``GetBetByReference``; only then walks the two
        account-wide lists (F30). ``use_cache=True`` serves those list walks from
        the short-lived snapshot so a caller that consults both lists -- or calls
        this twice in quick succession -- pays for one download, not two. The
        snapshot is never used by the duplicate guard, which calls the uncached
        list methods directly.
        """
        ref = (reference or "").strip()
        if not ref:
            return None

        bet = self.get_bet_by_reference_optional(ref)
        if bet:
            return bet

        if use_cache:
            fetches = (self.get_running_bets_cached, self.get_non_running_bets_cached)
        else:
            fetches = (self.get_running_bets, self.get_non_running_bets)

        for fetch in fetches:
            try:
                payload = fetch()
            except Exception:
                continue
            for row in self.parse_running_bets(payload):
                if str(row.get("BetPlacementReference") or "").strip() == ref:
                    return row
        return None
    
    # =========================================================================
    # Account Methods
    # =========================================================================
    
    def get_account_summary(self) -> Dict[str, Any]:
        """Get account summary (credit, outstanding, P&L)."""
        self.ensure_authenticated()
        
        url = f"{self._service_url}/GetAccountSummary"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        
        data = self._parse_response(resp, "GetAccountSummary")
        self._update_activity()
        return data
    
    def get_balance(self) -> Dict[str, Any]:
        """Alias for get_account_summary for compatibility."""
        return self.get_account_summary()

    def get_bookies(self) -> Dict[str, Any]:
        """Get list of available bookies for the account."""
        self.ensure_authenticated()

        url = f"{self._service_url}/GetBookies"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=10,
        )
        resp.raise_for_status()

        data = self._parse_response(resp, "GetBookies")
        self._update_activity()
        return data

    def get_user_information(self) -> Dict[str, Any]:
        """Get user account information."""
        self.ensure_authenticated()

        url = f"{self._service_url}/GetUserInformation"
        resp = self._get(
            url,
            headers=self._get_headers(),
            timeout=10,
        )
        resp.raise_for_status()

        data = self._parse_response(resp, "GetUserInformation")
        self._update_activity()
        return data

    def get_history_statement(
        self,
        *,
        from_date: str,
        to_date: str,
        bookies: Optional[str] = None,
        hide_transactions: bool = False,
    ) -> Dict[str, Any]:
        """
        Get betting statement history (same data as AsianOdds web History).

        Dates must be mm/dd/yyyy strings. See GetHistoryStatement API docs.
        """
        self.ensure_authenticated()

        url = f"{self._service_url}/GetHistoryStatement"
        # The documented all-bookies keyword is uppercase ALL; preserve the
        # caller's spelling instead of lowercasing it.
        bookies_val = (bookies or self.default_bookies or "ALL").strip()
        params: Dict[str, Any] = {
            "from": from_date,
            "to": to_date,
            "bookies": bookies_val,
            "shouldHideTransactionData": "true" if hide_transactions else "false",
        }

        headers = self._get_headers()
        headers["Accept"] = "application/json"

        resp = self._get(
            url,
            params=params,
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()

        data = self._parse_response(resp, "GetHistoryStatement")
        self._update_activity()
        return data

    def get_bet_history_summary(
        self,
        *,
        date: str,
        bookies: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get bet history summary for one ``mm/dd/yyyy`` date.

        ``bookies`` is optional; when supplied it is sent verbatim.
        """
        self.ensure_authenticated()

        url = f"{self._service_url}/GetBetHistorySummary"
        params: Dict[str, Any] = {"date": date}
        if bookies:
            params["bookies"] = bookies

        resp = self._get(
            url,
            params=params,
            headers=self._get_headers(),
            timeout=30,
        )
        resp.raise_for_status()

        data = self._parse_response(resp, "GetBetHistorySummary")
        self._update_activity()
        return data


def parse_account_summary_fields(result: Any) -> Dict[str, float | str]:
    """
    Normalize GetAccountSummary Result fields.

    AsianOdds returns Credit (not AvailableCredit), TodayPnL, YesterdayPnL, etc.
    """
    if not isinstance(result, dict):
        result = {}

    def _num(*keys: str) -> float:
        for key in keys:
            if key in result and result[key] is not None:
                try:
                    return float(result[key])
                except (TypeError, ValueError):
                    pass
        return 0.0

    credit = _num("Credit", "AvailableCredit")
    return {
        "credit": credit,
        "currency": str(result.get("CreditCurrency") or result.get("Currency") or "").strip(),
        "outstanding": _num("Outstanding"),
        "today_pnl": _num("TodayPnL", "TodayPL"),
        "yesterday_pnl": _num("YesterdayPnL", "YesterdayPL"),
    }


def _parse_statement_amount(value: Any) -> float:
    if value is None:
        return 0.0
    text = str(value).strip().replace(" ", "").replace(",", "")
    if not text:
        return 0.0
    try:
        return float(text)
    except (TypeError, ValueError):
        return 0.0


def parse_history_statement(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalize GetHistoryStatement response.

    Docs: https://ac88dev.atlassian.net/wiki/spaces/AWA/pages/352092205/3.2.+GetHistoryStatement
    """
    result = data.get("Result")
    payload: Dict[str, Any] = data
    if isinstance(result, dict):
        payload = result

    items: list[Dict[str, Any]] = []
    raw_items = payload.get("BetHistoryStatementItems")
    if isinstance(raw_items, list):
        items = [row for row in raw_items if isinstance(row, dict)]

    def _tot(key: str) -> float:
        if payload.get(key) is not None:
            return _parse_statement_amount(payload[key])
        if data.get(key) is not None:
            return _parse_statement_amount(data[key])
        return 0.0

    normalized_items: list[Dict[str, Any]] = []
    for row in items:
        normalized_items.append(
            {
                "date_day": str(row.get("DateDay") or "").strip(),
                "date_day_name": str(row.get("DateDayName") or "").strip(),
                "remark": str(row.get("Remark") or "").strip(),
                "turnover": _parse_statement_amount(row.get("Turnover") or row.get("TurnOver")),
                "win_loss": _parse_statement_amount(row.get("WinLoss")),
                "commission": _parse_statement_amount(row.get("Commission")),
                "balance": _parse_statement_amount(row.get("Balance")),
            }
        )

    return {
        "items": normalized_items,
        "total_commission": _tot("TotalCommission"),
        "total_turnover": _tot("TotalTurnover") or _tot("TotalTurnOver"),
        "total_win_loss": _tot("TotalWinLoss"),
    }


# Backwards compatibility alias
PS3838Client = AsianOddsClient
