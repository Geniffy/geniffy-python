"""Skills from Python: the list, the match at the moment an error appears (a long error sent as its first and last
lines, then the command), the check against the code and the outcome, sync and async, each asking for exactly what
the API takes, on a bound space too."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from geniffy import AsyncGeniffy, Geniffy

KEY = "gnf_live_" + "k" * 43
CARD = ("Skill: Generate the routes before running tests\nUse it when: npm test fails with ERR_MODULE_NOT_FOUND on "
        "src/generated/routes.js\nSteps:\n1. run npm run routes\n2. run npm test\nHow to check: npm test passes")
SKILL = {"id": 4, "project": "routes", "statement": "Generate the routes before running tests", "steps": ["run npm run routes"],
         "mentions": {"errors": ["ERR_MODULE_NOT_FOUND"], "files": [], "commands": ["npm run routes"], "symbols": []},
         "uses": 2, "helped": 1, "failed": 0, "review": "live", "card": CARD}


def fake(seen):
    def handler(r: httpx.Request) -> httpx.Response:
        body = json.loads(r.content or b"{}")
        seen.append((r.method, r.url.path, dict(r.url.params), body, r.headers.get("x-geniffy-space")))
        if r.url.path == "/v1/skills":
            return httpx.Response(200, json={"skills": [SKILL]})
        if r.url.path == "/v1/skills/match":
            return httpx.Response(200, json={"skills": [SKILL] if "ERR_MODULE_NOT_FOUND" in body["text"] else []})
        if r.url.path == "/v1/skills/4/check":
            return httpx.Response(200, json={"id": 4, "status": "current", "review": "live" if body["ok"] else "parked",
                                             "missing": body["missing"]})
        if r.url.path == "/v1/skills/report":
            return httpx.Response(200, json={"month": r.url.params.get("month") or "2026-12", "learned": 3, "handed": 12,
                                             "helped": 9, "failed": 2, "parked": 1, "restored": 0, "retired": 1,
                                             "live_now": 2, "parked_now": 0, "top": [{"id": 4, "helped": 6}]})
        if r.url.path == "/v1/skills/retired":
            return httpx.Response(200, json={"skills": [dict(SKILL, retired_by="person", retired_at="2026-12-04T10:00:00Z")]})
        if r.url.path == "/v1/skills/4/review":
            return httpx.Response(200, json={"id": 4, "status": "ended" if body["action"] == "retire" else "current",
                                             "review": "live"})
        if r.url.path == "/v1/skills/4/outcome":
            return httpx.Response(200, json={"id": 4, "status": "current", "helped": 2 if body["helped"] else 1,
                                             "failed": 0 if body["helped"] else 1})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "No such thing."}})
    return handler


def test_skills_ask_for_what_the_api_takes():
    seen = []
    g = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(fake(seen))))
    assert g.skills.list("routes")[0]["card"] == CARD
    assert seen[-1][:3] == ("GET", "/v1/skills", {"project": "routes", "limit": "50"})
    found = g.skills.match("Error [ERR_MODULE_NOT_FOUND]: Cannot find module src/generated/routes.js",
                           command="npm test", project="routes")
    assert found[0]["id"] == 4
    assert seen[-1][3] == {"text": "Error [ERR_MODULE_NOT_FOUND]: Cannot find module src/generated/routes.js\n$ npm test",
                           "k": 3, "project": "routes"}
    assert g.skills.match("docker: permission denied") == [], "an unrelated error brings nothing"
    assert g.skills.check(4, ok=False, missing=["src/generated/routes.js"])["review"] == "parked"
    assert seen[-1][3] == {"ok": False, "missing": ["src/generated/routes.js"]}
    assert g.skills.outcome(4, helped=True)["helped"] == 2
    assert seen[-1][3] == {"helped": True}
    g.space("customer_1042").skills.list()
    assert seen[-1][4] == "customer_1042", "a bound client reads its user's own"


def test_a_long_error_is_sent_as_its_first_and_last_lines():
    seen = []
    g = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(fake(seen))))
    traceback = ["Traceback (most recent call last):"] + [f'  File "app.py", line {i}, in f{i}' for i in range(40)] + \
                ["ModuleNotFoundError: No module named 'ledger.fields'"]
    g.skills.match("\n".join(traceback), command="python -m pytest -q", limit=20)
    text = seen[-1][3]["text"]
    assert text.startswith("Traceback (most recent call last):")
    assert "\n...\n" in text and "No module named 'ledger.fields'" in text, "the end of a traceback says what went wrong"
    assert text.endswith("\n$ python -m pytest -q")
    assert seen[-1][3]["k"] == 10, "at most ten come back"
    with pytest.raises(ValueError):
        g.skills.match("  \n ")


def test_the_async_client_has_skills_too():
    seen = []

    async def go():
        g = AsyncGeniffy(api_key=KEY, http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake(seen))))
        assert (await g.skills.list())[0]["id"] == 4
        assert (await g.skills.match("ERR_MODULE_NOT_FOUND", command="npm test"))[0]["id"] == 4
        assert (await g.skills.check(4, ok=True))["review"] == "live"
        assert (await g.skills.outcome(4, helped=False))["failed"] == 1
    asyncio.run(go())
    assert [x[1] for x in seen] == ["/v1/skills", "/v1/skills/match", "/v1/skills/4/check", "/v1/skills/4/outcome"]


def test_the_months_report_the_retired_skills_and_a_persons_word():
    seen = []
    g = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(fake(seen))))
    out = g.skills.report("2026-11", project="routes")
    assert out["helped"] == 9 and out["top"][0]["id"] == 4
    assert seen[-1][:3] == ("GET", "/v1/skills/report", {"month": "2026-11", "project": "routes"})
    assert g.skills.report()["month"] == "2026-12" and seen[-1][2] == {}
    assert g.skills.retired()[0]["retired_by"] == "person"
    assert g.skills.retire(4)["status"] == "ended" and seen[-1][3] == {"action": "retire"}
    assert g.skills.restore(4)["status"] == "current" and seen[-1][3] == {"action": "restore"}

    async def go():
        a = AsyncGeniffy(api_key=KEY, http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake(seen))))
        assert (await a.skills.report())["handed"] == 12
        assert (await a.skills.retired("routes"))[0]["id"] == 4
        assert (await a.skills.retire(4))["status"] == "ended"
        assert (await a.skills.restore(4))["status"] == "current"
    asyncio.run(go())
