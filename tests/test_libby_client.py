"""Libby client request shapes, against a mock transport (no network)."""

import json

import httpx

from kidshelf.libby import Libby


def make(handler):
    saved = []
    lib = Libby(None, on_identity=saved.append, transport=httpx.MockTransport(handler))
    return lib, saved


def test_chip_acquired_like_web_app():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"chip": "abc-123", "identity": "tok1"})

    lib, saved = make(handler)
    lib.ensure_identity()
    assert seen[0].method == "POST" and seen[0].url.path == "/chip"
    assert seen[0].url.params["c"].startswith("d:") and seen[0].url.params["s"] == "0"
    assert saved == ["tok1"] and lib.chip == "abc-123"


def test_clone_finish_json_and_missing_chip_retry():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, req.headers.get("content-type"),
                      req.content.decode() or None, req.headers.get("authorization")))
        if req.url.path == "/chip":
            n = sum(1 for c in calls if c[1] == "/chip")
            return httpx.Response(200, json={"chip": "abc-123", "identity": f"tok{n}"})
        if req.url.path == "/chip/clone":
            if sum(1 for c in calls if c[1] == "/chip/clone") == 1:
                return httpx.Response(403, json={"result": "missing_chip"})
            return httpx.Response(200, json={"result": "cloned"})
        raise AssertionError(req.url)

    lib, _ = make(handler)
    lib.identity = "tok0"
    assert lib.clone_finish("bless-me") == {"result": "cloned"}
    clones = [c for c in calls if c[1] == "/chip/clone"]
    assert len(clones) == 2
    assert clones[0][2].startswith("application/json")
    assert json.loads(clones[0][3]) == {"blessing": "bless-me"}
    assert clones[0][4] == "Bearer tok0" and clones[1][4] == "Bearer tok1"  # re-acquired in between
    assert lib.identity == "tok2"  # refreshed after cloning


def test_other_errors_are_not_retried():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(403, json={"result": "forbidden"})

    lib, _ = make(handler)
    lib.identity = "t"
    try:
        lib.clone_finish("b")
    except Exception as e:
        assert "forbidden" in str(e)
    assert calls == ["/chip/clone"]
