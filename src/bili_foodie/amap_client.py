"""Rate-limited Amap (高德开放平台) WebService API client with error classification and key redaction."""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable

import httpx

AMAP_BASE_URL = "https://restapi.amap.com"
_RETRYABLE_INFOCODES = {"10021", "10019", "10020"}
_AUTH_INFOCODES = {"10001", "10009"}
_QUOTA_INFOCODES = {"10003", "10044"}
_KEY_PARAM_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)


def redact_url(url: str) -> str:
    """Strip Amap key=... parameter from any URL or error message."""
    return _KEY_PARAM_RE.sub(r"\1<REDACTED>", url)


class AmapError(RuntimeError):
    """Base error raised for Amap WebService API failures."""

    def __init__(self, message: str, infocode: str = "") -> None:
        super().__init__(message)
        self.infocode = infocode


class AmapAuthError(AmapError):
    """Fatal API key or key-platform error (10001, 10009)."""


class AmapQuotaError(AmapError):
    """Fatal daily quota exhaustion error (10003, 10044)."""


class _TokenBucket:
    """Single shared burst=1 token bucket enforcing a strict maximum QPS."""

    def __init__(self, qps: float, sleep_fn: Callable[[float], None] = time.sleep) -> None:
        self._interval = 1.0 / max(0.1, float(qps))
        self._sleep = sleep_fn
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self) -> None:
        with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                self._sleep(self._next_allowed - now)
                now = time.monotonic()
            self._next_allowed = now + self._interval


class AmapClient:
    """HTTP client for Amap WebService API with burst=1 rate limiting and safe error handling."""

    def __init__(
        self,
        api_key: str,
        qps: float = 2.5,
        max_retries: int = 4,
        http_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key or not api_key.strip():
            raise AmapAuthError(
                "AMAP_API_KEY is missing. Register a free Amap Web服务 key at https://lbs.amap.com/.",
                infocode="10001",
            )
        self._api_key = api_key.strip()
        self._max_retries = max_retries
        self._sleep = sleep_fn
        self._bucket = _TokenBucket(qps=qps, sleep_fn=sleep_fn)
        self._own_client = http_client is None
        self._client = http_client or httpx.Client(timeout=20.0)
        self.calls_made = 0

    def close(self) -> None:
        if self._own_client:
            self._client.close()

    def _sanitize(self, text: str) -> str:
        return redact_url(text).replace(self._api_key, "<REDACTED>")

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        req_params = {k: v for k, v in params.items() if v is not None and v != ""}
        req_params["key"] = self._api_key
        url = f"{AMAP_BASE_URL}{path}"

        for attempt in range(self._max_retries):
            self._bucket.acquire()
            self.calls_made += 1
            try:
                resp = self._client.get(url, params=req_params)
            except httpx.HTTPError as exc:
                safe_msg = self._sanitize(str(exc))
                if attempt < self._max_retries - 1:
                    self._sleep(1.0 * (2**attempt))
                    continue
                raise AmapError(f"Amap network error on {path}: {safe_msg}") from None

            if resp.status_code >= 500 and attempt < self._max_retries - 1:
                self._sleep(1.0 * (2**attempt))
                continue
            if resp.status_code >= 400:
                raise AmapError(f"Amap HTTP {resp.status_code} on {path}")

            try:
                data = resp.json()
            except ValueError:
                raise AmapError(f"Amap returned non-JSON response on {path}") from None

            status = str(data.get("status", "0"))
            infocode = str(data.get("infocode", ""))
            info = self._sanitize(str(data.get("info", "")))

            if status == "1":
                return data

            if infocode in _RETRYABLE_INFOCODES and attempt < self._max_retries - 1:
                self._sleep(0.8 * (2**attempt))
                continue
            if infocode == "10009":
                raise AmapAuthError(
                    "Amap returned 10009 (USERKEY_PLAT_NOMATCH): this key is not a Web服务 platform key. "
                    "Create a 'Web服务' key in the Amap console (not Web端 JS API).",
                    infocode=infocode,
                )
            if infocode in _AUTH_INFOCODES:
                raise AmapAuthError(
                    f"Amap rejected AMAP_API_KEY (infocode={infocode}, info={info}). "
                    "Verify your Web服务 key in the Amap console.",
                    infocode=infocode,
                )
            if infocode in _QUOTA_INFOCODES:
                raise AmapQuotaError(
                    f"Amap daily quota exceeded (infocode={infocode}, info={info}).",
                    infocode=infocode,
                )
            raise AmapError(f"Amap API error on {path} (infocode={infocode}, info={info})", infocode=infocode)

        raise AmapError(f"Amap request to {path} exhausted retries after QPS throttling.", infocode="10021")

    def place_text(
        self,
        keywords: str,
        city: str | None = None,
        types: str = "050000|060000",
        offset: int = 10,
    ) -> list[dict[str, Any]]:
        """Search Chinese POIs via Amap v3/place/text with business fields."""
        params: dict[str, Any] = {
            "keywords": keywords,
            "types": types,
            "extensions": "all",
            "offset": str(offset),
            "page": "1",
        }
        if city:
            params["city"] = city
            params["citylimit"] = "true"
        data = self._get("/v3/place/text", params)
        pois = data.get("pois")
        return list(pois) if isinstance(pois, list) else []

    def geocode(self, address: str, city: str | None = None) -> tuple[float, float] | None:
        """Geocode a street or landmark clue to an approximate GCJ-02 (lng, lat)."""
        params: dict[str, Any] = {"address": address}
        if city:
            params["city"] = city
        try:
            data = self._get("/v3/geocode/geo", params)
        except (AmapAuthError, AmapQuotaError):
            raise
        except AmapError:
            return None
        geocodes = data.get("geocodes") or []
        if not geocodes:
            return None
        loc = str(geocodes[0].get("location") or "")
        if "," not in loc:
            return None
        parts = loc.split(",")
        try:
            return (float(parts[0]), float(parts[1]))
        except ValueError:
            return None

    def distance(
        self,
        origins: list[tuple[float, float]],
        destination: tuple[float, float],
        mode_type: int,
    ) -> list[dict[str, Any]]:
        """Batch distance measurement via v3/distance (type=1 driving, type=3 walking)."""
        if not origins:
            return []
        origins_str = "|".join(f"{lng:.6f},{lat:.6f}" for lng, lat in origins)
        dest_str = f"{destination[0]:.6f},{destination[1]:.6f}"
        data = self._get(
            "/v3/distance",
            {
                "origins": origins_str,
                "destination": dest_str,
                "type": str(mode_type),
            },
        )
        results = data.get("results")
        return list(results) if isinstance(results, list) else []

    def transit(
        self,
        origin: tuple[float, float],
        destination: tuple[float, float],
        city: str,
        cityd: str | None,
        date: str,
        time_str: str,
    ) -> dict[str, Any]:
        """Integrated public transit route via v3/direction/transit/integrated."""
        params: dict[str, Any] = {
            "origin": f"{origin[0]:.6f},{origin[1]:.6f}",
            "destination": f"{destination[0]:.6f},{destination[1]:.6f}",
            "city": city,
            "nightflag": "0",
            "date": date,
            "time": time_str,
            "strategy": "0",
        }
        if cityd and cityd != city:
            params["cityd"] = cityd
        return self._get("/v3/direction/transit/integrated", params)

    def probe_key(self) -> None:
        """Validate that AMAP_API_KEY is active and configured for Web服务 platform."""
        self.place_text("李记清真馆", city="南京", offset=1)
