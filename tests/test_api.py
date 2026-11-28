"""Test API client for PAYBACK Deutschland."""

import json
from unittest.mock import MagicMock, patch

import pytest

from custom_components.payback.api import (
    PaybackAPIClient,
    PaybackAuthError,
    PaybackCookieError,
    PaybackCoupon,
    PaybackPoints,
    PaybackWAFError,
    extract_bbst_token,
    normalize_cookie_header,
    parse_coupon_api_headers,
    parse_coupons_page,
    parse_points_html,
)

COUPONS_PAGE = (
    '<meta name="csrf_token" content="tok123"><meta name="rcid" content="rcid-1">'
)


def _rsc_page(*objects: dict) -> str:
    """Build a page with a Next.js flight payload like payback.de serves."""
    flight = "49:" + json.dumps(list(objects), separators=(",", ":"))
    literal = json.dumps(flight)
    return f"<html><script>self.__next_f.push([1,{literal}])</script></html>"


def test_payback_models():
    """Test data model instantiation and field aliases."""
    pts = PaybackPoints(totalPoints=100, availablePoints=80, pendingPoints=20)
    assert pts.total_points == 100
    assert pts.available_points == 80
    assert pts.pending_points == 20

    c = PaybackCoupon(couponId="123", title="Test", partnerName="DM", activated=True)
    assert c.coupon_id == "123"
    assert c.partner_name == "DM"
    assert c.activated is True


def test_api_client_login():
    """Test API client login method."""
    client = PaybackAPIClient("user@test.com", "pass")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b'{"token": "xyz123"}'
    mock_resp.json.return_value = {"token": "xyz123"}

    with patch.object(client.session, "request", return_value=mock_resp):
        assert client.login() is True
        assert client._auth_token == "xyz123"


def test_api_activate_coupon_failure():
    """Test coupon activation error handling."""
    client = PaybackAPIClient("user@test.com", "pass")
    with patch.object(client.session, "request", side_effect=RuntimeError("API Error")):
        with pytest.raises(RuntimeError):
            client.activate_coupon("invalid_id")


def test_normalize_cookie_header_and_bbst_token():
    """Cookie normalization strips Cookie: prefix and extracts bbst token."""
    raw = (
        "Cookie: BIGipServerpool_pde_e3_lmsweb_httpd_a=123; "
        "visid_incap_123=abc; nlbi_123=def; incap_ses_99=ghi; "
        "bbpt=pt123; bbst=st456\n"
    )
    parsed = normalize_cookie_header(raw)
    assert parsed["BIGipServerpool_pde_e3_lmsweb_httpd_a"] == "123"
    assert parsed["visid_incap_123"] == "abc"
    assert parsed["incap_ses_99"] == "ghi"
    assert extract_bbst_token(parsed) == "st456"


def test_parse_points_from_page_payload():
    """Points come from the server-rendered page payload."""
    page = _rsc_page(
        {
            "totalPoints": 8096,
            "availablePoints": 7640,
            "blockedPoints": 456,
            "restrictedPoints": 0,
            "cardNumber": "1234567890",
        }
    )
    card, name, points = parse_points_html(page, "fallback")
    assert card == "1234567890"
    assert name == "Payback Customer (1234567890)"
    assert points.total_points == 8096
    assert points.available_points == 7640
    assert points.pending_points == 456


def test_parse_points_without_payload_raises():
    """A page without points data is reported as an auth problem."""
    with pytest.raises(PaybackAuthError):
        parse_points_html("<html>login</html>", "fallback")


def test_parse_coupons_from_page_payload():
    """Coupons are read from the rendered coupon objects, without duplicates."""
    page = _rsc_page(
        {"coupons": []},
        {
            "id": "2496736",
            "label": "40FACH °P",
            "description": "auf den Einkauf",
            "partnerName": "dm",
            "partnerShortName": "lp54",
            "validity": "Gültig bis 29.11.2026",
            "couponType": "pb",
            "status": "activated",
        },
        {
            "id": "2486060",
            "label": "22FACH °P",
            "partnerName": "REWE",
            "couponType": "pb",
            "status": "not_activated",
        },
        {"id": "2486060", "label": "dup", "couponType": "pb", "status": "activated"},
        {"id": "999", "status": "activated"},
    )
    coupons = parse_coupons_page(page)
    assert [c.coupon_id for c in coupons] == ["2496736", "2486060"]
    assert coupons[0].title == "40FACH °P"
    assert coupons[0].partner_name == "dm"
    assert coupons[0].valid_until == "Gültig bis 29.11.2026"
    assert coupons[0].activated is True
    assert coupons[1].activated is False


def test_parse_coupon_api_headers():
    """XSRF token and rcid are read from the /coupons meta tags."""
    assert parse_coupon_api_headers(COUPONS_PAGE) == {
        "X-Xsrf-Token": "tok123",
        "X-Page-Load-Rcid": "rcid-1",
    }
    assert parse_coupon_api_headers("<html></html>") == {}


def test_cookie_account_reads_points_and_coupons_from_pages():
    """Cookie login parses points and coupons from the rendered pages."""
    client = PaybackAPIClient(
        "1234567890",
        "pass",
        session_cookie="visid_incap_1=a; incap_ses_1=b; bbst=tok1",
    )
    points_page = _rsc_page(
        {"totalPoints": 10, "availablePoints": 7, "blockedPoints": 3}
    )
    coupons_page = _rsc_page(
        {
            "id": "cp9",
            "label": "8x Punkte",
            "partnerName": "EDEKA",
            "couponType": "flex",
            "status": "activated",
        }
    )
    calls = []

    def mock_req(method, url, **kwargs):
        calls.append((method, url))
        r = MagicMock()
        r.status_code = 200
        r.url = url
        r.text = points_page if "/punktekonto" in url else coupons_page
        return r

    with patch.object(client.session, "request", side_effect=mock_req):
        assert client.login() is True
        acc = client.get_account()

    assert acc.points.total_points == 10
    assert acc.points.available_points == 7
    assert acc.points.pending_points == 3
    assert [c.coupon_id for c in acc.coupons] == ["cp9"]
    assert acc.coupons[0].partner_name == "EDEKA"
    assert acc.coupons[0].activated is True
    assert all(method == "GET" for method, _ in calls), calls


def test_cookie_account_keeps_points_when_coupons_fail():
    """A failing coupon page yields no coupons but keeps the points."""
    client = PaybackAPIClient(
        "1234567890", "pass", session_cookie="incap_ses_1=b; bbst=tok1"
    )
    points_page = _rsc_page({"totalPoints": 5, "availablePoints": 5})

    def mock_req(method, url, **kwargs):
        r = MagicMock()
        r.url = url
        if "/punktekonto" in url:
            r.status_code = 200
            r.text = points_page
        else:
            r.status_code = 403
            r.text = ""
        return r

    with patch.object(client.session, "request", side_effect=mock_req):
        assert client.login() is True
        acc = client.get_account()

    assert acc.points.total_points == 5
    assert acc.coupons == []


def test_coupon_activation_retries_once_with_fresh_token():
    """A rejected XSRF token is refreshed once before activation is retried."""
    client = PaybackAPIClient(
        "1234567890", "pass", session_cookie="incap_ses_1=b; bbst=tok1"
    )
    attempts = []

    def mock_req(method, url, **kwargs):
        r = MagicMock()
        r.url = url
        r.status_code = 200
        r.text = COUPONS_PAGE
        if "coupon-activation" in url:
            body = json.loads(kwargs["data"])
            attempts.append((kwargs["headers"]["X-Xsrf-Token"], body))
            r.status_code = 403 if len(attempts) == 1 else 200
            r.text = "{}"
        return r

    with patch.object(client.session, "request", side_effect=mock_req):
        assert client.login() is True
        assert client.activate_coupon("cp42") is True

    assert attempts == [
        ("tok123", {"couponId": "cp42"}),
        ("tok123", {"couponId": "cp42"}),
    ]


def test_cookie_login_waf_and_missing_keys_raise():
    """Malformed cookie raises PaybackCookieError and WAF block raises PaybackWAFError."""
    bad_client = PaybackAPIClient("u", "p", session_cookie="foo=bar")
    with pytest.raises(PaybackCookieError):
        bad_client.login()

    waf_client = PaybackAPIClient("u", "p", session_cookie="incap_ses_1=b; bbst=x")
    waf_resp = MagicMock(status_code=403, url="https://www.payback.de/punktekonto")
    waf_resp.text = "<html>_Incapsula_Resource Request unsuccessful</html>"
    with patch.object(waf_client.session, "request", return_value=waf_resp):
        with pytest.raises(PaybackWAFError):
            waf_client.login()

    no_token_client = PaybackAPIClient("u", "p")
    r_404 = MagicMock(status_code=404, content=b"")
    r_404.raise_for_status.side_effect = RuntimeError("404")
    with patch.object(no_token_client.session, "request", return_value=r_404):
        with pytest.raises(PaybackAuthError):
            no_token_client.login()


def test_regular_page_with_incapsula_script_is_not_a_waf_block():
    """A normal page embeds the Incapsula bootstrap and must not be rejected."""
    client = PaybackAPIClient("u", "p", session_cookie="incap_ses_1=b; bbst=x")
    body = '<html><script src="/_Incapsula_Resource?SWJIYLWA=1"></script>' + (
        "x" * 3000
    )
    resp = MagicMock(status_code=200, url="https://www.payback.de/punktekonto")
    resp.text = body
    with patch.object(client.session, "request", return_value=resp):
        assert client._web_get("/punktekonto") == body

    blocked = MagicMock(status_code=403, url="https://www.payback.de/punktekonto")
    blocked.text = "<html>Request unsuccessful. Incapsula incident ID</html>"
    with patch.object(client.session, "request", return_value=blocked):
        with pytest.raises(PaybackWAFError):
            client._web_get("/punktekonto")
