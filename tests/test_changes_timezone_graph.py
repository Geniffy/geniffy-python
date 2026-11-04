"""What the API gained in November: what changed since a cursor, a user's clock, a source's own words, and the graph's
history and duplicates, sync and async, each asking for exactly what the API takes."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from geniffy import AsyncGeniffy, Geniffy, Memory, NotFoundError

KEY = "gnf_live_" + "k" * 43
CHANGE = {"id": 12, "at": "2026-11-03T10:00:00+00:00", "change": "ended", "kind": "memory", "was": "Priya has admin access"}
EDGE = {"from": "a", "to": "b", "label": "worked at", "memory_ids": [1], "current": False, "until": "2026-10-01"}
PAGES = {0: {"id": "s" * 32, "title": "Prompt", "kind": "note", "chars": 7, "offset": 0, "text": "Say ", "next": 4},
         4: {"id": "s" * 32, "title": "Prompt", "kind": "note", "chars": 7, "offset": 4, "text": "hi.", "next": None}}


def fake(seen):
    def handler(r: httpx.Request) -> httpx.Response:
        body = json.loads(r.content or b"{}")
        seen.append((r.method, r.url.path, dict(r.url.params), body, r.headers.get("x-geniffy-space")))
        if r.url.path == "/v1/changes":
            return httpx.Response(200, json={"changes": [CHANGE], "cursor": 12, "more": False})
        if r.url.path == "/v1/timezone":
            zone = body.get("timezone", "Asia/Kolkata")
            return httpx.Response(200, json={"space": None, "timezone": zone, "date_order": body.get("date_order", "DMY")})
        if r.url.path == "/v1/graph":
            return httpx.Response(200, json={"nodes": [], "edges": [EDGE], "possible_duplicates": [
                {"id": 3, "a": "1882", "b": "1883", "reason": "Same first name"}], "typing": False})
        if r.url.path == "/v1/graph/duplicates/3":
            return httpx.Response(200, json={"id": 3, "same": body["same"], "merge_id": 8 if body["same"] else None})
        if r.url.path == "/v1/graph/merges/8/undo":
            return httpx.Response(200, json={"merge_id": 8, "undone": True, "already": False})
        if r.url.path == f"/v1/sources/{'s' * 32}/learn":
            return httpx.Response(202, json={"source": {"id": "s" * 32, "kind": "note", "title": "Prompt", "status": "reading"}})
        if r.url.path == f"/v1/sources/{'s' * 32}/text":
            return httpx.Response(200, json=PAGES[int(r.url.params["offset"])])
        if r.url.path == "/v1/sources" and r.method == "GET":
            found = r.url.params["external_id"] == "doc-1"
            return httpx.Response(200, json={"sources": [{"id": "s" * 32, "kind": "note", "title": "Prompt", "status": "learned"}]
                                             if found else [], "total": 1 if found else 0})
        if r.url.path == "/v1/memories":
            return httpx.Response(201, json={"source": {"id": "s" * 32, "kind": "note", "title": "t", "status": "reading"}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "no"}})
    return handler


def blocking(seen):
    return Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(fake(seen))))


def nonblocking(seen):
    return AsyncGeniffy(api_key=KEY, http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake(seen))))


def test_changes_after_a_cursor():
    seen = []
    out = blocking(seen).changes(since=7, limit=20)
    assert out["changes"][0]["was"] == "Priya has admin access" and out["cursor"] == 12 and out["more"] is False
    assert seen[-1][:3] == ("GET", "/v1/changes", {"since": "7", "limit": "20"})


def test_a_users_clock_is_set_and_read_on_their_space():
    seen = []
    mem = blocking(seen).space("user_1")
    assert mem.set_timezone("Europe/Berlin", date_order="DMY")["timezone"] == "Europe/Berlin"
    assert seen[-1][0] == "PUT" and seen[-1][3] == {"timezone": "Europe/Berlin", "date_order": "DMY"}
    assert seen[-1][4] == "user_1"
    assert mem.timezone()["timezone"] == "Asia/Kolkata" and seen[-1][:2] == ("GET", "/v1/timezone")
    mem.set_timezone("")                                       # "" goes back to UTC, and is sent
    assert seen[-1][3] == {"timezone": ""}
    with pytest.raises(ValueError, match="timezone"):
        mem.set_timezone()


def test_a_save_says_where_it_was_said():
    seen = []
    mem = blocking(seen)
    mem.memories.add("See you tomorrow", timezone="America/Los_Angeles")
    assert seen[-1][3] == {"text": "See you tomorrow", "timezone": "America/Los_Angeles"}
    mem.memories.add("No zone")
    assert "timezone" not in seen[-1][3]
    mem.session("run-1", timezone="+05:30").save([{"role": "user", "content": "Tomorrow works"}])
    assert seen[-1][3]["timezone"] == "+05:30" and seen[-1][3]["session"] == "run-1"


def test_a_sources_own_words_come_back_whole_across_pages():
    seen = []
    mem = blocking(seen)
    assert mem.sources.text("s" * 32) == "Say hi."
    assert [q[2]["offset"] for q in seen] == ["0", "4"]
    seen.clear()
    assert mem.sources.text(external_id="doc-1") == "Say hi."
    with pytest.raises(NotFoundError):
        mem.sources.text(external_id="nothing")
    with pytest.raises(TypeError):
        mem.sources.text()


def test_a_source_is_read_again_by_its_id_or_your_own():
    seen = []
    mem = blocking(seen)
    assert mem.sources.learn_again("s" * 32).status == "reading"
    assert seen[-1][:2] == ("POST", f"/v1/sources/{'s' * 32}/learn")
    assert mem.sources.learn_again(external_id="doc-1").id == "s" * 32
    with pytest.raises(NotFoundError):
        mem.sources.learn_again(external_id="nothing")
    with pytest.raises(TypeError):
        mem.sources.learn_again()


def test_the_graphs_history_and_duplicates():
    seen = []
    mem = blocking(seen)
    assert mem.graph()["possible_duplicates"][0]["b"] == "1883" and seen[-1][2] == {}
    assert mem.graph(history=True)["edges"][0]["until"] == "2026-10-01" and seen[-1][2] == {"history": "true"}
    merged = mem.resolve_duplicate(3, same=True)
    assert merged["merge_id"] == 8 and seen[-1][3] == {"same": True}
    assert mem.resolve_duplicate(3, same=False)["merge_id"] is None and seen[-1][3] == {"same": False}
    assert mem.undo_merge(8)["undone"] is True and seen[-1][:2] == ("POST", "/v1/graph/merges/8/undo")


def test_a_memory_keeps_the_day_it_is_about_apart_from_when_it_was_said():
    m = Memory.from_json({"id": 1, "text": "Renewal moved", "said_at": "2026-11-01T09:00:00+00:00", "date": "2027-03-12"})
    assert m.said_at.startswith("2026-11-01") and m.date == "2027-03-12"


def test_every_door_on_the_async_client():
    seen = []

    async def run():
        mem = nonblocking(seen)
        await mem.set_timezone("+05:30")
        assert (await mem.timezone())["timezone"] == "Asia/Kolkata"
        assert (await mem.changes(since=3))["cursor"] == 12
        assert (await mem.graph(history=True))["edges"][0]["current"] is False
        assert (await mem.resolve_duplicate(3, same=True))["merge_id"] == 8
        assert (await mem.undo_merge(8))["undone"] is True
        assert await mem.sources.text("s" * 32) == "Say hi."
        assert await mem.sources.text(external_id="doc-1") == "Say hi."
        assert (await mem.sources.learn_again("s" * 32)).status == "reading"
        assert (await mem.sources.learn_again(external_id="doc-1")).status == "reading"
        await mem.memories.add("Tomorrow works", timezone="+05:30")
        await mem.session("run-1", timezone="+05:30").save([{"role": "user", "content": "Hi"}])

    asyncio.run(run())
    assert seen[0][3] == {"timezone": "+05:30"} and seen[-1][3]["timezone"] == "+05:30"
    assert datetime.now(timezone.utc).year >= 2026           # the module's name for the stdlib stays usable beside the arg
