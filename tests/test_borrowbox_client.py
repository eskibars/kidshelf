"""The BorrowBox HTTP client against a mock transport: request shapes the web app uses."""

import json

import httpx
import pytest

from kidshelf.borrowbox import BorrowBox, BorrowBoxError, days_until, iso_date, product_to_title

HOME = '<html><head><title data-next-head="">Westside City Library - ST - BorrowBox</title></head>' \
       '<script>{"siteId":"4242"}</script></html>'


class Site:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.session_valid = True
        self.loan_api = True  # GET /api/v1/loans/{id} has downloadInfo

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path = req.url.path
        if path == "/":
            return httpx.Response(200, text=HOME, headers={"set-cookie": "XSRF-TOKEN=tok123; Path=/"})
        if path == "/api/v1/auth/login":
            self.session_valid = True
            return httpx.Response(200, json={"userId": "u"}, headers={"set-cookie": "session=s1; Path=/"})
        if path == "/api/v1/search/products":
            return httpx.Response(200, json={"products": [{"productId": "P1", "title": "T"}],
                                             "totalCount": {"eBooks": 1}})
        if not self.session_valid:
            return httpx.Response(401, json={"errorKeys": ["err.auth.required"]})
        if path == "/api/v1/loans":
            return httpx.Response(200, json={"loans": [{"id": "7"}]})
        if path == "/api/v1/loans/checkout":
            if req.url.params["productId"] == "GONE":
                return httpx.Response(400, json={"errorKeys": ["err.loan.request.invalid.availableOnlyForReserve"],
                                                 "localizedMessages": ["Only for reserve"]})
            return httpx.Response(200, json={"id": "8"})
        if path == "/api/v1/loans/7" and req.method == "GET":
            if self.loan_api:
                return httpx.Response(200, json={"product": {}, "downloadInfo": {"acsUrl": "https://acs.example/x.acsm"}})
            return httpx.Response(404)
        if path == "/home/my-loans/access/7":
            data = {"props": {"pageProps": {"accessInfo": {"product": {}, "downloadInfo": {"acsUrl": "/acs/7.acsm"}}}}}
            return httpx.Response(200, text=f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>')
        if path in ("/x.acsm", "/acs/7.acsm"):
            return httpx.Response(200, content=b'<fulfillmentToken xmlns="http://ns.adobe.com/adept"/>')
        if path == "/api/v1/loans/7" and req.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
def site():
    return Site()


@pytest.fixture
def bb(site):
    return BorrowBox("westside", transport=httpx.MockTransport(site))


def test_bootstrap_reads_site_id_and_name(bb):
    bb.bootstrap()
    assert (bb.site_id, bb.name, bb.host) == ("4242", "Westside City Library", "westside.borrowbox.com")


def test_browse_sends_empty_search_term_and_filters(bb, site):
    products, totals = bb.search(filters={"genre": ["1330"]}, sort="MOST_POPULAR", available_only=True)
    req = site.requests[-1]
    body = json.loads(req.content)
    assert body == {"searchOperation": "DISJUNCTION", "searchTerm": {}, "fuzzy": False,
                    "filters": {"genre": ["1330"]}}
    assert req.url.params["sortBy"] == "MOST_POPULAR" and req.url.params["availableOnly"] == "true"
    assert req.headers["app-siteId"] == "4242" and req.headers["X-XSRF-TOKEN"] == "tok123"
    assert totals == {"eBooks": 1}


def test_query_goes_to_every_field(bb, site):
    bb.search("bluey")
    term = json.loads(site.requests[-1].content)["searchTerm"]
    assert set(term) == {"TITLE", "SERIES", "AUTHOR", "NARRATOR", "GENRE", "ISBN"}
    assert set(term.values()) == {"bluey"}


def test_login_body_and_relogin_on_expired_session(bb, site):
    bb.login("CARD", "PIN")
    assert json.loads(site.requests[-1].content) == {"username": "CARD", "password": "PIN"}
    site.session_valid = False
    assert bb.loans() == [{"id": "7"}]
    paths = [r.url.path for r in site.requests]
    assert paths[-3:] == ["/api/v1/loans", "/api/v1/auth/login", "/api/v1/loans"]


def test_checkout_error_keys(bb):
    bb.login("CARD", "PIN")
    with pytest.raises(BorrowBoxError) as e:
        bb.checkout("GONE")
    assert e.value.keys == ["err.loan.request.invalid.availableOnlyForReserve"]
    assert "Only for reserve" in str(e.value)


def test_download_acsm_from_loan_api(bb):
    bb.login("CARD", "PIN")
    assert bb.download_acsm("7").startswith(b"<fulfillmentToken")


def test_download_acsm_falls_back_to_access_page(bb, site):
    site.loan_api = False
    bb.login("CARD", "PIN")
    assert bb.download_acsm("7").startswith(b"<fulfillmentToken")
    assert site.requests[-1].url.path == "/acs/7.acsm"


def test_outdated_browser_redirect_is_an_error():
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return httpx.Response(302, headers={"location": "/outdated.html"})
        return httpx.Response(200, text="<html>outdated</html>")

    with pytest.raises(BorrowBoxError, match="outdated"):
        BorrowBox("x", transport=httpx.MockTransport(handler)).bootstrap()


def test_product_to_title():
    t = product_to_title({
        "productId": "SCB_1", "title": "Captain Underpants", "authors": [{"name": "Dav Pilkey"}],
        "ageCategory": "children", "downloadProtection": "encryptedAcs", "format": "ePub",
        "formatSpecifics": {"loanFormat": "eBooks"}, "seriesName": "CU",
        "availability": {"status": "ON_LOAN", "nextAvailableDate": 4102444800000},
    })
    assert (t.id, t.author, t.series, t.maturity, t.formats) == (
        "bb-SCB_1", "Dav Pilkey", "CU", "juvenile", ["ebook-epub-adobe"])
    assert not t.available and t.wait_days and t.koreader_ok
    audiobook = product_to_title({"productId": "A", "downloadProtection": "encryptedAcs",
                                  "formatSpecifics": {"loanFormat": "eAudiobooks"}})
    assert not audiobook.koreader_ok


def test_dates():
    assert days_until(1_000_000_000_000 + 86400_000 * 2.5, now=1_000_000_000) == 3
    assert days_until(None) is None
    assert iso_date("2026-12-20T00:00:00Z") == "2026-12-20"
    assert len(iso_date(1798000000000)) == 10
