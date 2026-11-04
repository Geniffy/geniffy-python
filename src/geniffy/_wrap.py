"""mem.wrap(client): a model client that remembers, in one line.

    claude = client.space(user.id).wrap(Anthropic(), session=chat.id)
    reply = claude.messages.create(model=..., max_tokens=1024, messages=messages)

Before each reply the user's briefing goes in the system prompt, after the app's own. After the final answer the run
is saved, tool calls included, into one memory for the conversation. Nothing here imports a model's SDK: a client is
told apart by what it has, and what it returns is handled as objects or as dicts alike. Three calls carry memory:
Anthropic's messages.create and messages.stream, OpenAI's chat.completions.create and responses.create. The two
OpenAI stream() helpers are refused, because passing them through would quietly leave memory out; everything else
on the client goes straight through.

A failed read or save never fails the reply: the model is called without memory, and on_error hears about it.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("geniffy")

DEFAULT_INSTRUCTIONS = ("What follows is this user's memory: what this app knows from before, each line with its date. "
                        "Use it when it helps and don't recite it. If it doesn't cover something, say so instead of "
                        "guessing.")
# Without this a model tells the user it can't remember anything, in the very turn that is being saved.
SAVED_AS_IT_GOES = (" This conversation is saved to that memory as it goes, so what the user tells you here will be "
                    "there next time. Never tell them you can't remember things.")
# A briefing with nothing in it still says so: a model reads an empty memory as permission to invent.
NOTHING_YET = "Nothing is remembered about this user yet."

_PER_CALL = 500           # the most messages Geniffy takes in one call
# What Geniffy keeps of a message, so nothing larger is sent: a turn's words, a tool call's input and a tool's output.
_TURN_CHARS = 50_000
_CALL_CHARS = 2_000
_RESULT_CHARS = 4_000
# A run with tools calls the model once per step with the same question, so Geniffy is asked once. Kept for a few
# seconds and a few hundred questions, so a client wrapped once for a whole app neither grows nor goes stale.
_KEEP_SECONDS = 30.0
_MOST_HELD = 256


def _get(thing: Any, name: str, default: Any = None) -> Any:
    """A field, whether the SDK handed an object or the app handed a dict."""
    if isinstance(thing, dict):
        return thing.get(name, default)
    return getattr(thing, name, default)


_TEXT_TYPES = ("text", "input_text", "output_text")


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(str(_get(p, "text")) for p in content
                         if _get(p, "type") in _TEXT_TYPES and _get(p, "text"))
    return ""


def _clip(text: Any, most: int) -> str:
    return str(text if text is not None else "").strip()[:most]


def _call(name: Any, args: Any, call_id: Any) -> Dict[str, Any]:
    if isinstance(args, str):
        try:                      # OpenAI hands a call's input as JSON text
            args = json.loads(args)
        except ValueError:
            pass
    shown = args if isinstance(args, str) else json.dumps(args if args is not None else {}, default=str)
    out: Dict[str, Any] = {"name": str(name or "tool")[:200],
                           "args": (args if args is not None else {}) if len(shown) <= _CALL_CHARS else shown[:_CALL_CHARS]}
    if call_id:
        out["id"] = str(call_id)[:200]
    return out


def _tool_result(content: Any, call_id: Any, name: Any = None) -> Dict[str, Any]:
    if not isinstance(content, str):
        content = _text_of(content) or json.dumps(content, default=str)
    out: Dict[str, Any] = {"role": "tool", "content": _clip(content, _RESULT_CHARS)}
    if name:
        out["name"] = str(name)[:200]
    if call_id:
        out["tool_call_id"] = str(call_id)[:200]
    return out


def _turn(said: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The run being answered: from just after the last answer before the user's last words, so the history an app
    sends with every call is not saved again, and two messages sent at once are both in it."""
    user = next((i for i in range(len(said) - 1, -1, -1) if said[i]["role"] == "user"), -1)
    start = next((i + 1 for i in range(user - 1, -1, -1) if said[i]["role"] == "assistant"), 0)
    return said[start:]


def _title(said: List[Dict[str, Any]]) -> Optional[str]:
    first = next((m for m in said if m["role"] == "user" and str(m.get("content") or "").strip()), None)
    if first is None:
        return None
    words = " ".join(str(first["content"]).split())
    return words if len(words) <= 80 else words[:80].rsplit(" ", 1)[0] + "..."


def _last_user(said: List[Dict[str, Any]]) -> str:
    return next((str(m["content"]) for m in reversed(said) if m["role"] == "user" and m.get("content")), "")


class _Reply:
    """A reply as far as it matters here: its words, and whether it is the final answer rather than a step that only
    called tools."""

    def __init__(self) -> None:
        self.text, self.final = "", False


# ── each API's shapes: what was said, where the memory goes, what came back ──────────────────────────────────────
class _Anthropic:
    @staticmethod
    def said(kw: Dict[str, Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for m in kw.get("messages") or []:
            role, content = _get(m, "role"), _get(m, "content")
            blocks = content if isinstance(content, (list, tuple)) else None
            if role == "user":
                for b in blocks or []:     # what a tool returned arrives in a user message
                    if _get(b, "type") == "tool_result":
                        out.append(_tool_result(_get(b, "content") or "", _get(b, "tool_use_id")))
                text = _clip(_text_of(content), _TURN_CHARS)
                if text:
                    out.append({"role": "user", "content": text})
            elif role == "assistant":
                turn: Dict[str, Any] = {"role": "assistant", "content": _clip(_text_of(content), _TURN_CHARS)}
                calls = [_call(_get(b, "name"), _get(b, "input"), _get(b, "id")) for b in blocks or []
                         if _get(b, "type") == "tool_use"]
                if calls:
                    turn["tool_calls"] = calls[:100]
                out.append(turn)
        return out

    @staticmethod
    def with_memory(kw: Dict[str, Any], block: str) -> Dict[str, Any]:
        system = kw.get("system")
        if isinstance(system, (list, tuple)):     # after the app's blocks, so a cached prefix stays cached
            return {**kw, "system": [*system, {"type": "text", "text": block}]}
        return {**kw, "system": f"{system}\n\n{block}" if isinstance(system, str) and system else block}

    @staticmethod
    def reply(response: Any) -> _Reply:
        out = _Reply()
        out.text = _text_of(_get(response, "content"))
        out.final = _get(response, "stop_reason") in ("end_turn", "stop_sequence", "max_tokens")
        return out

    @staticmethod
    def collect(reply: _Reply, event: Any) -> None:
        kind = _get(event, "type")
        if kind == "content_block_delta":
            delta = _get(event, "delta")
            if _get(delta, "type") == "text_delta":
                reply.text += str(_get(delta, "text") or "")
        elif kind == "message_delta":
            reply.final = _get(_get(event, "delta"), "stop_reason") in ("end_turn", "stop_sequence", "max_tokens")


class _OpenAIChat:
    @staticmethod
    def said(kw: Dict[str, Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for m in kw.get("messages") or []:
            role, content = _get(m, "role"), _get(m, "content")
            if role == "user":
                text = _clip(_text_of(content), _TURN_CHARS)
                if text:
                    out.append({"role": "user", "content": text})
            elif role == "assistant":
                turn: Dict[str, Any] = {"role": "assistant", "content": _clip(_text_of(content), _TURN_CHARS)}
                calls = [_call(_get(_get(c, "function"), "name"), _get(_get(c, "function"), "arguments"), _get(c, "id"))
                         for c in _get(m, "tool_calls") or []]
                if calls:
                    turn["tool_calls"] = calls[:100]
                out.append(turn)
            elif role == "tool":
                out.append(_tool_result(content or "", _get(m, "tool_call_id"), _get(m, "name")))
        return out

    @staticmethod
    def with_memory(kw: Dict[str, Any], block: str) -> Dict[str, Any]:
        messages = list(kw.get("messages") or [])
        at = 0
        while at < len(messages) and _get(messages[at], "role") in ("system", "developer"):
            at += 1                   # after the app's own instructions
        messages.insert(at, {"role": "system", "content": block})
        return {**kw, "messages": messages}

    @staticmethod
    def reply(response: Any) -> _Reply:
        out = _Reply()
        choices = _get(response, "choices") or []
        if choices:
            out.text = _text_of(_get(_get(choices[0], "message"), "content"))
            out.final = _get(choices[0], "finish_reason") in ("stop", "length")
        return out

    @staticmethod
    def collect(reply: _Reply, chunk: Any) -> None:
        choices = _get(chunk, "choices") or []
        if choices:
            reply.text += str(_get(_get(choices[0], "delta"), "content") or "")
            finish = _get(choices[0], "finish_reason")
            if finish:
                reply.final = finish in ("stop", "length")


class _OpenAIResponses:
    @staticmethod
    def said(kw: Dict[str, Any]) -> List[Dict[str, Any]]:
        given = kw.get("input")
        if isinstance(given, str):
            return [{"role": "user", "content": _clip(given, _TURN_CHARS)}] if given.strip() else []
        out: List[Dict[str, Any]] = []
        for item in given or []:
            kind, role = _get(item, "type"), _get(item, "role")
            if kind == "function_call":
                out.append({"role": "assistant", "content": "",
                            "tool_calls": [_call(_get(item, "name"), _get(item, "arguments"), _get(item, "call_id"))]})
            elif kind == "function_call_output":
                out.append(_tool_result(_get(item, "output") or "", _get(item, "call_id")))
            elif role in ("user", "assistant"):
                text = _clip(_text_of(_get(item, "content")), _TURN_CHARS)
                if text:
                    out.append({"role": role, "content": text})
        return out

    @staticmethod
    def with_memory(kw: Dict[str, Any], block: str) -> Dict[str, Any]:
        own = kw.get("instructions")
        return {**kw, "instructions": f"{own}\n\n{block}" if isinstance(own, str) and own else block}

    @staticmethod
    def _from(reply: _Reply, response: Any) -> None:
        kinds = [_get(item, "type") for item in _get(response, "output") or []]
        reply.final = _get(response, "status") == "completed" and "function_call" not in kinds

    @classmethod
    def reply(cls, response: Any) -> _Reply:
        out = _Reply()
        out.text = str(_get(response, "output_text") or "") or "\n".join(
            _text_of(_get(item, "content")) for item in _get(response, "output") or []
            if _get(item, "type") == "message")
        cls._from(out, response)
        return out

    @classmethod
    def collect(cls, reply: _Reply, event: Any) -> None:
        kind = _get(event, "type")
        if kind == "response.output_text.delta":
            reply.text += str(_get(event, "delta") or "")
        elif kind == "response.completed":
            cls._from(reply, _get(event, "response"))


# ── what the wrapper does around a call ──────────────────────────────────────────────────────────────────────────
class _Memory:
    """The reading and saving, without any I/O of its own in the shared parts, so the blocking and the asyncio clients
    make the same decisions."""

    def __init__(self, mem: Any, session: Optional[str], project: Optional[str], remember: bool, briefing: bool,
                 budget_chars: int, instructions: Optional[str], on_error: Optional[Callable[[Exception], None]]):
        self.mem, self.session, self.project = mem, session, project
        self.remember, self.briefing, self.budget_chars = remember, briefing, int(budget_chars)
        said = DEFAULT_INSTRUCTIONS + (SAVED_AS_IT_GOES if remember else "")
        self.instructions = said if instructions is None else instructions
        self.on_error = on_error or (lambda error: log.warning("geniffy: %s", error))
        self._held: Dict[str, Tuple[float, str]] = {}

    def _heard(self, error: Exception) -> None:
        try:
            self.on_error(error)
        except Exception:         # a broken handler must not take the reply down either
            log.exception("geniffy: on_error failed")

    def held(self, cue: str) -> Optional[str]:
        got = self._held.get(cue)
        if got is None:
            return None
        if time.monotonic() - got[0] >= _KEEP_SECONDS:
            del self._held[cue]
            return None
        return got[1]

    def hold(self, cue: str, text: str) -> None:
        self._held[cue] = (time.monotonic(), text)
        while len(self._held) > _MOST_HELD:
            del self._held[next(iter(self._held))]

    def block(self, context: str) -> str:
        words = f"{self.instructions}\n\n" if self.instructions else ""
        return f"{words}<memory>\n{context}\n</memory>"

    def saving(self, shape: Any, kw: Dict[str, Any], reply: _Reply) -> Optional[List[Dict[str, Any]]]:
        """What to save for this run, or None: nothing on a step that only called tools, or with nothing to say."""
        if not self.remember or not reply.final or not reply.text.strip():
            return None
        said = [m for m in _turn(shape.said(kw)) if m.get("content") or m.get("tool_calls") or m["role"] == "tool"]
        if not any(m["role"] == "user" for m in said):
            return None
        return [*said, {"role": "assistant", "content": _clip(reply.text, _TURN_CHARS)}]

    def parts(self, said: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        name = self.session or f"run-{uuid.uuid4().hex}"
        labels = {"project": self.project} if self.project else None
        title = _title(said)
        return [{"messages": said[i:i + _PER_CALL], "session": name, "title": title, "labels": labels}
                for i in range(0, len(said), _PER_CALL)]


class _Blocking(_Memory):
    def read(self, cue: str) -> Optional[str]:
        if not self.briefing:
            return None
        got = self.held(cue)
        if got is not None:
            return got
        try:
            text = self.mem.briefing(project=self.project, cue=cue, budget_chars=self.budget_chars) or NOTHING_YET
        except Exception as error:
            self._heard(error)
            return None
        self.hold(cue, text)
        return text

    def save(self, shape: Any, kw: Dict[str, Any], reply: _Reply) -> None:
        said = self.saving(shape, kw, reply)
        if said is None:
            return
        try:
            for part in self.parts(said):
                self.mem.memories.add(**part)
        except Exception as error:
            self._heard(error)

    def prepared(self, shape: Any, kw: Dict[str, Any]) -> Dict[str, Any]:
        context = self.read(_last_user(shape.said(kw)))
        return shape.with_memory(kw, self.block(context)) if context else kw


class _Asyncio(_Memory):
    async def read(self, cue: str) -> Optional[str]:
        if not self.briefing:
            return None
        got = self.held(cue)
        if got is not None:
            return got
        try:
            text = await self.mem.briefing(project=self.project, cue=cue, budget_chars=self.budget_chars) or NOTHING_YET
        except Exception as error:
            self._heard(error)
            return None
        self.hold(cue, text)
        return text

    async def save(self, shape: Any, kw: Dict[str, Any], reply: _Reply) -> None:
        said = self.saving(shape, kw, reply)
        if said is None:
            return
        try:
            for part in self.parts(said):
                await self.mem.memories.add(**part)
        except Exception as error:
            self._heard(error)

    async def prepared(self, shape: Any, kw: Dict[str, Any]) -> Dict[str, Any]:
        context = await self.read(_last_user(shape.said(kw)))
        return shape.with_memory(kw, self.block(context)) if context else kw


# ── streams: what the caller reads is what the model sent, and the end of it is the save ─────────────────────────
class _Stream:
    """The model's stream, passed on as it comes. Everything else (close, response, the with-block) is the stream's."""

    def __init__(self, stream: Any, memory: _Blocking, shape: Any, kw: Dict[str, Any]):
        self._stream, self._memory, self._shape, self._kw, self._reply, self._saved = stream, memory, shape, kw, _Reply(), False

    def __iter__(self) -> "_Stream":
        return self

    def __next__(self) -> Any:
        try:
            event = next(self._stream)
        except StopIteration:
            if not self._saved:
                self._saved = True
                self._memory.save(self._shape, self._kw, self._reply)
            raise
        self._shape.collect(self._reply, event)
        return event

    def __enter__(self) -> "_Stream":
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._stream.__exit__(*exc) if hasattr(self._stream, "__exit__") else None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


class _AsyncStream:
    def __init__(self, stream: Any, memory: _Asyncio, shape: Any, kw: Dict[str, Any]):
        self._stream, self._memory, self._shape, self._kw, self._reply, self._saved = stream, memory, shape, kw, _Reply(), False

    def __aiter__(self) -> "_AsyncStream":
        return self

    async def __anext__(self) -> Any:
        try:
            event = await self._stream.__anext__()
        except StopAsyncIteration:
            if not self._saved:
                self._saved = True
                await self._memory.save(self._shape, self._kw, self._reply)
            raise
        self._shape.collect(self._reply, event)
        return event

    async def __aenter__(self) -> "_AsyncStream":
        return self

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._stream.__aexit__(*exc) if hasattr(self._stream, "__aexit__") else None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _snapshot(stream: Any) -> _Reply:
    """The reply Anthropic's stream() helper built as it went, when it was read to the end."""
    try:
        return _Anthropic.reply(stream.current_message_snapshot)
    except Exception:             # left before the first event: no message yet
        return _Reply()


class _StreamManager:
    """Anthropic's messages.stream(...): a with-block that hands out the SDK's own stream. Its text_stream and
    get_final_message() work as they did, and leaving the block saves what was read to the end."""

    def __init__(self, messages: Any, memory: _Blocking, args: Tuple[Any, ...], kw: Dict[str, Any]):
        self._messages, self._memory, self._args, self._kw = messages, memory, args, kw
        self._manager: Any = None
        self._stream: Any = None

    def __enter__(self) -> Any:
        self._manager = self._messages.stream(*self._args, **self._memory.prepared(_Anthropic, self._kw))
        self._stream = self._manager.__enter__()
        return self._stream

    def __exit__(self, *exc: Any) -> Any:
        out = self._manager.__exit__(*exc)
        self._memory.save(_Anthropic, self._kw, _snapshot(self._stream))
        return out


class _AsyncStreamManager:
    def __init__(self, messages: Any, memory: _Asyncio, args: Tuple[Any, ...], kw: Dict[str, Any]):
        self._messages, self._memory, self._args, self._kw = messages, memory, args, kw
        self._manager: Any = None
        self._stream: Any = None

    async def __aenter__(self) -> Any:
        self._manager = self._messages.stream(*self._args, **await self._memory.prepared(_Anthropic, self._kw))
        self._stream = await self._manager.__aenter__()
        return self._stream

    async def __aexit__(self, *exc: Any) -> Any:
        out = await self._manager.__aexit__(*exc)
        await self._memory.save(_Anthropic, self._kw, _snapshot(self._stream))
        return out


# ── the client, with memory on the calls that carry it ───────────────────────────────────────────────────────────
class _Door:
    """One API on the client: messages, chat.completions or responses. Anything but create (and Anthropic's stream)
    is the client's own."""

    def __init__(self, real: Any, shape: Any, memory: Any, is_async: bool):
        self._real, self._shape, self._memory, self._async = real, shape, memory, is_async

    def create(self, *args: Any, **kw: Any) -> Any:
        return self._create_async(args, kw) if self._async else self._create(args, kw)

    def _create(self, args: Tuple[Any, ...], kw: Dict[str, Any]) -> Any:
        response = self._real.create(*args, **self._memory.prepared(self._shape, kw))
        if kw.get("stream") is True:
            return _Stream(response, self._memory, self._shape, kw)
        self._memory.save(self._shape, kw, self._shape.reply(response))
        return response

    async def _create_async(self, args: Tuple[Any, ...], kw: Dict[str, Any]) -> Any:
        response = await self._real.create(*args, **await self._memory.prepared(self._shape, kw))
        if kw.get("stream") is True:
            return _AsyncStream(response, self._memory, self._shape, kw)
        await self._memory.save(self._shape, kw, self._shape.reply(response))
        return response

    def stream(self, *args: Any, **kw: Any) -> Any:
        if self._shape is not _Anthropic:
            raise TypeError("A wrapped OpenAI client remembers through create(stream=True). Its stream() helper would "
                            "leave memory out, so it is refused rather than passed through.")
        kind = _AsyncStreamManager if self._async else _StreamManager
        return kind(self._real, self._memory, args, kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _Chat:
    def __init__(self, real: Any, memory: Any, is_async: bool):
        self._real, self._memory, self._async = real, memory, is_async

    @property
    def completions(self) -> _Door:
        return _Door(self._real.completions, _OpenAIChat, self._memory, self._async)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class Wrapped:
    """A model client with memory on messages, chat.completions and responses. The rest is the client's own."""

    def __init__(self, client: Any, memory: Any, is_async: bool):
        self._client, self._memory, self._async = client, memory, is_async

    @property
    def messages(self) -> Any:
        return _Door(self._client.messages, _Anthropic, self._memory, self._async)

    @property
    def chat(self) -> Any:
        return _Chat(self._client.chat, self._memory, self._async)

    @property
    def responses(self) -> Any:
        return _Door(self._client.responses, _OpenAIResponses, self._memory, self._async)

    def with_options(self, *args: Any, **kw: Any) -> "Wrapped":
        return Wrapped(self._client.with_options(*args, **kw), self._memory, self._async)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


NO_SPACE = ("wrap() needs a user: client.space(user_id).wrap(...). A client with no space reads your own memory, so every "
            "user of your app would land in it. For your own memory, pass own_memory=True.")
NOT_A_MODEL = "wrap() takes an Anthropic or OpenAI client, one that has messages, or chat and responses."


def wrap(mem: Any, client: Any, *, session: Optional[str], project: Optional[str], remember: bool, briefing: bool,
         budget_chars: int, instructions: Optional[str], on_error: Optional[Callable[[Exception], None]],
         own_memory: bool) -> Wrapped:
    if not getattr(mem, "space_id", "") and not own_memory:
        raise ValueError(NO_SPACE)
    if not (hasattr(client, "messages") or hasattr(client, "chat") or hasattr(client, "responses")):
        raise TypeError(NOT_A_MODEL)
    is_async = type(mem).__name__ == "AsyncGeniffy"
    if type(client).__name__.startswith("Async") != is_async:
        raise TypeError("Wrap a blocking model client with Geniffy, and an async one (AsyncAnthropic, AsyncOpenAI) with "
                        "AsyncGeniffy.")
    kind = _Asyncio if is_async else _Blocking
    return Wrapped(client, kind(mem, session, project, remember, briefing, budget_chars, instructions, on_error), is_async)
