"""The Geniffy client: Geniffy (blocking) and AsyncGeniffy (asyncio), over https://api.geniffy.com/v1.

    from geniffy import Geniffy
    g = Geniffy()                                   # reads GENIFFY_API_KEY
    g.memories.add("Priya Nair signs the Lumen renewal, and it comes up in March.")
    print(g.ask("Who signs the Lumen renewal?").answer)

Retries: reads, deletes and putting a file (the same text again changes nothing) are retried on network errors,
408, 429 and 5xx; adding and moving are retried only when the request never reached Geniffy (a failed
connection) or on 429, so a retry never saves a note twice.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import random
import re
import time
from datetime import date, datetime
from typing import IO, Any, AsyncIterator, Dict, Iterable, Iterator, List, Optional, Set, Tuple, Union
from urllib.parse import quote

import httpx

from ._errors import (APIConnectionError, AuthenticationError, BadRequestError, GeniffyError, NotFoundError,
                      from_response)
from ._types import (Answer, File, FileInfo, FilePage, Key, Kind, Memory, MemoryDetail, MemoryPage, Source,
                     SourcePage, Webhook, WebhookDelivery)

__version__ = "0.9.0"
DEFAULT_BASE_URL = "https://api.geniffy.com"
# Each region's address, by name. An account's memory is stored in the region it was made in, and its key works only
# there, so a client calls that region; "in" is the default.
REGIONS = {"in": DEFAULT_BASE_URL, "eu": "https://eu.api.geniffy.com"}
_RETRY_STATUS = {408, 429, 500, 502, 503, 504}
# An idle connection is kept for a minute, not httpx's 5 seconds: an app that calls on every turn of a chat or a voice
# call (a briefing, then a save) reuses it instead of paying DNS, TCP and TLS again each turn. Geniffy's API holds an
# idle connection open for minutes, so a kept one is still open when it is used.
_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=60.0)
FileInput = Union[str, "os.PathLike[str]", bytes, IO[bytes]]
# A source's labels: your own name/value pairs. A filter by them: every name must match, and a list of values is
# any one of them ({"channel": ["email", "chat"]}).
Labels = Dict[str, str]
LabelFilter = Dict[str, Union[str, List[str]]]


_INTEGRATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._+-]{0,31}$")


# The docs' own stand-in for a key, and the usual others: sent, each is refused by the API with a sentence that only says
# the key is wrong. Caught here, the client says where the stand-in came from before any call is made. Only these
# are refused here: whether a real-looking key works is the API's to say, so a key of a shape this version does not
# know is never turned away by it.
_PLACEHOLDER = re.compile(r"^(?:gnf_live_)?(?:\.{2,}|\u2026|x{3,}|\*{3,}|<[^>]*>|\{[^}]*\}|\[[^\]]*\]|"
                          r"(?:your|my)?[_-]?(?:geniffy)?[_-]?(?:api)?[_-]?(?:key|token|secret)(?:[_-]?here)?)$", re.I)
_KEY_HOME = "Make one at https://geniffy.com/app/api/keys (in the Geniffy app: API, Keys)."


def _tidy_key(key: str) -> str:
    """A key as it was meant: without the quotes or spaces a .env file, a shell or a copy and paste left around it."""
    k = (key or "").strip()
    while len(k) >= 2 and k[0] == k[-1] and k[0] in "\"'`":
        k = k[1:-1].strip()
    return re.sub(r"\s+", "", k.strip("\"'`"))


def _dotenv_key(folder: Optional[str] = None) -> Tuple[str, str]:
    """GENIFFY_API_KEY from a .env file in the folder the program runs in, and the file's path; ("", "") without one.
    Only that one line is read, and nothing is put in the environment: the file is a place a key is kept, not a
    configuration this client applies."""
    path = os.path.join(folder or os.getcwd(), ".env")
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return "", ""
    for line in lines:
        m = re.match(r"^\s*(?:export\s+)?GENIFFY_API_KEY\s*=\s*(.*)$", line)
        if not m:
            continue
        value, quote_mark = m.group(1).strip(), m.group(1).strip()[:1]
        if quote_mark in ("'", '"'):
            end = value.find(quote_mark, 1)                       # KEY="value"  # a comment
            value = value[1:end] if end > 0 else value[1:]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0]     # KEY=value  # a comment
        return _tidy_key(value), path
    return "", ""


def _api_key(api_key: Optional[str]) -> str:
    """The key: api_key, else GENIFFY_API_KEY, else GENIFFY_API_KEY in a .env file where the program runs. Each is
    used only when the one before it is not set, so a key passed or set in the environment always wins."""
    given, said = (api_key, "api_key") if (api_key or "").strip() else (os.environ.get("GENIFFY_API_KEY"), "GENIFFY_API_KEY")
    key = _tidy_key(given or "")
    if not key:
        key, path = _dotenv_key()
        said = f"GENIFFY_API_KEY in {path}"
    if not key:
        raise AuthenticationError("No API key. Pass api_key=..., set GENIFFY_API_KEY, or put the line "
                                  "GENIFFY_API_KEY=gnf_live_... in a .env file in the folder you run from. " + _KEY_HOME)
    if _PLACEHOLDER.match(key):
        raise AuthenticationError(f"{said} holds {key[:24]!r}, the example from the docs, not a key. " + _KEY_HOME)
    return key


def _settings(api_key: Optional[str], base_url: Optional[str],
              integration: Optional[str] = None, region: Optional[str] = None) -> Tuple[str, str, Dict[str, str]]:
    key = _api_key(api_key)
    url = _base_url(base_url, region)
    agent = f"geniffy-python/{__version__}"
    if integration:
        if not _INTEGRATION.match(integration):
            raise ValueError("integration is a name and a version, such as \"langchain-geniffy/0.1.0\".")
        agent = f"{agent} {integration}"          # the Requests page shows which integration made each call
    headers = {"Authorization": f"Bearer {key}", "User-Agent": agent, "Accept": "application/json"}
    return key, url, headers


def _setting(given: Optional[str], name: str, variable: str) -> Tuple[str, str]:
    """An argument, else its environment variable, and which of the two it came from. A blank one counts as not set:
    docker compose passes a variable the host never set as "", which means the default, not a region or an address
    named ""."""
    own = (given or "").strip()
    return (own, name) if own else ((os.environ.get(variable) or "").strip(), variable)


def _base_url(base_url: Optional[str], region: Optional[str]) -> str:
    """Where calls go: base_url, else GENIFFY_BASE_URL, else the region's address (region, else GENIFFY_REGION, else
    "in"). A region is checked wherever it is named, a base URL or not. A base URL that is another region's address
    is refused rather than called: a GENIFFY_BASE_URL left over in an environment would otherwise send one region's
    data to the other, under a key that works only in its own. Any other address (a local server, a test double)
    wins as before."""
    named, said = _setting(region, "region", "GENIFFY_REGION")
    where = named.lower()
    if where and where not in REGIONS:
        raise ValueError(f"{said} is one of: {', '.join(REGIONS)} (the region your account was made in).")
    url, given = _setting(base_url, "base_url", "GENIFFY_BASE_URL")
    if not url:
        return REGIONS[where or "in"]
    url = url.rstrip("/")
    other = next((name for name, address in REGIONS.items() if address == url.lower()), None)
    if where and other and other != where:
        raise ValueError(f"{said} is {where!r}, but {given} is the address of region {other!r} ({url}). Keep one of "
                         "the two: the region your account was made in.")
    return url


def _search_full(out: Dict[str, Any]) -> Dict[str, Any]:
    return {"memories": [Memory.from_json(m) for m in out.get("memories") or []],
            # 0.8.0: saved text whose own words match, found from the moment it is saved (left out by an older API)
            "saved": list(out.get("saved") or []),
            "lessons": list(out.get("lessons") or []), "episodes": list(out.get("episodes") or []),
            "intentions": list(out.get("intentions") or [])}


# The API's own words for a space name it refuses (the server's service.BAD_SPACE), so a name refused here reads as one
# refused there. Only what cannot travel at all is refused here: a space goes in a header, and a header holds no
# letter outside ASCII (httpx raised UnicodeEncodeError for "রহিম", outside any GeniffyError; outsider test,
# 12 Dec 2026). The rest of the rule is the API's to apply, so a name a later API allows is never refused by this one.
BAD_SPACE = ("A space is your own name for one of your users: up to 128 letters, digits, dots, dashes, underscores, "
             "@ or +, starting with a letter, a digit or +, like customer_1042, rina.das@example.com or "
             "+14155550123.")


def _space_name(space: Any, what: str = "space()") -> str:
    """One of your users, by your own name for them: a string, or an int id. A blank one is refused, not
    read as no space: a client with no space reads YOUR memory, so a user with no id would land in it."""
    if isinstance(space, bool) or not isinstance(space, (str, int)):
        raise TypeError(f"{what} takes your name for one of your users, a string or an int id, "
                        f"not {type(space).__name__}.")
    name = str(space).strip()
    if not name:
        raise ValueError(f"{what} got a blank space. A client with no space reads your own memory, so a user "
                         "with no id would land in it. Pass the user's id, or use the client itself for your "
                         "own memory.")
    if any(not (32 <= ord(c) < 127) for c in name):
        raise BadRequestError(BAD_SPACE + " This one has letters outside A to Z: name the space by your own id for the "
                              "person (a number, an email address or a phone number), and keep their name in what "
                              "you save.", code="bad_space")
    return name


def _delay(attempt: int, response: Optional[httpx.Response]) -> float:
    if response is not None:
        try:
            wait = float(response.headers.get("retry-after", ""))
            if 0 <= wait <= 60:
                return wait
        except ValueError:
            pass
    return min(8.0, 0.5 * (2 ** attempt)) * (0.75 + random.random() / 2)


def _retryable(method: str, response: Optional[httpx.Response], error: Optional[Exception]) -> bool:
    if error is not None:
        # a connection that never opened never delivered the request: always safe to send again
        return method not in ("POST", "PATCH") or isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
    assert response is not None
    if response.status_code == 429:
        return True
    return method not in ("POST", "PATCH") and response.status_code in _RETRY_STATUS


def _body(response: httpx.Response) -> Dict[str, Any]:
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError:
        return {"error": {"code": "bad_response", "message": response.text[:300]}}
    return data if isinstance(data, dict) else {"data": data}


def _file(file: FileInput, filename: Optional[str]) -> Tuple[str, bytes]:
    """(name, bytes) for a path, raw bytes or an open binary file; read whole so a retry can resend it."""
    if isinstance(file, (str, os.PathLike)):
        path = os.fspath(file)
        with open(path, "rb") as fh:
            return filename or os.path.basename(path), fh.read()
    if isinstance(file, (bytes, bytearray)):
        return filename or "file", bytes(file)
    data = file.read()
    if isinstance(data, str):
        raise TypeError("Open the file in binary mode: open(path, 'rb').")
    return filename or os.path.basename(str(getattr(file, "name", "") or "")) or "file", data


def _note_or_link(text: Optional[str], url: Optional[str], title: Optional[str]) -> Dict[str, Any]:
    if (text is None) == (url is None):
        raise ValueError("Pass the text of a note, or url=... for a web page (one of them).")
    body: Dict[str, Any] = {"text": text} if text is not None else {"url": url}
    if title:
        body["title"] = title
    return body


SaidAt = Union[str, datetime, date, None]


def _add_body(text: Optional[str], url: Optional[str], messages: Optional[List[Dict[str, Any]]],
              title: Optional[str], said_at: SaidAt, external_id: Optional[str] = None,
              labels: Optional[Labels] = None, session: Optional[str] = None,
              timezone: Optional[str] = None) -> Dict[str, Any]:
    if session is not None:   # the API says the same: refused here before anything is sent
        if messages is None:
            raise ValueError("session goes with messages: the turns of the session.")
        if external_id is not None:
            raise ValueError("Send session or external_id, not both: the session is the source's id.")
        if said_at is not None:
            raise ValueError("said_at does not go with session: each turn is dated as it arrives.")
    body = _note_or_link(text, url, title) if messages is None else {"messages": list(messages)}
    if session is not None:
        body["session"] = str(session)
    if external_id is not None:
        body["external_id"] = str(external_id)
    if labels is not None:
        body["labels"] = dict(labels)
    if messages is not None and title:
        body["title"] = title
    if said_at is not None:
        if url is not None:
            raise ValueError("said_at goes with a note or a conversation: a web page is read as it is today.")
        # a datetime with no time zone is read as UTC by the API
        body["said_at"] = said_at.isoformat() if isinstance(said_at, (datetime, date)) else str(said_at)
    if timezone:
        body["timezone"] = str(timezone)
    return body


def _multipart(file: FileInput, filename: Optional[str], title: Optional[str], external_id: Optional[str] = None,
               labels: Optional[Labels] = None):
    name, content = _file(file, filename)
    files = {"file": (name, content, mimetypes.guess_type(name)[0] or "application/octet-stream")}
    data = {k: str(v) for k, v in (("title", title), ("external_id", external_id)) if v}
    if labels is not None:
        data["labels"] = json.dumps(dict(labels))
    return files, (data or None)


def _one_source(source_id: Optional[str], external_id: Optional[str]) -> None:
    if (source_id is None) == (external_id is None):
        raise TypeError("Name the source by its id or by your own external_id, one of the two.")


_NO_EXTERNAL = "No source in this space has that external_id."


def _hold(http: Any, left: float) -> float:
    """How long to ask Geniffy to hold a wait open: up to 30 seconds, never past the caller's deadline, and
    never so long that this client's own read timeout fires first. With a short timeout this comes to 0,
    and waiting falls back to asking every `interval` seconds."""
    read = getattr(getattr(http, "timeout", None), "read", None)
    cap = 30.0 if read is None else float(read) - 5.0
    return round(max(0.0, min(left, cap, 30.0)), 1)


def _label_params(labels: Optional[LabelFilter]) -> Dict[str, Any]:
    """A filter in a query string: label=name:value, once for each value."""
    if not labels:
        return {}
    return {"label": [f"{k}:{v}" for k, vs in labels.items() for v in (vs if isinstance(vs, list) else [vs])]}


def _page_params(kind: Optional[Kind], limit: int, cursor: int, labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
    params: Dict[str, Any] = {"limit": limit, "cursor": cursor, **_label_params(labels)}
    if kind:
        params["kind"] = kind
    return params


def _with_labels(body: Dict[str, Any], labels: Optional[LabelFilter]) -> Dict[str, Any]:
    if labels:
        body["labels"] = dict(labels)
    return body


def _search_body(q: str, limit: int, kind: Optional[Kind], labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {"q": q, "limit": limit}
    if kind:
        body["kind"] = kind
    return _with_labels(body, labels)


def _brief_params(subject: Optional[str], limit: int, labels: Optional[LabelFilter]) -> Dict[str, Any]:
    q: Dict[str, Any] = {"limit": limit, **_label_params(labels)}
    if subject:
        q["subject"] = subject
    return q


def _briefing_body(project: Optional[str], cue: str, budget_chars: int) -> Dict[str, Any]:
    body: Dict[str, Any] = {"cue": cue or "", "budget_chars": int(budget_chars)}
    if project:
        body["project"] = project
    return body


def _graph_params(history: bool) -> Optional[Dict[str, Any]]:
    return {"history": "true"} if history else None


def _changes_params(since: int, limit: int) -> Dict[str, Any]:
    return {"since": int(since), "limit": int(limit)}


def _unreached(base: str, error: Exception, timeout: float) -> str:
    """Why a call never arrived, in words: where it went and the reason ("Couldn't reach Geniffy: ConnectError." told
    nobody anything; outsider test, 12 Dec 2026)."""
    if isinstance(error, httpx.TimeoutException):
        return f"Geniffy at {base} did not answer within {timeout:g} seconds."
    why = str(error).strip()
    return f"Couldn't reach Geniffy at {base}: {why or type(error).__name__}."


def _person_path(space_id: str, call: str) -> str:
    if not space_id:
        raise ValueError(f"{call} is for one of your users: client.space(\"customer_1042\").{call.rstrip('()')}(...)")
    return f"/v1/spaces/{quote(space_id, safe='')}"


def _person_body(name: Optional[str], about: Optional[str]) -> Dict[str, Any]:
    body = {k: str(v) for k, v in (("name", name), ("about", about)) if v is not None}
    if not body:
        raise ValueError("Pass name, about, or both: only what you pass changes.")
    return body


def _timezone_body(timezone: Optional[str], date_order: Optional[str]) -> Dict[str, Any]:
    if timezone is None and date_order is None:
        raise ValueError("Pass a timezone (an IANA zone or an offset such as +05:30), date_order, or both.")
    body: Dict[str, Any] = {}
    if timezone is not None:
        body["timezone"] = str(timezone)
    if date_order is not None:
        body["date_order"] = str(date_order)
    return body


def _project_params(project: Optional[str], **more: Any) -> Dict[str, Any]:
    out = {k: v for k, v in more.items() if v is not None}
    if project:
        out["project"] = project
    return out


_ERROR_LINE = re.compile(r"^\s*E\s{2,}\S|\b\w*(Error|Exception)\b|\bfatal\b|\bcannot\b|\bnot found\b|\bno such\b"
                         r"|\bFAIL(ED)?\b", re.I)


def _match_body(error: str, command: Optional[str], project: Optional[str], limit: int) -> Dict[str, Any]:
    """What /v1/skills/match takes: the error as the agent saw it, then the command on a line of its own. A long error
    goes as its first and last lines and, from between them, the lines that read as an error: a traceback or a test
    run says what went wrong at its end, pytest's collection errors in the middle."""
    lines = [line.rstrip() for line in str(error or "").split("\n") if line.strip()]
    if len(lines) > 15:
        middle = [line for line in lines[6:-6] if _ERROR_LINE.search(line)][:6]
        parts = ["\n".join(lines[:6])[:1000], "..."] + (["\n".join(middle)[:1000], "..."] if middle else [])
        said = "\n".join(parts + ["\n".join(lines[-6:])[-1000:]])
    else:
        said = "\n".join(lines)[:2500]
    cmd = (command or "").strip()
    text = (said + (f"\n$ {cmd[:500]}" if cmd else "")).strip()
    if not text:
        raise ValueError("Pass the error your agent saw, as the tool printed it.")
    body: Dict[str, Any] = {"text": text[:4000], "k": max(1, min(10, int(limit)))}
    if project:
        body["project"] = project
    return body


# ── blocking ──────────────────────────────────────────────────────────────────
class Geniffy:
    """A person's memory, from Python. Every call reaches only the memory of the key's owner.

    Building an app on this, give each of YOUR users a space and nothing else can read it:

        client = Geniffy(api_key=...)        # once, for the process
        mem = client.space(user.id)          # per request
        mem.memories.add("Prefers WhatsApp, not email.")
        print(mem.ask("How should we reach them?").answer)

    Name no space and the client reaches your own memory, the one the Geniffy app shows you.
    """

    def __init__(self, api_key: Optional[str] = None, *, base_url: Optional[str] = None, timeout: float = 60.0,
                 max_retries: int = 2, http_client: Optional[httpx.Client] = None,
                 space: Union[str, int, None] = None, integration: Optional[str] = None,
                 region: Optional[str] = None):
        _, url, headers = _settings(api_key, base_url, integration, region)
        self.max_retries = max(0, int(max_retries))
        self._http = http_client or httpx.Client(timeout=timeout, limits=_LIMITS)
        self.space_id = "" if space is None else _space_name(space, "space=")
        # One header carries the space, so every call a bound client makes is scoped without a
        # single method taking it, and a space can never be lost by forgetting an argument.
        if self.space_id:
            headers = {**headers, "X-Geniffy-Space": self.space_id}
        self._url, self._headers = url, headers
        self._api_key, self._base_url, self._timeout, self._integration = api_key, base_url, timeout, integration
        self._region = region
        self.memories = Memories(self)
        self.sources = Sources(self)
        self.files = Files(self)
        self.keys = Keys(self)
        self.sections = Sections(self)
        self.skills = Skills(self)
        self.webhooks = Webhooks(self)

    def space(self, space: Union[str, int]) -> "Geniffy":
        """The same client, pointed at one of YOUR users. It shares this client's connection pool,
        so one per request is cheap. `space` is your own name for that user, the id you already give
        them: up to 128 letters, digits, dots, dashes, underscores, @ or +, so an id, an email address or a phone
        number. A blank one (or None) is refused rather than read as your own memory."""
        return Geniffy(self._api_key, base_url=self._base_url, timeout=self._timeout,
                       max_retries=self.max_retries, http_client=self._http, space=_space_name(space),
                       integration=self._integration, region=self._region)

    def _request(self, method: str, path: str, **kw: Any) -> Dict[str, Any]:
        for attempt in range(self.max_retries + 1):
            response, error = None, None
            try:
                response = self._http.request(method, self._url + path, headers=self._headers, **kw)
            except httpx.TransportError as e:
                error = e
            if attempt < self.max_retries and _retryable(method, response, error):
                time.sleep(_delay(attempt, response))
                continue
            if error is not None:
                raise APIConnectionError(_unreached(self._url, error, self._timeout)) from error
            assert response is not None
            body = _body(response)
            if response.status_code >= 400:
                raise from_response(response.status_code, body, response.headers.get("x-request-id"))
            return body
        raise AssertionError("unreachable")  # pragma: no cover

    def ask(self, question: str, *, labels: Optional[LabelFilter] = None) -> Answer:
        """An answer from your memory only. When nothing you added supports one, .answer is None. With labels,
        only from what the sources carrying them said."""
        return Answer.from_json(self._request("POST", "/v1/ask", json=_with_labels({"question": question}, labels)))

    def search(self, q: str, *, limit: int = 10, kind: Optional[Kind] = None,
               labels: Optional[LabelFilter] = None) -> List[Memory]:
        """The memories that best match q, best first. labels={"channel": "email"} keeps to the sources
        carrying them: every name must match, and a list of values is any one of them."""
        out = self._request("POST", "/v1/search", json=_search_body(q, limit, kind, labels))
        return [Memory.from_json(m) for m in out.get("memories") or []]

    def search_full(self, q: str, *, limit: int = 10, kind: Optional[Kind] = None,
                    labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
        """The same search, with everything else the memory learned that bears on q: the memories (as Memory),
        then the lessons (rules and how-tos), episodes (what happened) and intentions (open promises) that match
        it, by meaning and by the words themselves, each naming its source. `saved` holds saved text whose own
        words match ({"text", "status", "source"}), so what was added a moment ago is found before its memories
        are learned. With labels, or a kind other than all, only memories come back."""
        out = self._request("POST", "/v1/search", json=_search_body(q, limit, kind, labels))
        return _search_full(out)

    def context(self, question: str, *, limit: int = 12, kind: Optional[Kind] = None,
                with_sources: bool = True, labels: Optional[LabelFilter] = None) -> str:
        """The memories that bear on a question, already written out for YOUR prompt:

            prompt = f"{mem.context(question)}

User: {question}"

        This is the ten lines of formatting every integration writes after calling search, so it is
        written here once. It is never empty: when nothing is held it says so in words, because an
        empty block reads to a model as permission to invent. With labels, only what the sources carrying
        them said."""
        return str(self.context_full(question, limit=limit, kind=kind, with_sources=with_sources,
                                     labels=labels)["context"])

    def context_full(self, question: str, *, limit: int = 12, kind: Optional[Kind] = None,
                     with_sources: bool = True, labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
        """The same, with the memories behind it and whether anything was found."""
        return self._request("POST", "/v1/context", json=_with_labels(
            {"question": question, "limit": limit, "kind": kind, "with_sources": with_sources}, labels))

    def profile(self, subject: Optional[str] = None) -> Dict[str, Any]:
        """What stays true about someone, and what is going on with them now."""
        return self._request("GET", "/v1/profile", params={"subject": subject} if subject else None)

    def brief(self, subject: Optional[str] = None, *, limit: int = 60,
              labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
        """What to read before dealing with someone."""
        return self._request("GET", "/v1/brief", params=_brief_params(subject, limit, labels))

    def graph(self, *, history: bool = False) -> Dict[str, Any]:
        """Who and what the memory holds, and how they connect, as it is now: nodes (each a person, company, project,
        place or other), edges (each with the memories behind it), possible_duplicates (two nodes, a and b by their ids,
        to decide with resolve_duplicate) and typing (True while older memories are still being sorted). history=True adds lines that
        ended: such an edge has current False and until, the day it ended."""
        return self._request("GET", "/v1/graph", params=_graph_params(history))

    def resolve_duplicate(self, duplicate_id: int, *, same: bool) -> Dict[str, Any]:
        """Decide one of graph()'s possible_duplicates. same=True merges the two, keeping the fuller name and every
        memory and line of both, and returns merge_id, which undo_merge takes. same=False keeps them apart, and the
        pair is not suggested again."""
        return self._request("POST", f"/v1/graph/duplicates/{int(duplicate_id)}", json={"same": bool(same)})

    def undo_merge(self, merge_id: int) -> Dict[str, Any]:
        """The two records apart again, each with its own memories and lines."""
        return self._request("POST", f"/v1/graph/merges/{int(merge_id)}/undo")

    def changes(self, *, since: int = 0, limit: int = 50) -> Dict[str, Any]:
        """What changed after a cursor, oldest first: what ended, was replaced, was done, was moved or now clashes. For
        an agent that holds a briefing through a long run: pass briefing_full()'s cursor, act on what comes back, then
        pass the cursor this returns. {"changes": [...], "cursor": ..., "more": ...}; since=0 reads every change."""
        return self._request("GET", "/v1/changes", params=_changes_params(since, limit))

    def timezone(self) -> Dict[str, Any]:
        """Where this user is, as set_timezone left it: {"timezone": ..., "date_order": ...}."""
        return self._request("GET", "/v1/timezone")

    def set_timezone(self, timezone: Optional[str] = None, *, date_order: Optional[str] = None) -> Dict[str, Any]:
        """Set where this user is, once, so their dates read right: "tomorrow" said at 22:30 in Los Angeles is the next
        day there, whatever the day is in UTC. timezone is an IANA zone or an offset ("Europe/Berlin", "+05:30"; "" goes
        back to UTC). date_order is how they write a numeric date: "DMY", "MDY", or "" for their zone's way."""
        return self._request("PUT", "/v1/timezone", json=_timezone_body(timezone, date_order))

    # ── what a session opens with: where things stand, what happened, what was learned and promised
    def briefing(self, *, project: Optional[str] = None, cue: str = "", budget_chars: int = 6000) -> str:
        """What this moment needs, written out for YOUR prompt within budget_chars: where the project stands (goal,
        focus, open items, decisions, next steps), what is due or was promised, the rules and lessons that apply,
        what happened (the latest and the most related to cue first), then the memories, each dated. Open a session
        with it, and call it again when the task changes:

            system = f"{mem.briefing(project='checkout', cue=user_message)}\n\n{instructions}"

        project is the label your sources carry (a project, context, thread or repo label); leave it out for
        every project. Read, not written by a model, so it is fast enough for every turn."""
        return str(self.briefing_full(project=project, cue=cue, budget_chars=budget_chars)["briefing"])

    def briefing_full(self, *, project: Optional[str] = None, cue: str = "", budget_chars: int = 6000) -> Dict[str, Any]:
        """The same, with its parts: now (each with its status, the work's state in a line), due (each with due and
        overdue), lessons, episodes, memories, each with its source; last (the latest sitting), unread (the newest
        turns not yet read into the rest) and cursor (what changes() takes, to hear what ends while you hold this)."""
        return self._request("POST", "/v1/briefing", json=_briefing_body(project, cue, budget_chars))

    def now(self, project: Optional[str] = None) -> List[Dict[str, Any]]:
        """Where things stand, per project: goal, focus, what is open (and since when), decisions with their
        reasons, next steps, blockers and what was finished."""
        return list(self._request("GET", "/v1/now", params=_project_params(project)).get("now") or [])

    def episodes(self, project: Optional[str] = None, *, limit: int = 20) -> List[Dict[str, Any]]:
        """What happened, as stories, newest first: what happened, how it ended, what it led to, its source."""
        return list(self._request("GET", "/v1/episodes", params=_project_params(project, limit=limit)).get("episodes") or [])

    def lessons(self, project: Optional[str] = None, *, limit: int = 50) -> List[Dict[str, Any]]:
        """Rules, how-tos and lessons, strongest first, each with when it applies and why. Each names the sources it
        was learned from last, five at most and the oldest of them first, and sources_total says how many in all."""
        return list(self._request("GET", "/v1/lessons", params=_project_params(project, limit=limit)).get("lessons") or [])

    def intentions(self, *, status: str = "open", limit: int = 50) -> List[Dict[str, Any]]:
        """Promises and plans, yours and those made to you, with their triggers: open (the default), done or
        dropped. Each names the sources it came from last, five at most and the oldest of them first, and
        sources_total says how many in all; moved_from says when it was due before a later conversation moved it,
        oldest first."""
        return list(self._request("GET", "/v1/intentions", params={"status": status, "limit": limit}).get("intentions") or [])

    def set_intention(self, intention_id: int, status: str = "done") -> Dict[str, Any]:
        """Mark a promise or plan done, dropped, or open again."""
        return dict(self._request("POST", f"/v1/intentions/{int(intention_id)}", json={"status": status})["intention"])

    def memory_health(self) -> Dict[str, Any]:
        """How well the memory answers about its own work: each night it writes questions from what it read, answers
        them and marks the answers. `health` is the share right (0 to 1), with the questions; None before a night."""
        return self._request("GET", "/v1/memory-health")

    def export(self) -> Dict[str, Any]:
        """Everything held, as the user's own copy: every memory, current or not, with its status and the
        sentence it came from, every source, every file by its path ("files"; files.get(path) reads each one's
        text), and the stories, lessons and promises read from them ("episodes", "lessons", "intentions"), each
        with every source it names, and where things stand ("now"). On client.space(id), for a user who asks what
        you hold."""
        return self._request("GET", "/v1/export")

    def me(self) -> Dict[str, Any]:
        """Whose key this is, and which space this client is reading."""
        return self._request("GET", "/v1/me")

    def usage(self) -> Dict[str, Any]:
        """This month's use, for the whole account, against the plan (free, pro or max; startup or scale, a company's
        plan): learned_tokens (tokens learned from everything saved, your app's users included), included_tokens
        (what the plan learns in a month), waiting_tokens (saved and searchable, waiting to be learned next month),
        answers and included_answers, extra_on, extra_cap_usd and extra_used_usd (extra learning: past the plan, per
        million tokens and per 1,000 answers at the rate on geniffy.com/pricing, up to the cap), trial (on the 14 days of Pro), state (ok,
        near, over, extra or paused) and period_end (when it resets). Saving, briefings and search are free and
        never counted."""
        return self._request("GET", "/v1/usage")

    def session(self, session_id: str, *, title: Optional[str] = None, labels: Optional[Labels] = None,
                timezone: Optional[str] = None) -> "Session":
        """An agent's or a chat's session, saved as it goes into one memory: hand save() the whole conversation
        after each turn, and only the messages it has not sent yet go to Geniffy.

            run = mem.session("run-42", title="Refund agent")
            run.save(messages)   # after every turn

        timezone: where the person is, as on memories.add."""
        return Session(self, session_id, title, labels, timezone)

    def wrap(self, client: Any, *, session: Optional[str] = None, project: Optional[str] = None, remember: bool = True,
             briefing: bool = True, budget_chars: int = 6000, instructions: Optional[str] = None,
             on_error: Optional[Any] = None, own_memory: bool = False) -> Any:
        """A model client that remembers, in one line. Hand it an Anthropic or OpenAI client and use what comes back
        the same way:

            claude = client.space(user.id).wrap(Anthropic(), session=chat.id)
            reply = claude.messages.create(model=..., max_tokens=1024, messages=messages)

        Before each reply the user's briefing goes in the system prompt, after your own. After the final answer the run
        is saved, tool calls included, into one memory for the session. Streaming works as it did. If Geniffy can't be
        reached the reply goes on without memory, and on_error hears about it.

        session is the conversation (your chat's id): the history you send with every call is not saved again. Without
        it, each run is a memory of its own. remember=False only reads; briefing=False only saves. A client with no
        space is refused unless own_memory=True, since a user with no id would land in your own memory."""
        from ._wrap import wrap
        return wrap(self, client, session=session, project=project, remember=remember, briefing=briefing,
                    budget_chars=budget_chars, instructions=instructions, on_error=on_error, own_memory=own_memory)

    def person(self) -> Dict[str, Any]:
        """Who this user is, as set_person() left it: {"space", "name", "about", "timezone", "date_order"}."""
        return self._request("GET", _person_path(self.space_id, "person()"))

    def set_person(self, name: Optional[str] = None, *, about: Optional[str] = None) -> Dict[str, Any]:
        """Say who this user is. Named, what is said about them by name (a doctor's note, a support chat, an email
        about them) is theirs and kept; unnamed, it reads like someone else's health, faith or record and is held
        back. Naming them later keeps what was held back about them ("released" counts it). about: a few lines that
        help read what they say. "" clears either; only what you pass changes."""
        return self._request("PATCH", _person_path(self.space_id, "set_person()"), json=_person_body(name, about))

    def spaces(self) -> List[Dict[str, Any]]:
        """Which of your users have memory, busiest first."""
        return list(self._request("GET", "/v1/spaces").get("spaces") or [])

    def forget_space(self, space: Union[str, int]) -> Dict[str, Any]:
        """Everything one of your users ever said, gone: facts, sources, all of it. The call to make
        when they ask to be forgotten. It cannot be undone."""
        return self._request("DELETE", f"/v1/spaces/{quote(_space_name(space, 'forget_space()'), safe='')}")

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "Geniffy":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class Memories:
    def __init__(self, client: Geniffy):
        self._c = client

    def add(self, text: Optional[str] = None, *, url: Optional[str] = None,
            messages: Optional[List[Dict[str, Any]]] = None, title: Optional[str] = None,
            said_at: SaidAt = None, external_id: Optional[str] = None, labels: Optional[Labels] = None,
            session: Optional[str] = None, timezone: Optional[str] = None) -> Source:
        """Add a note (text), a web page (url=...) that Geniffy reads once, or a conversation
        (messages=[{"role": ..., "content": ...}]) as your framework already holds it: content as a
        string, or as Anthropic's blocks or OpenAI's parts, or parts as Gemini holds them. Only text is
        kept, system and developer messages are skipped, and who said what is kept, so the user's words
        become facts about the user. Learning takes a moment: see sources.wait().

        said_at: when a note or conversation from the past was said (a datetime, a date, or an ISO 8601
        string), so what it teaches is dated by it. Left out, now.

        external_id: your own id for it (a ticket's, a document's, a conversation's). Send again under the
        same id and that source is updated rather than added twice: only what changed is learned, and
        what was removed is taken back. Find or delete it by the same id with sources.get / delete.

        labels: up to 20 of your own name/value pairs ({"channel": "email", "project": "apollo"}) to filter
        search, context, ask, list and brief by. Sent again under the same external_id they replace the old
        ones, with nothing learned again; left out, they are kept; {} clears them.

        session: with messages, your id for an agent's or a chat's session saved as it goes. Each call adds its
        messages to one memory for the whole session, however long it gets, so send only the turns that are new
        since the last call; client.session(id).save(messages) works that out for you.

        timezone: where it was said, an IANA zone or an offset ("America/Los_Angeles", "+05:30"), so "tomorrow" and
        "the end of the month" read on that person's clock. Left out: the offset said_at or the messages' times carry,
        else the zone set_timezone gave them, else UTC."""
        body = _add_body(text, url, messages, title, said_at, external_id, labels, session, timezone)
        return Source.from_json(self._c._request("POST", "/v1/memories", json=body)["source"])

    def add_many(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Up to a hundred at once. One bad item does not take the rest down: every item comes back
        in the order you sent it, with either its source or why it was refused."""
        return self._c._request("POST", "/v1/memories/batch", json={"items": list(items)})

    def correct(self, memory_id: int, text: str) -> Dict[str, Any]:
        """Say what we got wrong, and what is right. The wrong memory is marked and never used
        again; what is right is learned as a new memory with its own source, so a correction leaves
        a trail rather than quietly overwriting."""
        return self._c._request("PATCH", f"/v1/memories/{int(memory_id)}", json={"text": text})

    def add_file(self, file: FileInput, *, filename: Optional[str] = None, title: Optional[str] = None,
                 external_id: Optional[str] = None, labels: Optional[Labels] = None) -> Source:
        """Add a file: PDF, Word (.docx), PowerPoint (.pptx), Excel (.xlsx), or text (.txt, .md, .csv, .html),
        as a path, bytes, or a file opened with 'rb'. Under an external_id,
        sending a new version updates the source that id names."""
        files, data = _multipart(file, filename, title, external_id, labels)
        return Source.from_json(self._c._request("POST", "/v1/memories/file", files=files, data=data)["source"])

    def list(self, *, kind: Optional[Kind] = None, limit: int = 50, cursor: int = 0,
             labels: Optional[LabelFilter] = None) -> MemoryPage:
        """One page of memories, newest first; with labels, only what the sources carrying them said."""
        return MemoryPage.from_json(self._c._request("GET", "/v1/memories",
                                                     params=_page_params(kind, limit, cursor, labels)))

    def iter(self, *, kind: Optional[Kind] = None, page_size: int = 100,
             labels: Optional[LabelFilter] = None) -> Iterator[Memory]:
        """Every memory, newest first, a page at a time."""
        cursor: Optional[int] = 0
        while cursor is not None:
            page = self.list(kind=kind, limit=page_size, cursor=cursor, labels=labels)
            yield from page.memories
            cursor = page.next

    def get(self, memory_id: int) -> MemoryDetail:
        """A memory, the sentence it came from (.memory.quote), and the values it held before."""
        return MemoryDetail.from_json(self._c._request("GET", f"/v1/memories/{int(memory_id)}"))

    def delete(self, memory_id: int) -> None:
        """Forget a memory for good."""
        self._c._request("DELETE", f"/v1/memories/{int(memory_id)}")


def _kept_ids(keep: Iterable[str]) -> Set[str]:
    """The external_ids a delete by labels leaves. One id on its own is refused: as a string it would read as
    its letters, and keep nothing."""
    if isinstance(keep, (str, bytes)):
        raise TypeError("keep is a collection of external_ids, such as a set, not one id.")
    return {str(k) for k in keep}


def _key_body(name: Optional[str], rpm: Optional[int], expires_at: SaidAt = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {}
    if name:
        body["name"] = name
    if rpm is not None:
        body["rpm"] = int(rpm)
    if expires_at is not None:
        # a datetime with no time zone is read as UTC; a date means the key works through that day
        body["expires_at"] = expires_at.isoformat() if isinstance(expires_at, (datetime, date)) else str(expires_at)
    return body


class Keys:
    """Keys limited to one of your users, on a client bound to that user: client.space(user_id).keys. Such a key
    reads and writes that user's memory and nothing else, so it is safe to hand to their own app or device."""

    def __init__(self, client: Geniffy):
        self._c = client

    def create(self, *, name: Optional[str] = None, rpm: Optional[int] = None, expires_at: SaidAt = None) -> Key:
        """A new key limited to this client's user. `.key` is shown once; keep it where their app can read it.
        rpm: requests a minute it may make (up to 600, the default). expires_at: when it stops working by itself
        (a datetime, or a date it works through); left out, it works until revoked."""
        return Key.from_json(self._c._request("POST", "/v1/keys", json=_key_body(name, rpm, expires_at)))

    def list(self) -> List[Key]:
        """The keys limited to this client's user that still work."""
        return [Key.from_json(k) for k in self._c._request("GET", "/v1/keys").get("keys") or []]

    def revoke(self, key_id: int) -> None:
        """One of this user's keys stops at once."""
        self._c._request("DELETE", f"/v1/keys/{int(key_id)}")


class Skills:
    """Skills: how-tos a session proved, each with its steps, how to check it and the proof that it worked. A coding
    agent with a Geniffy add-on gets them by itself; so does any agent of yours that saves its runs with
    session().save() or wrap(), tool calls and results included. When one of its tools fails, match() the error and
    put each card into the agent's next prompt; once it is clear whether that fixed it, say so with outcome():

        found = mem.skills.match(error, command=command, project="checkout")
        if found:
            hint = "\n\n".join(s["card"] for s in found)
        ...
        mem.skills.outcome(found[0]["id"], helped=True)
    """

    def __init__(self, client: Geniffy):
        self._c = client

    def list(self, project: Optional[str] = None, *, limit: int = 50) -> List[Dict[str, Any]]:
        """This memory's skills, strongest first: statement, applies_when, why, steps, check, proof, mentions (the
        files, commands, names and errors each uses), uses, helped, failed, review (live, or parked while something
        it names is missing) and card, the skill as an agent reads it."""
        return list(self._c._request("GET", "/v1/skills", params=_project_params(project, limit=limit)).get("skills") or [])

    def match(self, error: str, *, command: Optional[str] = None, project: Optional[str] = None,
              limit: int = 3) -> List[Dict[str, Any]]:
        """The skills that bear on an error, best first, the moment it appears. A skill comes back only when the
        error's own words agree with what it is for, so the same error seen again brings its fix and an unrelated
        one brings an empty list. Read, not written by a model: fast enough for every failed tool call. Leave
        secrets out of what you send."""
        return list(self._c._request("POST", "/v1/skills/match",
                                     json=_match_body(error, command, project, limit)).get("skills") or [])

    def check(self, skill_id: int, *, ok: bool, missing: Optional[List[str]] = None) -> Dict[str, Any]:
        """Say whether the files and names a skill uses are still there. Something gone parks the skill (never
        handed out) until it is found again; still gone a day later, it retires."""
        return dict(self._c._request("POST", f"/v1/skills/{int(skill_id)}/check",
                                     json={"ok": bool(ok), "missing": [str(m) for m in (missing or [])][:12]}))

    def outcome(self, skill_id: int, *, helped: bool) -> Dict[str, Any]:
        """Say what happened after a skill was handed out: helped=True when the work it was for then passed, False
        when the same error came back. Both are counted on the skill; one that fails three times without ever
        helping retires."""
        return dict(self._c._request("POST", f"/v1/skills/{int(skill_id)}/outcome", json={"helped": bool(helped)}))

    def report(self, month: Optional[str] = None, *, project: Optional[str] = None) -> Dict[str, Any]:
        """A month of skills in numbers (UTC): learned, handed (to an agent, for an error), helped (the work then
        passed), failed (the same error came back), parked, restored and retired; live_now and parked_now; and top,
        the skills that helped most that month. month is "YYYY-MM"; left out, this month."""
        params = {k: v for k, v in {"month": month, "project": project}.items() if v}
        return dict(self._c._request("GET", "/v1/skills/report", params=params))

    def retired(self, project: Optional[str] = None, *, limit: int = 50) -> List[Dict[str, Any]]:
        """The skills that retired, latest first, each with retired_by (check: its code was gone; outcome: it failed
        three times without ever helping; person), retired_at and what was missing."""
        return list(self._c._request("GET", "/v1/skills/retired", params=_project_params(project, limit=limit)).get("skills") or [])

    def retire(self, skill_id: int) -> Dict[str, Any]:
        """Stop handing a skill out. It stays as history, and restore() brings it back."""
        return dict(self._c._request("POST", f"/v1/skills/{int(skill_id)}/review", json={"action": "retire"}))

    def restore(self, skill_id: int) -> Dict[str, Any]:
        """Bring back a skill that retired, for any reason: live again, its failures forgiven."""
        return dict(self._c._request("POST", f"/v1/skills/{int(skill_id)}/review", json={"action": "restore"}))


def _section_body(name: str, description: str, keywords: Optional[List[str]], topics: Optional[List[str]]) -> Dict[str, Any]:
    return {"name": name, "description": description, "keywords": list(keywords or []), "topics": list(topics or [])}


class Sections:
    """The sections profiles are grouped into. On the plain client, for every one of your users; on a client
    bound to one user (client.space(id).sections), for that user only. A memory goes in a section when one of
    its keywords appears in it, or its topic is one of the section's."""

    def __init__(self, client: Geniffy):
        self._c = client

    def list(self) -> List[Dict[str, Any]]:
        """The sections, the app's own first, then the built-in ones; each says whom it applies to."""
        return list(self._c._request("GET", "/v1/profile/sections").get("sections") or [])

    def create(self, name: str, *, keywords: Optional[List[str]] = None, topics: Optional[List[str]] = None,
               description: str = "") -> Dict[str, Any]:
        """Add a section (or, under a name it already has, update it). Profiles regroup within a minute or so."""
        return self._c._request("POST", "/v1/profile/sections", json=_section_body(name, description, keywords, topics))

    def delete(self, section_id: int) -> None:
        self._c._request("DELETE", f"/v1/profile/sections/{int(section_id)}")


class AsyncSections:
    def __init__(self, client: AsyncGeniffy):
        self._c = client

    async def list(self) -> List[Dict[str, Any]]:
        return list((await self._c._request("GET", "/v1/profile/sections")).get("sections") or [])

    async def create(self, name: str, *, keywords: Optional[List[str]] = None, topics: Optional[List[str]] = None,
                     description: str = "") -> Dict[str, Any]:
        return await self._c._request("POST", "/v1/profile/sections",
                                      json=_section_body(name, description, keywords, topics))

    async def delete(self, section_id: int) -> None:
        await self._c._request("DELETE", f"/v1/profile/sections/{int(section_id)}")


class AsyncKeys:
    def __init__(self, client: AsyncGeniffy):
        self._c = client

    async def create(self, *, name: Optional[str] = None, rpm: Optional[int] = None,
                     expires_at: SaidAt = None) -> Key:
        return Key.from_json(await self._c._request("POST", "/v1/keys", json=_key_body(name, rpm, expires_at)))

    async def list(self) -> List[Key]:
        return [Key.from_json(k) for k in (await self._c._request("GET", "/v1/keys")).get("keys") or []]

    async def revoke(self, key_id: int) -> None:
        await self._c._request("DELETE", f"/v1/keys/{int(key_id)}")


class AsyncSkills:
    def __init__(self, client: AsyncGeniffy):
        self._c = client

    async def list(self, project: Optional[str] = None, *, limit: int = 50) -> List[Dict[str, Any]]:
        return list((await self._c._request("GET", "/v1/skills", params=_project_params(project, limit=limit))).get("skills") or [])

    async def match(self, error: str, *, command: Optional[str] = None, project: Optional[str] = None,
                    limit: int = 3) -> List[Dict[str, Any]]:
        return list((await self._c._request("POST", "/v1/skills/match",
                                            json=_match_body(error, command, project, limit))).get("skills") or [])

    async def check(self, skill_id: int, *, ok: bool, missing: Optional[List[str]] = None) -> Dict[str, Any]:
        return dict(await self._c._request("POST", f"/v1/skills/{int(skill_id)}/check",
                                           json={"ok": bool(ok), "missing": [str(m) for m in (missing or [])][:12]}))

    async def outcome(self, skill_id: int, *, helped: bool) -> Dict[str, Any]:
        return dict(await self._c._request("POST", f"/v1/skills/{int(skill_id)}/outcome", json={"helped": bool(helped)}))

    async def report(self, month: Optional[str] = None, *, project: Optional[str] = None) -> Dict[str, Any]:
        params = {k: v for k, v in {"month": month, "project": project}.items() if v}
        return dict(await self._c._request("GET", "/v1/skills/report", params=params))

    async def retired(self, project: Optional[str] = None, *, limit: int = 50) -> List[Dict[str, Any]]:
        return list((await self._c._request("GET", "/v1/skills/retired",
                                            params=_project_params(project, limit=limit))).get("skills") or [])

    async def retire(self, skill_id: int) -> Dict[str, Any]:
        return dict(await self._c._request("POST", f"/v1/skills/{int(skill_id)}/review", json={"action": "retire"}))

    async def restore(self, skill_id: int) -> Dict[str, Any]:
        return dict(await self._c._request("POST", f"/v1/skills/{int(skill_id)}/review", json={"action": "restore"}))


def _need_labels(labels: Optional[LabelFilter]) -> None:
    if not labels:
        raise ValueError("Name the labels whose sources to delete, such as {\"channel\": \"gmail\"}.")


# Each call deletes up to 100 sources (or files) and says whether there are more; this many calls is the most one
# delete_labelled() or files.delete_prefix() makes, so a filter that somehow keeps matching cannot loop for ever.
_LABELLED_CALLS = 1000


class Sources:
    def __init__(self, client: Geniffy):
        self._c = client

    def list(self, *, limit: int = 100, cursor: int = 0, labels: Optional[LabelFilter] = None) -> SourcePage:
        """What was added, newest first; with labels, only the sources carrying them."""
        params = {"limit": limit, "cursor": cursor, **_label_params(labels)}
        return SourcePage.from_json(self._c._request("GET", "/v1/sources", params=params))

    def delete_labelled(self, labels: LabelFilter, *, keep: Optional[Iterable[str]] = None) -> int:
        """Delete every source carrying these labels, and every memory learned only from them: the call when
        your user disconnects a data source whose things you added under its label. Returns how many.

        keep: the external_ids to leave, for the end of a sync that read everything: every other source with
        these labels, such as what is gone from the data source, is deleted."""
        _need_labels(labels)
        if keep is not None:
            kept, gone, cursor = _kept_ids(keep), [], 0
            while cursor is not None:                 # the whole list first: deleting moves the pages
                page = self.list(labels=labels, cursor=cursor)
                gone += [s.id for s in page.sources if s.external_id not in kept]
                cursor = page.next
            deleted = 0
            for source_id in gone:
                try:
                    self.delete(source_id)
                    deleted += 1
                except NotFoundError:                 # deleted meanwhile: gone either way
                    pass
            return deleted
        total = 0
        for _ in range(_LABELLED_CALLS):
            out = self._c._request("DELETE", "/v1/sources", params=_label_params(labels))
            total += int(out.get("sources_deleted") or 0)
            if not out.get("more"):
                break
        return total

    def get(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> Source:
        """A source, by its id or by the external_id you added it under (NotFoundError if none)."""
        _one_source(source_id, external_id)
        if external_id is None:
            return Source.from_json(self._c._request("GET", f"/v1/sources/{source_id}")["source"])
        found = self._c._request("GET", "/v1/sources", params={"external_id": str(external_id)}).get("sources") or []
        if not found:
            raise NotFoundError(_NO_EXTERNAL, status=404, code="not_found")
        return Source.from_json(found[0])

    def delete(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> None:
        """Delete a source and every memory learned only from it, by its id or by the external_id you
        added it under: the call for a record your app deleted."""
        _one_source(source_id, external_id)
        if external_id is None:
            self._c._request("DELETE", f"/v1/sources/{source_id}")
        else:
            self._c._request("DELETE", "/v1/sources", params={"external_id": str(external_id)})

    def text(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> str:
        """What a source said, word for word and whole, by its id or by your own external_id: a saved prompt, rule or
        document back as it went in, not the facts learned from it. A conversation comes turn by turn with who said
        each. Secrets are masked and a forgotten person is redacted, as in every other read."""
        _one_source(source_id, external_id)
        sid = source_id if external_id is None else self.get(external_id=external_id).id
        parts: List[str] = []
        offset: Optional[int] = 0
        while offset is not None:
            out = self._c._request("GET", f"/v1/sources/{sid}/text", params={"offset": offset, "limit": _TEXT_PAGE})
            parts.append(str(out.get("text") or ""))
            offset = out.get("next")
        return "".join(parts)

    def learn_again(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> Source:
        """Read a source again from the words it holds, for one read before the reader improved or one that failed.
        What only it taught is taken back and it is learned anew under the same id, so wait() on it as on a new source.
        It counts like any save. What you struck or forgot stays that way."""
        _one_source(source_id, external_id)
        sid = source_id if external_id is None else self.get(external_id=external_id).id
        return Source.from_json(self._c._request("POST", f"/v1/sources/{sid}/learn")["source"])

    def wait(self, source_id: str, *, timeout: float = 120.0, interval: float = 2.0) -> Source:
        """Wait until Geniffy has learned from a source (or could not), then return it. Geniffy holds the
        call open until the source is done, so this returns the moment it is, usually in one call."""
        deadline = time.monotonic() + timeout
        while True:
            asked = time.monotonic()
            src = Source.from_json(self._c._request("GET", f"/v1/sources/{source_id}",
                                                    params={"wait": _hold(self._c._http, deadline - asked)})["source"])
            now = time.monotonic()
            if src.done or now >= deadline:
                return src
            if now - asked < 1.0:       # answered at once rather than held: don't spin
                time.sleep(min(interval, deadline - now))


_TEXT_PAGE = 100_000      # the most characters one call returns


def _webhook_body(url: str, events: Union[str, Iterable[str], None], description: Optional[str]) -> Dict[str, Any]:
    body: Dict[str, Any] = {"url": url}
    if events is not None:
        body["events"] = [events] if isinstance(events, str) else list(events)
    if description:
        body["description"] = description
    return body


class Webhooks:
    """Addresses of yours that Geniffy tells the moment a source is learned or fails, so nothing has to wait on
    sources.wait(). They are your account's and tell about every space in it, so a key limited to one user can't make
    or see them, and in a team only an Admin can.

        hook = client.webhooks.create("https://example.com/geniffy")
        keep(hook.secret)                      # shown this once: every delivery is signed with it

    and where it arrives, before anything else: event = verify_webhook(body, signature_header, secret)."""

    def __init__(self, client: Geniffy):
        self._c = client

    def create(self, url: str, *, events: Union[str, Iterable[str], None] = None,
               description: Optional[str] = None) -> Webhook:
        """A new webhook: an https address on a public host. events: "source.learned", "source.failed", or both, the
        default. `.secret` is shown this once. An account has at most 5."""
        return Webhook.from_json(self._c._request("POST", "/v1/webhooks", json=_webhook_body(url, events, description)))

    def list(self) -> List[Webhook]:
        """Your webhooks, with how their deliveries go: delivered_at, failing_since, last_error, disabled_at."""
        return [Webhook.from_json(w) for w in self._c._request("GET", "/v1/webhooks").get("webhooks") or []]

    def delete(self, webhook_id: int) -> None:
        """Nothing more is sent to it, what was still waiting included."""
        self._c._request("DELETE", f"/v1/webhooks/{int(webhook_id)}")

    def test(self, webhook_id: int) -> Dict[str, Any]:
        """A ping, signed like every delivery and sent now: {"id", "delivered", "status", "error", "ms"}."""
        return self._c._request("POST", f"/v1/webhooks/{int(webhook_id)}/test")

    def deliveries(self, webhook_id: int, *, limit: int = 20) -> List[WebhookDelivery]:
        """Its latest deliveries, newest first, kept 30 days: each try, what the address answered, and when."""
        out = self._c._request("GET", f"/v1/webhooks/{int(webhook_id)}/deliveries", params={"limit": int(limit)})
        return [WebhookDelivery.from_json(d) for d in out.get("deliveries") or []]


class AsyncWebhooks:
    def __init__(self, client: AsyncGeniffy):
        self._c = client

    async def create(self, url: str, *, events: Union[str, Iterable[str], None] = None,
                     description: Optional[str] = None) -> Webhook:
        return Webhook.from_json(await self._c._request("POST", "/v1/webhooks",
                                                        json=_webhook_body(url, events, description)))

    async def list(self) -> List[Webhook]:
        return [Webhook.from_json(w) for w in (await self._c._request("GET", "/v1/webhooks")).get("webhooks") or []]

    async def delete(self, webhook_id: int) -> None:
        await self._c._request("DELETE", f"/v1/webhooks/{int(webhook_id)}")

    async def test(self, webhook_id: int) -> Dict[str, Any]:
        return await self._c._request("POST", f"/v1/webhooks/{int(webhook_id)}/test")

    async def deliveries(self, webhook_id: int, *, limit: int = 20) -> List[WebhookDelivery]:
        out = await self._c._request("GET", f"/v1/webhooks/{int(webhook_id)}/deliveries", params={"limit": int(limit)})
        return [WebhookDelivery.from_json(d) for d in out.get("deliveries") or []]


def _file_body(path: str, text: str, labels: Optional[Labels]) -> Dict[str, Any]:
    body: Dict[str, Any] = {"path": path, "text": text}
    if labels is not None:
        body["labels"] = dict(labels)
    return body


class Files:
    """Files kept exactly as they were written, each under a path such as /memories/notes.md: what an agent keeps
    for itself, like the notes Claude's memory tool writes (see geniffy.claude). Geniffy also learns from each file
    like a note, so context() and ask() recall what it says, and deleting it takes back what only it taught."""

    def __init__(self, client: Geniffy):
        self._c = client

    def put(self, path: str, text: str, *, labels: Optional[Labels] = None) -> FileInfo:
        """Create a file, or replace its text. The text is kept exactly as sent, whitespace and line endings
        included, and learned like a note titled by its path; a replace learns only what changed. An empty file
        is kept too, with nothing learned from it. labels: as on memories.add."""
        return FileInfo.from_json(self._c._request("PUT", "/v1/files", json=_file_body(path, text, labels)))

    def get(self, path: str) -> File:
        """A file and its exact text (NotFoundError if no file has that path)."""
        return File.from_json(self._c._request("GET", "/v1/files", params={"path": path}))

    def list(self, prefix: str = "/", *, limit: int = 100, cursor: int = 0) -> FilePage:
        """The files whose paths start with prefix, by path, without their text ("/" for all of them). Up to 200
        a page; .next is the cursor of the page after, None at the end."""
        params = {"prefix": prefix, "limit": limit, "cursor": cursor}
        return FilePage.from_json(self._c._request("GET", "/v1/files", params=params))

    def delete(self, path: str) -> None:
        """Delete a file, its text and what only it taught (NotFoundError if no file has that path)."""
        self._c._request("DELETE", "/v1/files", params={"path": path})

    def delete_prefix(self, prefix: str) -> int:
        """Delete every file whose path starts with prefix ("/memories/" for everything in that folder), with
        what only they taught. Returns how many."""
        total = 0
        for _ in range(_LABELLED_CALLS):
            out = self._c._request("DELETE", "/v1/files", params={"prefix": prefix})
            total += int(out.get("deleted") or 0)
            if not out.get("more"):
                break
        return total

    def move(self, from_path: str, to_path: str) -> int:
        """Move a file, or, when from_path is a folder, every file in it, keeping the text and what was learned.
        NotFoundError when there is nothing to move; BadRequestError with code "conflict" when a destination is
        already taken, and then nothing moves. Returns how many files moved."""
        out = self._c._request("POST", "/v1/files/move", json={"from": from_path, "to": to_path})
        return int(out.get("moved") or 0)


# ── asyncio ───────────────────────────────────────────────────────────────────
class AsyncGeniffy:
    """The same client for asyncio: every method is awaited."""

    def __init__(self, api_key: Optional[str] = None, *, base_url: Optional[str] = None, timeout: float = 60.0,
                 max_retries: int = 2, http_client: Optional[httpx.AsyncClient] = None,
                 space: Union[str, int, None] = None, integration: Optional[str] = None,
                 region: Optional[str] = None):
        _, url, headers = _settings(api_key, base_url, integration, region)
        self.max_retries = max(0, int(max_retries))
        self._http = http_client or httpx.AsyncClient(timeout=timeout, limits=_LIMITS)
        self.space_id = "" if space is None else _space_name(space, "space=")
        if self.space_id:
            headers = {**headers, "X-Geniffy-Space": self.space_id}
        self._url, self._headers = url, headers
        self._api_key, self._base_url, self._timeout, self._integration = api_key, base_url, timeout, integration
        self._region = region
        self.memories = AsyncMemories(self)
        self.sources = AsyncSources(self)
        self.files = AsyncFiles(self)
        self.keys = AsyncKeys(self)
        self.sections = AsyncSections(self)
        self.skills = AsyncSkills(self)
        self.webhooks = AsyncWebhooks(self)

    def space(self, space: Union[str, int]) -> "AsyncGeniffy":
        """The same client, pointed at one of YOUR users. Shares this client's connection pool. A blank
        space (or None) is refused rather than read as your own memory."""
        return AsyncGeniffy(self._api_key, base_url=self._base_url, timeout=self._timeout,
                            max_retries=self.max_retries, http_client=self._http, space=_space_name(space),
                            integration=self._integration, region=self._region)

    async def _request(self, method: str, path: str, **kw: Any) -> Dict[str, Any]:
        for attempt in range(self.max_retries + 1):
            response, error = None, None
            try:
                response = await self._http.request(method, self._url + path, headers=self._headers, **kw)
            except httpx.TransportError as e:
                error = e
            if attempt < self.max_retries and _retryable(method, response, error):
                await asyncio.sleep(_delay(attempt, response))
                continue
            if error is not None:
                raise APIConnectionError(_unreached(self._url, error, self._timeout)) from error
            assert response is not None
            body = _body(response)
            if response.status_code >= 400:
                raise from_response(response.status_code, body, response.headers.get("x-request-id"))
            return body
        raise AssertionError("unreachable")  # pragma: no cover

    async def ask(self, question: str, *, labels: Optional[LabelFilter] = None) -> Answer:
        return Answer.from_json(await self._request("POST", "/v1/ask", json=_with_labels({"question": question}, labels)))

    async def search(self, q: str, *, limit: int = 10, kind: Optional[Kind] = None,
                     labels: Optional[LabelFilter] = None) -> List[Memory]:
        out = await self._request("POST", "/v1/search", json=_search_body(q, limit, kind, labels))
        return [Memory.from_json(m) for m in out.get("memories") or []]

    # The async client lacked these until 5 Oct 2026, context() among them: the one call most apps want,
    # in the client most Python AI apps use (FastAPI, async agents). Each mirrors the sync method above.
    async def context(self, question: str, *, limit: int = 12, kind: Optional[Kind] = None,
                      with_sources: bool = True, labels: Optional[LabelFilter] = None) -> str:
        """The memories that bear on a question, written out for your prompt; never empty."""
        out = await self.context_full(question, limit=limit, kind=kind, with_sources=with_sources, labels=labels)
        return str(out["context"])

    async def search_full(self, q: str, *, limit: int = 10, kind: Optional[Kind] = None,
                          labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
        """The same search, with the lessons, episodes and open promises that bear on q (see Geniffy.search_full)."""
        out = await self._request("POST", "/v1/search", json=_search_body(q, limit, kind, labels))
        return _search_full(out)

    async def context_full(self, question: str, *, limit: int = 12, kind: Optional[Kind] = None,
                           with_sources: bool = True, labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
        """The same, with the memories behind it and whether anything was found."""
        return await self._request("POST", "/v1/context", json=_with_labels(
            {"question": question, "limit": limit, "kind": kind, "with_sources": with_sources}, labels))

    async def profile(self, subject: Optional[str] = None) -> Dict[str, Any]:
        """What stays true about someone, and what is going on with them now."""
        return await self._request("GET", "/v1/profile", params={"subject": subject} if subject else None)

    async def briefing(self, *, project: Optional[str] = None, cue: str = "", budget_chars: int = 6000) -> str:
        """What this moment needs, written out for your prompt (see Geniffy.briefing)."""
        out = await self.briefing_full(project=project, cue=cue, budget_chars=budget_chars)
        return str(out["briefing"])

    async def briefing_full(self, *, project: Optional[str] = None, cue: str = "",
                            budget_chars: int = 6000) -> Dict[str, Any]:
        return await self._request("POST", "/v1/briefing", json=_briefing_body(project, cue, budget_chars))

    async def now(self, project: Optional[str] = None) -> List[Dict[str, Any]]:
        return list((await self._request("GET", "/v1/now", params=_project_params(project))).get("now") or [])

    async def episodes(self, project: Optional[str] = None, *, limit: int = 20) -> List[Dict[str, Any]]:
        out = await self._request("GET", "/v1/episodes", params=_project_params(project, limit=limit))
        return list(out.get("episodes") or [])

    async def lessons(self, project: Optional[str] = None, *, limit: int = 50) -> List[Dict[str, Any]]:
        out = await self._request("GET", "/v1/lessons", params=_project_params(project, limit=limit))
        return list(out.get("lessons") or [])

    async def intentions(self, *, status: str = "open", limit: int = 50) -> List[Dict[str, Any]]:
        out = await self._request("GET", "/v1/intentions", params={"status": status, "limit": limit})
        return list(out.get("intentions") or [])

    async def set_intention(self, intention_id: int, status: str = "done") -> Dict[str, Any]:
        out = await self._request("POST", f"/v1/intentions/{int(intention_id)}", json={"status": status})
        return dict(out["intention"])

    async def memory_health(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/memory-health")

    async def brief(self, subject: Optional[str] = None, *, limit: int = 60,
                    labels: Optional[LabelFilter] = None) -> Dict[str, Any]:
        """What to read before dealing with someone."""
        return await self._request("GET", "/v1/brief", params=_brief_params(subject, limit, labels))

    async def graph(self, *, history: bool = False) -> Dict[str, Any]:
        """Who and what the memory holds, and how they connect (see Geniffy.graph)."""
        return await self._request("GET", "/v1/graph", params=_graph_params(history))

    async def resolve_duplicate(self, duplicate_id: int, *, same: bool) -> Dict[str, Any]:
        """Decide one of graph()'s possible_duplicates (see Geniffy.resolve_duplicate)."""
        return await self._request("POST", f"/v1/graph/duplicates/{int(duplicate_id)}", json={"same": bool(same)})

    async def undo_merge(self, merge_id: int) -> Dict[str, Any]:
        """The two records apart again, each with its own memories and lines."""
        return await self._request("POST", f"/v1/graph/merges/{int(merge_id)}/undo")

    async def changes(self, *, since: int = 0, limit: int = 50) -> Dict[str, Any]:
        """What changed after a cursor, oldest first (see Geniffy.changes)."""
        return await self._request("GET", "/v1/changes", params=_changes_params(since, limit))

    async def timezone(self) -> Dict[str, Any]:
        """Where this user is, as set_timezone left it."""
        return await self._request("GET", "/v1/timezone")

    async def set_timezone(self, timezone: Optional[str] = None, *, date_order: Optional[str] = None) -> Dict[str, Any]:
        """Set where this user is, once, so their dates read right (see Geniffy.set_timezone)."""
        return await self._request("PUT", "/v1/timezone", json=_timezone_body(timezone, date_order))

    async def export(self) -> Dict[str, Any]:
        """Everything held, as the user's own copy: the memories, sources and files, and the stories, lessons and
        promises read from them, each with every source it names, and where things stand (see Geniffy.export)."""
        return await self._request("GET", "/v1/export")

    async def me(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/me")

    async def usage(self) -> Dict[str, Any]:
        """This month's use, for the whole account, as Geniffy.usage() returns it."""
        return await self._request("GET", "/v1/usage")

    def session(self, session_id: str, *, title: Optional[str] = None, labels: Optional[Labels] = None,
                timezone: Optional[str] = None) -> "AsyncSession":
        """An agent's or a chat's session, saved as it goes, as Geniffy.session() does it."""
        return AsyncSession(self, session_id, title, labels, timezone)

    def wrap(self, client: Any, *, session: Optional[str] = None, project: Optional[str] = None, remember: bool = True,
             briefing: bool = True, budget_chars: int = 6000, instructions: Optional[str] = None,
             on_error: Optional[Any] = None, own_memory: bool = False) -> Any:
        """A model client that remembers, in one line: AsyncAnthropic or AsyncOpenAI (see Geniffy.wrap)."""
        from ._wrap import wrap
        return wrap(self, client, session=session, project=project, remember=remember, briefing=briefing,
                    budget_chars=budget_chars, instructions=instructions, on_error=on_error, own_memory=own_memory)

    async def person(self) -> Dict[str, Any]:
        """Who this user is, as set_person() left it: {"space", "name", "about", "timezone", "date_order"}."""
        return await self._request("GET", _person_path(self.space_id, "person()"))

    async def set_person(self, name: Optional[str] = None, *, about: Optional[str] = None) -> Dict[str, Any]:
        """Say who this user is: what is said about them by name is then theirs and kept (see Geniffy.set_person)."""
        return await self._request("PATCH", _person_path(self.space_id, "set_person()"), json=_person_body(name, about))

    async def spaces(self) -> List[Dict[str, Any]]:
        """Which of your users have memory, busiest first."""
        return list((await self._request("GET", "/v1/spaces")).get("spaces") or [])

    async def forget_space(self, space: Union[str, int]) -> Dict[str, Any]:
        """Everything one of your users ever said, gone. It cannot be undone."""
        return await self._request("DELETE", f"/v1/spaces/{quote(_space_name(space, 'forget_space()'), safe='')}")

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncGeniffy":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()


class AsyncMemories:
    def __init__(self, client: AsyncGeniffy):
        self._c = client

    async def add(self, text: Optional[str] = None, *, url: Optional[str] = None,
                  messages: Optional[List[Dict[str, Any]]] = None, title: Optional[str] = None,
                  said_at: SaidAt = None, external_id: Optional[str] = None,
                  labels: Optional[Labels] = None, session: Optional[str] = None,
                  timezone: Optional[str] = None) -> Source:
        body = _add_body(text, url, messages, title, said_at, external_id, labels, session, timezone)
        out = await self._c._request("POST", "/v1/memories", json=body)
        return Source.from_json(out["source"])

    async def add_many(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        return await self._c._request("POST", "/v1/memories/batch", json={"items": list(items)})

    async def correct(self, memory_id: int, text: str) -> Dict[str, Any]:
        return await self._c._request("PATCH", f"/v1/memories/{int(memory_id)}", json={"text": text})

    async def add_file(self, file: FileInput, *, filename: Optional[str] = None, title: Optional[str] = None,
                       external_id: Optional[str] = None, labels: Optional[Labels] = None) -> Source:
        files, data = _multipart(file, filename, title, external_id, labels)
        return Source.from_json((await self._c._request("POST", "/v1/memories/file", files=files, data=data))["source"])

    async def list(self, *, kind: Optional[Kind] = None, limit: int = 50, cursor: int = 0,
                   labels: Optional[LabelFilter] = None) -> MemoryPage:
        return MemoryPage.from_json(await self._c._request("GET", "/v1/memories",
                                                           params=_page_params(kind, limit, cursor, labels)))

    async def iter(self, *, kind: Optional[Kind] = None, page_size: int = 100,
                   labels: Optional[LabelFilter] = None) -> AsyncIterator[Memory]:
        cursor: Optional[int] = 0
        while cursor is not None:
            page = await self.list(kind=kind, limit=page_size, cursor=cursor, labels=labels)
            for m in page.memories:
                yield m
            cursor = page.next

    async def get(self, memory_id: int) -> MemoryDetail:
        return MemoryDetail.from_json(await self._c._request("GET", f"/v1/memories/{int(memory_id)}"))

    async def delete(self, memory_id: int) -> None:
        await self._c._request("DELETE", f"/v1/memories/{int(memory_id)}")


class AsyncSources:
    def __init__(self, client: AsyncGeniffy):
        self._c = client

    async def list(self, *, limit: int = 100, cursor: int = 0, labels: Optional[LabelFilter] = None) -> SourcePage:
        params = {"limit": limit, "cursor": cursor, **_label_params(labels)}
        return SourcePage.from_json(await self._c._request("GET", "/v1/sources", params=params))

    async def delete_labelled(self, labels: LabelFilter, *, keep: Optional[Iterable[str]] = None) -> int:
        _need_labels(labels)
        if keep is not None:
            kept, gone, cursor = _kept_ids(keep), [], 0
            while cursor is not None:
                page = await self.list(labels=labels, cursor=cursor)
                gone += [s.id for s in page.sources if s.external_id not in kept]
                cursor = page.next
            deleted = 0
            for source_id in gone:
                try:
                    await self.delete(source_id)
                    deleted += 1
                except NotFoundError:
                    pass
            return deleted
        total = 0
        for _ in range(_LABELLED_CALLS):
            out = await self._c._request("DELETE", "/v1/sources", params=_label_params(labels))
            total += int(out.get("sources_deleted") or 0)
            if not out.get("more"):
                break
        return total

    async def get(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> Source:
        _one_source(source_id, external_id)
        if external_id is None:
            return Source.from_json((await self._c._request("GET", f"/v1/sources/{source_id}"))["source"])
        found = (await self._c._request("GET", "/v1/sources", params={"external_id": str(external_id)})).get("sources") or []
        if not found:
            raise NotFoundError(_NO_EXTERNAL, status=404, code="not_found")
        return Source.from_json(found[0])

    async def delete(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> None:
        _one_source(source_id, external_id)
        if external_id is None:
            await self._c._request("DELETE", f"/v1/sources/{source_id}")
        else:
            await self._c._request("DELETE", "/v1/sources", params={"external_id": str(external_id)})

    async def text(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> str:
        _one_source(source_id, external_id)
        sid = source_id if external_id is None else (await self.get(external_id=external_id)).id
        parts: List[str] = []
        offset: Optional[int] = 0
        while offset is not None:
            out = await self._c._request("GET", f"/v1/sources/{sid}/text", params={"offset": offset, "limit": _TEXT_PAGE})
            parts.append(str(out.get("text") or ""))
            offset = out.get("next")
        return "".join(parts)

    async def learn_again(self, source_id: Optional[str] = None, *, external_id: Optional[str] = None) -> Source:
        _one_source(source_id, external_id)
        sid = source_id if external_id is None else (await self.get(external_id=external_id)).id
        return Source.from_json((await self._c._request("POST", f"/v1/sources/{sid}/learn"))["source"])

    async def wait(self, source_id: str, *, timeout: float = 120.0, interval: float = 2.0) -> Source:
        deadline = time.monotonic() + timeout
        while True:
            asked = time.monotonic()
            src = Source.from_json((await self._c._request("GET", f"/v1/sources/{source_id}",
                                                           params={"wait": _hold(self._c._http, deadline - asked)}))["source"])
            now = time.monotonic()
            if src.done or now >= deadline:
                return src
            if now - asked < 1.0:
                await asyncio.sleep(min(interval, deadline - now))


class AsyncFiles:
    def __init__(self, client: AsyncGeniffy):
        self._c = client

    async def put(self, path: str, text: str, *, labels: Optional[Labels] = None) -> FileInfo:
        return FileInfo.from_json(await self._c._request("PUT", "/v1/files", json=_file_body(path, text, labels)))

    async def get(self, path: str) -> File:
        return File.from_json(await self._c._request("GET", "/v1/files", params={"path": path}))

    async def list(self, prefix: str = "/", *, limit: int = 100, cursor: int = 0) -> FilePage:
        params = {"prefix": prefix, "limit": limit, "cursor": cursor}
        return FilePage.from_json(await self._c._request("GET", "/v1/files", params=params))

    async def delete(self, path: str) -> None:
        await self._c._request("DELETE", "/v1/files", params={"path": path})

    async def delete_prefix(self, prefix: str) -> int:
        total = 0
        for _ in range(_LABELLED_CALLS):
            out = await self._c._request("DELETE", "/v1/files", params={"prefix": prefix})
            total += int(out.get("deleted") or 0)
            if not out.get("more"):
                break
        return total

    async def move(self, from_path: str, to_path: str) -> int:
        out = await self._c._request("POST", "/v1/files/move", json={"from": from_path, "to": to_path})
        return int(out.get("moved") or 0)


# ── sessions saved as they go ─────────────────────────────────────────────────────────────────────────────
_SESSION_CALL = 500   # the most messages one call takes


def _message_key(message: Dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps(message, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _unsent(messages: List[Dict[str, Any]], last: Optional[str], at: int = 0) -> List[Dict[str, Any]]:
    """The messages after the last one already sent. A conversation that only grew still has it where it was sent
    from (at, the count of messages up to it), so a message said again later ("Okay.") is never taken for it and
    the turns before it lost. When it has moved (the conversation was rewritten or compacted), its latest copy; when
    it is no longer there, all of them: saving a turn twice is better than losing what changed."""
    if last is not None:
        if 0 < at <= len(messages) and _message_key(messages[at - 1]) == last:
            return messages[at:]
        for i in range(len(messages) - 1, -1, -1):
            if _message_key(messages[i]) == last:
                return messages[i + 1:]
    return messages


class Session:
    """An agent's or a chat's session, saved as it goes into one memory for the whole session. Hand save() the
    whole conversation after each turn: only the messages after the last one it sent go to Geniffy, at most 500 a
    call, so a session of any length is never sent twice. Made by client.session(id)."""

    def __init__(self, client: Geniffy, session_id: str, title: Optional[str] = None,
                 labels: Optional[Labels] = None, timezone: Optional[str] = None):
        self._c, self.id, self.title, self.labels, self.timezone = client, str(session_id), title, labels, timezone
        self._last: Optional[str] = None
        self._at = 0   # where the last message sent was: how many messages, up to and including it

    def save(self, messages: Iterable[Dict[str, Any]]) -> Optional[Source]:
        """Sends what is new; returns the session's source, or None when nothing was new."""
        whole = list(messages)
        new, src = _unsent(whole, self._last, self._at), None
        start = len(whole) - len(new)
        for i in range(0, len(new), _SESSION_CALL):
            part = new[i:i + _SESSION_CALL]
            src = self._c.memories.add(messages=part, session=self.id, title=self.title, labels=self.labels,
                                       timezone=self.timezone)
            self._last, self._at = _message_key(part[-1]), start + i + len(part)
        return src


class AsyncSession:
    """Session, for AsyncGeniffy. Made by client.session(id)."""

    def __init__(self, client: AsyncGeniffy, session_id: str, title: Optional[str] = None,
                 labels: Optional[Labels] = None, timezone: Optional[str] = None):
        self._c, self.id, self.title, self.labels, self.timezone = client, str(session_id), title, labels, timezone
        self._last: Optional[str] = None
        self._at = 0

    async def save(self, messages: Iterable[Dict[str, Any]]) -> Optional[Source]:
        whole = list(messages)
        new, src = _unsent(whole, self._last, self._at), None
        start = len(whole) - len(new)
        for i in range(0, len(new), _SESSION_CALL):
            part = new[i:i + _SESSION_CALL]
            src = await self._c.memories.add(messages=part, session=self.id, title=self.title, labels=self.labels,
                                             timezone=self.timezone)
            self._last, self._at = _message_key(part[-1]), start + i + len(part)
        return src
