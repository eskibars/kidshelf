"""The BorrowBox HTTP client against a mock transport: request shapes the web app uses."""

import json

import httpx
import pytest

from kidshelf.bbprovider import classify
from kidshelf.borrowbox import BorrowBox, BorrowBoxError, days_until, iso_date, product_to_title

HOME = '<html><head><title data-next-head="">Westside City Library - ST - BorrowBox</title></head>' \
       '<script>{"siteId":"4242"}</script></html>'


BUCKETS = {"slots": [
    {"key": "eBooks", "items": [
        {"product": {"productId": "P1"}, "loan": {"loanId": 7, "loanType": "active", "endDate": 1798000000}},
        {"product": {"productId": "P2"}, "loan": {"loanId": 9, "loanType": "reserve"}},
        {"product": {"productId": "P3"}, "loan": {"loanType": "none"}}]},
    {"key": "eMagazines", "items": [
        {"product": {"productId": "MAG"}, "issues": [
            {"product": {"productId": "M1"}, "loan": {"loanId": 11, "loanType": "active"}}]}]},
    {"key": "eAudiobooks", "items": []},
]}


class Site:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.buckets: dict = BUCKETS
        self.session_valid = True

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
        if path == "/api/v3/loans/buckets":
            return httpx.Response(200, json=self.buckets)
        if path == "/api/v3/loans" and req.method == "POST":
            if req.url.params["productId"] == "GONE":
                return httpx.Response(400, json={"errorKeys": ["err.loan.request.invalid.availableOnlyForReserve"],
                                                 "localizedMessages": ["Only for reserve"]})
            return httpx.Response(200, json={"loanId": "8"})
        if path == "/home/my-loans/access/7":
            data = {"props": {"pageProps": {"accessInfo": {"product": {}, "downloadInfo": {"acsUrl": "/acs/7.acsm"}}}}}
            return httpx.Response(200, text=f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>')
        if path == "/acs/7.acsm":
            return httpx.Response(200, content=b'<fulfillmentToken xmlns="http://ns.adobe.com/adept"/>')
        if path == "/api/v3/loans/7" and req.method == "DELETE":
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
    assert [ln["id"] for ln in bb.loans()] == ["7", "9", "11"]
    paths = [r.url.path for r in site.requests]
    assert paths[-3:] == ["/api/v3/loans/buckets", "/api/v1/auth/login", "/api/v3/loans/buckets"]


def test_loans_flattens_buckets(bb):
    bb.login("CARD", "PIN")
    loans = bb.loans()
    assert [(ln["product"]["productId"], classify(ln, None)) for ln in loans] == [
        ("P1", "loan"), ("P2", "reserve"), ("M1", "loan")]
    assert iso_date(loans[0]["endDate"]).startswith("2026-12-")


def test_unrecognised_loans_answer_is_an_error_not_no_loans(bb, site):
    site.buckets = {"somethingElse": []}
    bb.login("CARD", "PIN")
    with pytest.raises(BorrowBoxError, match="slots"):
        bb.loans()


def test_checkout_and_return_requests(bb, site):
    bb.login("CARD", "PIN")
    bb.checkout("P1", "reserve")
    req = site.requests[-1]
    assert (req.method, req.url.path, dict(req.url.params)) == (
        "POST", "/api/v3/loans", {"productId": "P1", "loanType": "reserve"})
    bb.return_loan("7")
    assert (site.requests[-1].method, site.requests[-1].url.path) == ("DELETE", "/api/v3/loans/7")


def test_checkout_error_keys(bb):
    bb.login("CARD", "PIN")
    with pytest.raises(BorrowBoxError) as e:
        bb.checkout("GONE")
    assert e.value.keys == ["err.loan.request.invalid.availableOnlyForReserve"]
    assert "Only for reserve" in str(e.value)


def test_download_acsm_from_access_page(bb, site):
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
    assert days_until(1_000_000_000 + 86400 * 2.5, now=1_000_000_000) == 3  # seconds work too
    assert days_until(None) is None
    assert iso_date("2026-12-20T00:00:00Z") == "2026-12-20"
    assert len(iso_date(1798000000000)) == 10
