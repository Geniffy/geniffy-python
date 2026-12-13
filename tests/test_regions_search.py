"""0.5.0: the EU region by name, search_full with the lessons, stories and promises beside the memories, and idle
connections kept for a minute."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from geniffy import AsyncGeniffy, Geniffy, Memory
from geniffy._client import REGIONS

KEY = "gnf_live_" + "k" * 43
FOUND = {"memories": [{"id": 1, "text": "Asha pays on Monday.", "kind": "plan", "status": "current"}],
         "counts": {"plan": 1}, "total": 1, "next": None,
         "lessons": [{"id": 3, "statement": "Use port 6543 through the pooler"}],
         "episodes": [{"id": 5, "title": "Payment moved"}],
         "intentions": [{"id": 7, "what": "Call Asha on Monday", "status": "open"}]}


def handler(seen):
    def h(r: httpx.Request) -> httpx.Response:
        seen.append((str(r.url), json.loads(r.content or b"{}"), r.headers.get("x-geniffy-space")))
        return httpx.Response(200, json=FOUND)
    return h


def test_the_eu_region_by_name_and_a_bound_space_keeps_it(monkeypatch):
    monkeypatch.delenv("GENIFFY_BASE_URL", raising=False)
    monkeypatch.delenv("GENIFFY_REGION", raising=False)
    seen = []
    g = Geniffy(api_key=KEY, region="eu", http_client=httpx.Client(transport=httpx.MockTransport(handler(seen))))
    g.space("caller_1").search("payment")
    assert seen[-1][0].startswith("https://eu.api.geniffy.com/v1/search") and seen[-1][2] == "caller_1"
    assert REGIONS["in"] == "https://api.geniffy.com"


def test_the_region_from_the_environment_and_base_url_wins(monkeypatch):
    monkeypatch.delenv("GENIFFY_BASE_URL", raising=False)
    monkeypatch.setenv("GENIFFY_REGION", "EU")
    seen = []
    Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(handler(seen)))).search("x")
    assert seen[-1][0].startswith("https://eu.api.geniffy.com/")
    Geniffy(api_key=KEY, base_url="http://localhost:8000",
            http_client=httpx.Client(transport=httpx.MockTransport(handler(seen)))).search("x")
    assert seen[-1][0].startswith("http://localhost:8000/")


def test_an_unknown_region_is_refused(monkeypatch):
    """The error names the setting the region came from, so one set in the environment is not looked for in code."""
    monkeypatch.delenv("GENIFFY_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="^region is one of"):
        Geniffy(api_key=KEY, region="us")
    monkeypatch.setenv("GENIFFY_REGION", "us")
    with pytest.raises(ValueError, match="^GENIFFY_REGION is one of"):
        Geniffy(api_key=KEY)


def test_a_blank_region_or_base_url_counts_as_not_set(monkeypatch):
    """docker compose passes a variable the host never set as "", and a template may leave only spaces: either means
    the default, not a region or an address named that. A base URL with spaces around it is trimmed."""
    seen = []

    def origin(**kw):
        Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(handler(seen))), **kw).search("x")
        return seen[-1][0].split("/v1/")[0]
    monkeypatch.delenv("GENIFFY_BASE_URL", raising=False)
    monkeypatch.setenv("GENIFFY_REGION", "")
    assert origin() == origin(region="") == "https://api.geniffy.com"
    monkeypatch.setenv("GENIFFY_REGION", "  ")
    assert origin() == origin(region=" ") == "https://api.geniffy.com"
    monkeypatch.setenv("GENIFFY_REGION", "eu")
    assert origin(region=" ") == "https://eu.api.geniffy.com", "a blank argument falls to the variable"
    assert origin(region="in") == "https://api.geniffy.com", "a region named wins over the variable"
    monkeypatch.setenv("GENIFFY_BASE_URL", " ")
    assert origin() == origin(base_url=" ") == "https://eu.api.geniffy.com", "a blank base URL falls to the region"
    monkeypatch.setenv("GENIFFY_BASE_URL", " http://localhost:8000/ ")
    assert origin() == "http://localhost:8000"


def test_a_region_is_checked_beside_a_base_url_and_another_regions_address_is_refused(monkeypatch):
    """A GENIFFY_BASE_URL left over in an environment must not carry one region's data to the other, under a key
    that works only in its own: with a region named, another region's address is refused, naming both settings. A
    local or test address still wins, and a named region is checked even then."""
    monkeypatch.delenv("GENIFFY_REGION", raising=False)
    monkeypatch.setenv("GENIFFY_BASE_URL", "https://api.geniffy.com")
    with pytest.raises(ValueError, match="region is 'eu', but GENIFFY_BASE_URL is the address of region 'in'"):
        Geniffy(api_key=KEY, region="eu")
    with pytest.raises(ValueError, match="region is one of"):
        Geniffy(api_key=KEY, region="zz")
    monkeypatch.setenv("GENIFFY_REGION", "eu")
    with pytest.raises(ValueError, match="GENIFFY_REGION is 'eu', but base_url is the address of region 'in'"):
        AsyncGeniffy(api_key=KEY, base_url="https://API.geniffy.com/")
    seen = []
    Geniffy(api_key=KEY, region="in", base_url="https://api.geniffy.com",
            http_client=httpx.Client(transport=httpx.MockTransport(handler(seen)))).search("x")
    monkeypatch.setenv("GENIFFY_BASE_URL", "http://127.0.0.1:8791")
    Geniffy(api_key=KEY, region="eu", http_client=httpx.Client(transport=httpx.MockTransport(handler(seen)))).search("x")
    assert [url.split("/v1/")[0] for url, _, _ in seen] == ["https://api.geniffy.com", "http://127.0.0.1:8791"]


def test_an_idle_connection_is_kept_for_a_minute(monkeypatch):
    """httpx drops an idle connection after 5 seconds, so an app that calls on every turn of a chat or a voice call
    paid for DNS, TCP and TLS again each turn. The clients the SDK makes keep one for a minute."""
    monkeypatch.delenv("GENIFFY_BASE_URL", raising=False)
    monkeypatch.delenv("GENIFFY_REGION", raising=False)
    made = []
    for name in ("Client", "AsyncClient"):
        monkeypatch.setattr(httpx, name, lambda real=getattr(httpx, name), **kw: made.append(kw) or real(**kw))
    Geniffy(api_key=KEY).close()
    asyncio.run(AsyncGeniffy(api_key=KEY).close())
    assert [kw["limits"].keepalive_expiry for kw in made] == [60.0, 60.0]


def test_search_full_brings_lessons_stories_and_promises():
    seen = []
    g = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(handler(seen))))
    out = g.search_full("payment", limit=5)
    assert isinstance(out["memories"][0], Memory) and out["memories"][0].text == "Asha pays on Monday."
    assert out["lessons"][0]["statement"].endswith("pooler") and out["intentions"][0]["what"] == "Call Asha on Monday"
    assert seen[-1][1] == {"q": "payment", "limit": 5}
    assert [m.text for m in g.search("payment")] == ["Asha pays on Monday."], "search() is unchanged"
    assert out["saved"] == [], "an API from before 0.8.0 sends no saved text"


def test_search_full_brings_saved_text_found_by_its_own_words():
    """0.8.0: a save is found from the moment it returns, before its memories are learned: the API's search brings
    the saved words that match (outsider test, 12 Dec 2026)."""
    said = {"text": "Rahim owes 450 taka, to pay next Monday.", "status": "saved",
            "source": {"id": "src_1", "kind": "note", "title": "Rahim owes 450 taka, to pay next Monday."}}

    def h(r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=dict(FOUND, memories=[], counts={}, total=0, saved=[said]))
    g = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(h)))
    out = g.search_full("What does Rahim owe?")
    assert out["memories"] == [] and out["saved"] == [said]


def test_search_full_async():
    seen = []

    async def h(r: httpx.Request) -> httpx.Response:
        return handler(seen)(r)
    g = AsyncGeniffy(api_key=KEY, http_client=httpx.AsyncClient(transport=httpx.MockTransport(h)))
    out = asyncio.run(g.space("caller_2").search_full("payment"))
    assert out["episodes"] == [{"id": 5, "title": "Payment moved"}] and seen[-1][2] == "caller_2"
