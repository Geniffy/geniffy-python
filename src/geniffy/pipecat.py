"""Memory for Pipecat voice agents: what matters about the caller before each reply, and the call saved as it goes.

    from geniffy import AsyncGeniffy
    from geniffy.pipecat import GeniffyMemory

    geniffy = AsyncGeniffy()                          # once, reads GENIFFY_API_KEY
    memory = GeniffyMemory(geniffy.space(f"user_{caller_id}"))

    pipeline = Pipeline([transport.input(), stt, context_aggregator.user(), memory, llm, tts,
                         transport.output(), context_aggregator.assistant()])

Before each reply it reads the caller's briefing, with what they just said as the cue: where things stand, what is
due or was promised, the rules that apply, what happened, then the facts, each dated. The briefing goes in a message
of its own just before those words; each turn that one message is replaced and no other is touched. So your system
prompt stays where you keep it, best on the LLM service (system_instruction in its settings, as Pipecat 1.9 and later
want it), and Anthropic, Gemini and OpenAI services all send the briefing, whatever sets their system instruction.

The briefing is read, not written by a model. The call's first is read as the pipeline starts, and the first reply
waits for it up to `timeout` (1.5 s). A later reply waits up to `turn_timeout` (0.3 s) for one cued by the new words;
past that it goes on with the last briefing, and the new one is used from the next reply. A reply Pipecat starts
before the caller has finished (an eager end of turn) never waits. When no briefing could be read, the reply is told
the caller's history is not at hand, never that there is none.

The call is saved as it goes, into one conversation: after each reply, what was said since the last save, and the
rest once the pipeline has shut down. A call of any length is kept, a bot that dies keeps what came before, and the
next call starts knowing this one: a payment moved from Friday to Monday is Monday.

Needs Python 3.11 or later and pipecat-ai 1.9 or later: pip install "geniffy[pipecat]"."""
from __future__ import annotations

import asyncio
import itertools
import logging
import uuid
from typing import Any, Coroutine, Dict, List, Optional, Set

try:
    from pipecat.frames.frames import (CancelFrame, EagerEndOfTurnCancelFrame, EndFrame, Frame,
                                       LLMContextAssistantTurnFrame, LLMContextFrame, StartFrame)
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
except ImportError as e:   # pragma: no cover - only without the extra
    raise ImportError('geniffy.pipecat needs Pipecat 1.9 or later: pip install "geniffy[pipecat]"') from e

from ._client import AsyncGeniffy

log = logging.getLogger("geniffy.pipecat")

OPENING_CUE = "A call is starting. What matters about this caller?"
NOTHING_KNOWN = ("Nothing is known about this caller yet. If they mention an earlier call, say you don't have it "
                 "rather than guessing.")
UNAVAILABLE = ("This caller's history could not be read just now, so there may be some. If they mention an earlier "
               "call, ask them to remind you of it rather than saying there was none.")
READ_LIMIT = 10.0   # a read still out after this many seconds is dropped: the call has moved on
SAVE_LIMIT = 15.0   # the longest one save may take; the last one holds up the bot's shutdown


def _text(message: Any) -> str:
    """The words of a chat message in the shapes Pipecat holds them: a string, or a list of parts."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _role(message: Any) -> Optional[str]:
    return message.get("role") if isinstance(message, dict) else None


def _cue(messages: List[Any]) -> str:
    """What the caller said last, or the opening cue before they have said anything."""
    return next((_text(m) for m in reversed(messages) if _role(m) == "user" and _text(m).strip()), "") or OPENING_CUE


class GeniffyMemory(FrameProcessor):
    """Place it after the user aggregator and before the LLM.

    memory:        an AsyncGeniffy bound to the caller: geniffy.space(caller_id). Use your own id for the caller
                   (a customer id), or the digits of their number; never one memory shared by unknown callers.
    instructions:  text to put before the briefing, in its message (optional). Your system prompt belongs on the
                   LLM service: system_instruction in its settings.
    project:       the label your sources carry, to brief on one project only (optional).
    budget_chars:  how much briefing a reply may carry; voice prompts stay short (default 2,500).
    timeout:       the longest the call's first reply waits for the briefing, in seconds (default 1.5).
    turn_timeout:  the longest a later reply waits for a briefing cued by the caller's new words (default 0.3); past
                   it the reply goes on with the last briefing, and the new one is used from the next reply.
    save:          save the call as it goes (default True).
    title:         the title the saved call carries (default "Call")."""

    def __init__(self, memory: AsyncGeniffy, *, instructions: str = "", project: Optional[str] = None,
                 budget_chars: int = 2500, timeout: float = 1.5, turn_timeout: float = 0.3, save: bool = True,
                 title: str = "Call", **kwargs: Any):
        super().__init__(**kwargs)
        if not isinstance(memory, AsyncGeniffy):   # the blocking client would stop the audio on every read
            raise TypeError("GeniffyMemory takes AsyncGeniffy().space(caller_id), not the blocking Geniffy client.")
        if not getattr(memory, "space_id", ""):
            raise ValueError("GeniffyMemory takes a client bound to the caller: geniffy.space(caller_id).")
        self._memory = memory
        self._instructions = instructions.strip()
        self._project = project
        self._budget = max(500, min(int(budget_chars), 40_000))
        self._timeout = max(0.0, float(timeout))
        self._turn_timeout = max(0.0, float(turn_timeout))
        # one conversation for the whole call, sent a part at a time: only what is new, at most 500 messages a call
        self._session = memory.session(f"call-{uuid.uuid4().hex}", title=title) if save else None
        self._briefing = ""                 # the newest briefing read, and the words it was read for
        self._cue: Optional[str] = None
        self._loaded = False                # whether any read has come back: until one has, the reply is told so
        self._given = ""                    # the briefing the last reply was given
        self._reads = itertools.count(1)
        self._newest = 0                    # the read the briefing came from: an older one landing late loses
        self._reading: Optional[asyncio.Task] = None
        self._reading_cue: Optional[str] = None
        self._first = True                  # the first reply has no briefing to fall back on, so it waits longer
        self._mine: Optional[Dict[str, Any]] = None   # the message holding the briefing in the call's context
        self._withdrawn = 0                 # a speculative reply made before this frame was withdrawn
        self._ended = False
        self._context: Any = None           # the call's context, from the first reply that is not speculative
        self._copy: Any = None              # until then, the latest speculative copy of it,
        self._copy_id = 0
        self._copy_replies: List[str] = []  # and what the agent said after it
        self._saving = asyncio.Lock()
        self._saver: Optional[asyncio.Task] = None
        self._more = False
        self._tasks: Set[asyncio.Task] = set()

    @property
    def briefing(self) -> str:
        """The briefing the last reply was given ("" when none had been read)."""
        return self._given

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame):
            self._read(OPENING_CUE)   # the call's first briefing, read while the call connects
        elif isinstance(frame, EagerEndOfTurnCancelFrame):
            # A system frame, so it can overtake a speculative reply still queued here; that one is dropped below.
            self._withdrawn = max(self._withdrawn, frame.id)
        elif isinstance(frame, (EndFrame, CancelFrame)):
            self._ended = True        # passed on at once: the rest of the call is saved in cleanup()
        elif isinstance(frame, LLMContextFrame):
            if getattr(frame, "speculation", False):
                if frame.id < self._withdrawn:
                    return            # the caller went on before it got here: nothing may answer it
                if not self._ended:
                    self._speculate(frame)
            elif self._ended:
                self._context = frame.context   # the caller's last words, written as the call ends: saved, not answered
            else:
                await self._brief(frame.context)
        elif isinstance(frame, LLMContextAssistantTurnFrame):
            if self._context is None and self._copy is not None:
                self._copy_replies.append(frame.text)
            self._save_soon()         # the agent has answered: what was said so far is saved, in the background
        await self.push_frame(frame, direction)

    async def cleanup(self):
        """The rest of the call is saved once the pipeline has shut down: the agent's last reply and the caller's
        last words are in the context by then. Then whatever is still under way stops."""
        try:
            if self._session is not None:
                try:
                    await asyncio.wait_for(self._save_once(), timeout=SAVE_LIMIT)
                except asyncio.TimeoutError:
                    log.warning("geniffy: the call could not be saved (TimeoutError)")
        finally:
            for task in list(self._tasks):
                await self.cancel_task(task)
            await super().cleanup()

    # ── the briefing ─────────────────────────────────────────────────────────────────────────────────────────
    async def _brief(self, context: Any) -> None:
        """A reply: the briefing for what the caller just said, if it comes in time, in place of last turn's."""
        self._context = context
        read = self._read(_cue(context.get_messages()))
        if read is not None:
            await asyncio.wait({read}, timeout=self._timeout if self._first and not self._loaded
                               else self._turn_timeout)
        self._first = False
        self._mine = self._place(context)

    def _speculate(self, frame: LLMContextFrame) -> None:
        """A reply Pipecat starts before the caller has finished (an eager end of turn), on a copy of the call that
        ends with their words so far. It never waits: the frame that withdraws it would overtake it, and the LLM would
        then answer words the caller took back. It gets the briefing at hand while a read for its words starts for
        the replies after it. The copy is not the call: the call's own context is never taken from it."""
        context = frame.context
        self._read(_cue(context.get_messages()))
        if self._context is None:
            self._copy, self._copy_id, self._copy_replies = context, frame.id, []
        self._place(context)

    def _read(self, cue: str) -> Optional[asyncio.Task]:
        """The read of the briefing for these words: the one under way, or a new one. None when the briefing at hand
        was read for them."""
        if cue == self._cue:
            return None
        if self._reading is not None and self._reading_cue == cue and not self._reading.done():
            return self._reading
        self._reading, self._reading_cue = self._spawn(self._load(cue, next(self._reads)), "briefing"), cue
        return self._reading

    async def _load(self, cue: str, n: int) -> None:
        try:
            text = await asyncio.wait_for(
                self._memory.briefing(project=self._project, cue=cue[:4000], budget_chars=self._budget),
                timeout=max(READ_LIMIT, self._timeout))
        except Exception as e:  # noqa: BLE001  the call goes on with the last briefing, never stalls on memory
            log.warning("geniffy: briefing unavailable (%s); the reply goes on without a new one",
                        type(e).__name__)
            return
        if n > self._newest:   # a later read may have come back first: the newest words win
            self._briefing, self._cue, self._newest, self._loaded = text, cue, n, True

    def _place(self, context: Any) -> Dict[str, Any]:
        """The briefing, in a message of its own just before the caller's latest words, in place of the one put in
        last turn; every other message stays as it was, system ones included. A developer message, as Pipecat's own
        memory services add theirs: a service that keeps a system instruction sends it as the caller's turn, where a
        system message in the context would be dropped. Before the caller has said anything it goes last, or first
        when the context holds only a system message: Pipecat sends a lone one as the caller's turn, and one with
        anything after it as the system prompt, which a service with a system instruction drops."""
        known = (self._briefing.strip() or NOTHING_KNOWN) if self._loaded else UNAVAILABLE
        mine = {"role": "developer", "content": f"{self._instructions}\n\n<memory>\n{known}\n</memory>".strip()}
        messages = [m for m in context.get_messages() if m is not self._mine]
        at = next((i for i in range(len(messages) - 1, -1, -1) if _role(messages[i]) == "user"), None)
        if at is None:
            at = 0 if len(messages) == 1 and _role(messages[0]) == "system" else len(messages)
        messages.insert(at, mine)
        context.set_messages(messages)
        self._given = self._briefing if self._loaded else ""
        return mine

    # ── the call, saved as it goes ───────────────────────────────────────────────────────────────────────────
    def _said(self) -> List[Dict[str, str]]:
        """What the caller and the agent said, in order: from the call's context, or, while only speculative replies
        have come (a confirmed one writes to the call and sends nothing new), from the latest copy and the replies
        after it, less words the caller then took back."""
        if self._context is not None:
            messages = list(self._context.get_messages())
        elif self._copy is not None:
            messages = list(self._copy.get_messages())
            if self._withdrawn > self._copy_id:
                last = max((i for i, m in enumerate(messages) if _role(m) == "user"), default=None)
                if last is not None:
                    del messages[last]
            messages += [{"role": "assistant", "content": t} for t in self._copy_replies]
        else:
            return []
        out = []
        for m in messages:
            if _role(m) in ("user", "assistant"):
                text = _text(m).strip()
                if text:
                    out.append({"role": m["role"], "content": text})
        return out

    def _save_soon(self) -> None:
        """Save what is new in the background: one save at a time, and one more after it when more was said."""
        if self._session is None:
            return
        self._more = True
        if self._saver is None or self._saver.done():
            self._saver = self._spawn(self._save_new(), "save")

    async def _save_new(self) -> None:
        while self._more:
            self._more = False
            await self._save_once()

    async def _save_once(self) -> None:
        async with self._saving:   # one at a time, so no turn is sent twice
            said = self._said()
            if self._session is None or not any(m["role"] == "user" for m in said):
                return   # nothing the caller said: nothing to remember
            try:
                await asyncio.wait_for(self._session.save(said), timeout=SAVE_LIMIT)
            except Exception as e:  # noqa: BLE001  a save that fails is logged; what it held goes with the next one
                log.warning("geniffy: the call could not be saved (%s)", type(e).__name__)

    def _spawn(self, work: Coroutine[Any, Any, None], name: str) -> asyncio.Task:
        task = self.create_task(work, name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


__all__ = ["GeniffyMemory"]
