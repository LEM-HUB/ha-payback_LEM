"""Pure Python client for PAYBACK Deutschland using curl_cffi with anti-ban mechanisms."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal

from curl_cffi import requests
from pydantic import BaseModel, ConfigDict, Field

_LOGGER = logging.getLogger(__name__)

# Base API URLs
PAYBACK_API_BASE = "https://www.payback.de/pb/v1/"
PAYBACK_WEB_BASE = "https://www.payback.de"
PAYBACK_COUPON_ACTIVATION_API = "/couponing/api/coupon-activation"
USER_AGENT = "PAYBACK/8.5.0 (Android 14; Mobile; de_DE)"
WEB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class PaybackError(RuntimeError):
    """Base error for PAYBACK integration."""


class PaybackCookieError(PaybackError):
    """Raised when the provided browser session cookie is missing or malformed."""


class PaybackWAFError(PaybackError):
    """Raised when Imperva/Incapsula WAF blocks the request."""


class PaybackAuthError(PaybackError):
    """Raised when authentication fails or the web session cookie is expired."""


def normalize_cookie_header(raw: str | None) -> dict[str, str]:
    """Parse a copied Cookie header string into a clean name->value mapping."""
    if not raw:
        return {}
    cleaned = raw.strip().strip('"').strip("'")
    cleaned = re.sub(r"^cookie\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ")

    cookies: dict[str, str] = {}
    for item in cleaned.split(";"):
        part = item.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        name = k.strip()
        val = v.strip()
        if name:
            cookies[name] = val
    return cookies


def extract_bbst_token(cookies: dict[str, str]) -> str | None:
    """Extract Payback web session token (bbst/bbpt) if present."""
    for key in ("bbst", "bbpt"):
        if cookies.get(key):
            return cookies[key]
    return None


def _is_waf_challenge(status_code: int, body: str) -> bool:
    """Return True if the response is an Imperva/Incapsula block, not a page."""
    if status_code == 429:
        return True
    lowered = body.lower()
    blocked_page = (
        "request unsuccessful" in lowered
        or "incapsula incident id" in lowered
        or "_incapsula_resource" in lowered
    )
    if status_code in (401, 403):
        return blocked_page
    # Regular pages embed the Incapsula bootstrap script, so only short
    # documents can be the interstitial challenge itself.
    return blocked_page and len(body) < 2000


def _is_login_page(url: str, body: str) -> bool:
    """Return True if Payback redirected to login or served an unauthenticated page."""
    lower_url = url.lower()
    if "/login" in lower_url or "sso/login" in lower_url:
        return True
    lowered = body.lower()
    return (
        'name="password"' in lowered
        and "punktekonto" not in lowered
        and "points" not in lowered
    )


_NEXT_FLIGHT_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_JSON_SCRIPT_RE = re.compile(
    r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


def _page_payload(html: str) -> str:
    """Return the server-rendered data of a payback.de page as one string."""
    parts: list[str] = []
    for match in _NEXT_FLIGHT_RE.finditer(html):
        try:
            parts.append(json.loads(match.group(1)))
        except json.JSONDecodeError:
            continue
    parts.extend(match.group(1) for match in _JSON_SCRIPT_RE.finditer(html))
    return "".join(parts)


def _payload_int(payload: str, *keys: str) -> int | None:
    """Return the first integer value found for one of the JSON keys."""
    for key in keys:
        match = re.search(rf'"{key}"\s*:\s*(\d+)', payload)
        if match:
            return int(match.group(1))
    return None


def parse_points_html(html: str, default_card: str) -> tuple[str, str, PaybackPoints]:
    """Parse points balance and customer metadata from the /punktekonto page."""
    payload = _page_payload(html)
    total = _payload_int(payload, "totalPoints")
    available = _payload_int(payload, "availablePoints")
    if total is None and available is None:
        raise PaybackAuthError(
            "Could not parse PAYBACK points from /punktekonto response"
        )

    card_match = re.search(r'"cardNumber"\s*:\s*"([^"]+)"', payload)
    name_match = re.search(r'"customerName"\s*:\s*"([^"]+)"', payload)
    card = card_match.group(1) if card_match else default_card
    return (
        card,
        name_match.group(1) if name_match else f"Payback Customer ({card})",
        PaybackPoints(
            totalPoints=total if total is not None else available or 0,
            availablePoints=available if available is not None else total or 0,
            pendingPoints=_payload_int(payload, "blockedPoints", "pendingPoints") or 0,
        ),
    )


def parse_coupons_page(html: str) -> list[PaybackCoupon]:
    """Parse the server-rendered coupon list of the /coupons page."""
    payload = _page_payload(html)
    decoder = json.JSONDecoder()
    coupons: list[PaybackCoupon] = []
    seen: set[str] = set()
    position = 0
    while (start := payload.find('{"id":"', position)) != -1:
        try:
            item, position = decoder.raw_decode(payload, start)
        except json.JSONDecodeError:
            position = start + 1
            continue
        if (
            not isinstance(item, dict)
            or "couponType" not in item
            or "status" not in item
        ):
            continue
        coupon_id = str(item.get("id") or "")
        if not coupon_id or coupon_id in seen:
            continue
        seen.add(coupon_id)
        coupons.append(
            PaybackCoupon(
                couponId=coupon_id,
                title=str(item.get("label") or ""),
                description=str(item.get("description") or ""),
                partnerName=str(
                    item.get("partnerName") or item.get("partnerShortName") or ""
                ),
                validUntil=str(item.get("validity") or ""),
                activated=item.get("status") == "activated",
            )
        )
    return coupons


def parse_coupon_api_headers(html: str) -> dict[str, str]:
    """Extract the XSRF token and page-load rcid required by the couponing API."""
    headers: dict[str, str] = {}
    for meta_name, header_name in (
        ("csrf_token", "X-Xsrf-Token"),
        ("rcid", "X-Page-Load-Rcid"),
    ):
        match = re.search(
            rf'<meta name="{meta_name}" content="([^"]+)"', html, re.IGNORECASE
        )
        if match:
            headers[header_name] = match.group(1)
    return headers


class PaybackPoints(BaseModel):
    """Payback points breakdown."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)
    total_points: int = Field(default=0, alias="totalPoints")
    available_points: int = Field(default=0, alias="availablePoints")
    pending_points: int = Field(default=0, alias="pendingPoints")


class PaybackCoupon(BaseModel):
    """Payback coupon details."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)
    coupon_id: str = Field(default="", alias="couponId")
    title: str = Field(default="")
    description: str = Field(default="")
    partner_name: str = Field(default="", alias="partnerName")
    multiplier: str = Field(default="")
    valid_until: str = Field(default="", alias="validUntil")
    activated: bool = Field(default=False)


class PaybackAccount(BaseModel):
    """Payback account summary."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)
    card_number: str = Field(default="", alias="cardNumber")
    customer_name: str = Field(default="", alias="customerName")
    points: PaybackPoints = Field(default_factory=PaybackPoints)
    coupons: list[PaybackCoupon] = Field(default_factory=list)


class PaybackAPIClient:
    """API client interacting with Payback mobile or cookie-backed web endpoints."""

    def __init__(
        self, username: str, password: str, session_cookie: str | None = None
    ) -> None:
        self.username = username
        self.password = password
        self.session_cookie = session_cookie
        self.session = requests.Session()
        self._auth_token: str | None = None
        self._web_authenticated = False
        self._coupon_headers: dict[str, str] | None = None
        self._cookies: dict[str, str] = normalize_cookie_header(session_cookie)

        for k, v in self._cookies.items():
            self.session.cookies.set(k, v, domain=".payback.de")

    def _request(
        self,
        method: Literal["GET", "POST", "PUT", "DELETE"],
        url: str,
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        req_headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Accept-Language": "de-DE,de;q=0.9",
            "X-PAYBACK-CLIENT-ID": "androidapp_de",
        }
        if self._auth_token:
            req_headers["Authorization"] = f"Bearer {self._auth_token}"
        if headers:
            req_headers.update(headers)

        try:
            response = self.session.request(
                method,
                url,
                json=json_data,
                headers=req_headers,
                impersonate="chrome",
                timeout=15.0,
            )
            response.raise_for_status()
            return response.json() if response.content else {}
        except Exception as exc:
            _LOGGER.debug("Payback API request for %s returned: %s", url, exc)
            raise RuntimeError(f"Payback API request failed: {exc}") from exc

    def _web_get(self, path: str) -> str:
        """Perform a browser-like GET request against www.payback.de."""
        return self._web_request("GET", path)

    def _web_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        """Perform a request against www.payback.de with the browser web session."""
        url = f"{PAYBACK_WEB_BASE}{path}"
        req_headers = {
            "User-Agent": WEB_USER_AGENT,
            "Accept-Language": "de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept": (
                "application/json, text/plain, */*"
                if payload is not None
                else "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            ),
        }
        if payload is not None:
            req_headers["Content-Type"] = "application/json"
            req_headers["Origin"] = PAYBACK_WEB_BASE
            req_headers["Referer"] = f"{PAYBACK_WEB_BASE}/coupons"
        if headers:
            req_headers.update(headers)

        response = self.session.request(
            method,
            url,
            data=json.dumps(payload) if payload is not None else None,
            headers=req_headers,
            impersonate="chrome",
            timeout=15.0,
        )
        body = getattr(response, "text", "") or ""
        if _is_waf_challenge(response.status_code, body):
            raise PaybackWAFError(
                f"PAYBACK request to {path} blocked by Imperva/Incapsula WAF challenge"
            )
        if response.status_code in (401, 403, 404):
            raise PaybackAuthError(
                f"PAYBACK web endpoint {path} returned HTTP {response.status_code}"
            )
        response.raise_for_status()
        if payload is None and _is_login_page(str(getattr(response, "url", url)), body):
            raise PaybackAuthError("PAYBACK session cookie expired or not logged in")
        return body

    def _load_coupon_headers(self) -> dict[str, str]:
        """Read the XSRF token and page-load rcid the activation endpoint needs."""
        headers = parse_coupon_api_headers(self._web_get("/coupons"))
        if "X-Xsrf-Token" not in headers:
            raise PaybackError("PAYBACK /coupons page did not expose a csrf_token")
        return headers

    def _coupon_api_post(self, path: str, payload: dict[str, Any]) -> Any:
        """POST to a couponing endpoint, bootstrapping the XSRF token from /coupons."""
        if self._coupon_headers is None:
            self._coupon_headers = self._load_coupon_headers()
        try:
            body = self._web_request(
                "POST", path, payload=payload, headers=self._coupon_headers
            )
        except PaybackAuthError:
            # XSRF tokens are bound to a page load, so fetch a fresh one once.
            _LOGGER.debug("PAYBACK XSRF token rejected, refreshing it")
            self._coupon_headers = self._load_coupon_headers()
            body = self._web_request(
                "POST", path, payload=payload, headers=self._coupon_headers
            )
        if not body.strip():
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise PaybackError(
                f"PAYBACK web API {path} returned non-JSON response"
            ) from exc

    def _fetch_web_coupons(self) -> list[PaybackCoupon]:
        """Return the coupons the /coupons page renders, never failing points."""
        try:
            coupons = parse_coupons_page(self._web_get("/coupons"))
        except Exception as exc:  # noqa: BLE001 - coupons must not block points
            _LOGGER.warning("Could not fetch PAYBACK coupons: %s", exc)
            return []
        _LOGGER.debug("PAYBACK coupons loaded: %d", len(coupons))
        return coupons

    def login(self) -> bool:
        """Authenticate via browser session cookie or mobile session API."""
        self._web_authenticated = False
        if self.session_cookie and self.session_cookie.strip():
            if not self._cookies:
                raise PaybackCookieError(
                    "Provided session cookie string could not be parsed"
                )
            has_incap = any(
                k.startswith(("visid_incap_", "incap_ses_")) for k in self._cookies
            )
            if not extract_bbst_token(self._cookies) and not has_incap:
                raise PaybackCookieError(
                    "Session cookie is missing required Payback/Imperva keys (bbst or visid_incap_/incap_ses_)"
                )
            self._web_get("/punktekonto")
            self._web_authenticated = True
            return True

        login_url = f"{PAYBACK_API_BASE}sessions"
        try:
            res = self._request(
                "POST",
                login_url,
                json_data={
                    "principal": self.username,
                    "password": self.password,
                },
            )
        except Exception as exc:
            raise PaybackAuthError(f"Payback login failed: {exc}") from exc

        if isinstance(res, dict) and res.get("token"):
            self._auth_token = str(res["token"])
            return True

        raise PaybackAuthError(
            "Payback login did not return a session token; please provide a browser session cookie"
        )

    def get_account(self) -> PaybackAccount:
        """Fetch account points and coupons from mobile API or authenticated web pages."""
        if self._auth_token:
            data = self._request("GET", f"{PAYBACK_API_BASE}account")
            return PaybackAccount.model_validate(data)

        if self._cookies or self._web_authenticated:
            points_html = self._web_get("/punktekonto")
            card_no, customer_name, points = parse_points_html(
                points_html, self.username
            )
            coupons = self._fetch_web_coupons()
            return PaybackAccount(
                cardNumber=card_no,
                customerName=customer_name,
                points=points,
                coupons=coupons,
            )

        raise PaybackAuthError("Not authenticated with PAYBACK")

    def activate_coupon(self, coupon_id: str) -> bool:
        """Activate a specific coupon via the couponing API or Payback mobile API."""
        if self._cookies and not self._auth_token:
            self._coupon_api_post(
                PAYBACK_COUPON_ACTIVATION_API, {"couponId": coupon_id}
            )
            return True

        activate_url = f"{PAYBACK_API_BASE}coupons/{coupon_id}/activate"
        self._request("POST", activate_url)
        return True
