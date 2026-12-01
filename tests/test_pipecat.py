"""geniffy.pipecat: the briefing before each reply of a Pipecat voice agent, in a message of its own that every LLM
service sends, and the call saved as it goes. Runs the processor in Pipecat's own pipelines (pipecat.tests.utils
.run_test, or a worker driven turn by turn); skipped where Pipecat is not installed."""
from __future__ import annotations

import asyncio
import json
import time
import warnings

import httpx
import pytest

pytest.importorskip("pipecat")
from pipecat.frames.frames import (CancelFrame, EagerEndOfTurnCancelFrame, EndFrame,  # noqa: E402
                                   LLMContextAssistantTurnFrame, LLMContextFrame, LLMFullResponseEndFrame,
                                   LLMFullResponseStartFrame, LLMRunFrame, LLMTextFrame, StartFrame)
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.worker import PipelineWorker  # noqa: E402
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair  # noqa: E402
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor  # noqa: E402
from pipecat.tests.utils import SleepFrame, run_test  # noqa: E402
from pipecat.workers.runner import WorkerRunner  # noqa: E402

from geniffy import AsyncGeniffy, Geniffy  # noqa: E402
from geniffy.pipecat import NOTHING_KNOWN, OPENING_CUE, UNAVAILABLE, GeniffyMemory  # noqa: E402

KEY = "gnf_live_" + "k" * 43
BRIEFING = "Due or promised:\n- Asha pays the invoice by 2026-10-20 [call, 2026-10-14]"


def client(seen, *, briefing=lambda cue: BRIEFING, status=200, delay=0.0, slow=None, save_delay=0.0):
    """The Geniffy API on a mock transport: briefings (slower for the cues in `slow`), and saves held to the API's
    500 messages a call."""
    async def handler(r: httpx.Request) -> httpx.Response:
        body = json.loads(r.content or b"{}")
        seen.append((r.method, r.url.path, body, r.headers.get("x-geniffy-space")))
        if r.url.path == "/v1/briefing":
            wait = (slow or {}).get(body.get("cue"), delay)
            if wait:
                await asyncio.sleep(wait)
            if status != 200:
                return httpx.Response(status, json={"error": {"code": "memory_unavailable", "message": "down"}})
            return httpx.Response(200, json={"briefing": briefing(body.get("cue")), "now": [], "due": [],
                                             "lessons": [], "episodes": [], "memories": []})
        if r.url.path == "/v1/memories":
            if save_delay:
                await asyncio.sleep(save_delay)
            if len(body.get("messages") or []) > 500:
                return httpx.Response(422, json={"error": {"code": "invalid", "message": "at most 500 messages"}})
            return httpx.Response(201, json={"source": {"id": "s" * 32, "kind": "conversation", "title": "Call",
                                                        "status": "reading", "created_at": None}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": r.url.path}})
    return AsyncGeniffy(api_key=KEY, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def convo(*turns):
    return LLMContext(messages=[{"role": r, "content": t} for r, t in turns])


def run(memory, *frames):
    down, _ = asyncio.run(run_test(memory, frames_to_send=list(frames)))
    return down


def asked(seen):
    """The words each briefing was read for."""
    return [body["cue"] for _, path, body, _ in seen if path == "/v1/briefing"]


def saved(seen):
    """Each save of the call, as sent."""
    return [body for _, path, body, _ in seen if path == "/v1/memories"]


def ours(ctx):
    """The message GeniffyMemory put the briefing in."""
    return [m for m in ctx.get_messages() if isinstance(m, dict) and m.get("role") == "developer"]


class Seen(FrameProcessor):
    """The end of a test pipeline: each frame that got there, when, and the briefing a context carried then."""

    def __init__(self):
        super().__init__()
        self.frames = []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM and not isinstance(frame, StartFrame):
            given = [m["content"] for m in ours(frame.context)] if isinstance(frame, LLMContextFrame) else []
            self.frames.append((time.monotonic(), frame, given))
        await self.push_frame(frame, direction)


def call(processors, steps):
    """The processors in a pipeline, driven a turn at a time by steps(worker), which ends the call."""
    seen = Seen()

    async def main():
        worker = PipelineWorker(Pipeline([*processors, seen]), cancel_on_idle_timeout=False)
        started = asyncio.Event()

        @worker.event_handler("on_pipeline_started")
        async def _started(_worker, _frame):
            started.set()

        async def drive():
            await asyncio.wait_for(started.wait(), timeout=5)
            await steps(worker)

        runner = WorkerRunner()
        await runner.add_workers(worker)
        await asyncio.wait_for(asyncio.gather(runner.run(), drive()), timeout=30)

    asyncio.run(main())
    return seen.frames


# ── the briefing ─────────────────────────────────────────────────────────────────────────────────────────────
def test_the_briefing_goes_just_before_the_callers_words_and_the_system_prompt_stays():
    seen = []
    memory = GeniffyMemory(client(seen).space("caller_9198"), save=False)
    persona = {"role": "system", "content": "You are Kestrel Foods' agent. Never quote prices."}
    ctx = LLMContext(messages=[persona, {"role": "user", "content": "Hi, when is my invoice due?"}])
    run(memory, LLMContextFrame(ctx))
    assert ctx.get_messages() == [persona, {"role": "developer", "content": f"<memory>\n{BRIEFING}\n</memory>"},
                                  {"role": "user", "content": "Hi, when is my invoice due?"}]
    assert sorted(asked(seen)) == sorted([OPENING_CUE, "Hi, when is my invoice due?"]), "the opening read, then theirs"
    assert {space for _, path, _, space in seen if path == "/v1/briefing"} == {"caller_9198"}
    assert memory.briefing == BRIEFING


def params(adapter, ctx, **kw):
    """What an LLM service would send, from its adapter, whichever Pipecat: get_llm_invocation_params returns the
    request before Pipecat 1.17 and a coroutine of it from 1.17 on."""
    out = adapter.get_llm_invocation_params(ctx, **kw)
    return asyncio.run(out) if asyncio.iscoroutine(out) else out


def test_the_briefing_reaches_the_model_whatever_sets_the_system_instruction():
    """Anthropic, Bedrock and Gemini send a context's system message as the system prompt, and drop it when the
    service has a system instruction: set by you, by Pipecat Flows, or by Pipecat itself (an async tool, turn
    completion). The briefing is not a system message, so it is sent either way, with the instructions before it."""
    pytest.importorskip("anthropic")
    from pipecat.adapters.services.anthropic_adapter import AnthropicLLMAdapter
    from pipecat.adapters.services.bedrock_adapter import AWSBedrockLLMAdapter
    from pipecat.adapters.services.open_ai_adapter import OpenAILLMAdapter

    memory = GeniffyMemory(client([]).space("caller_1"), instructions="Keep answers short.", save=False)
    ctx = convo(("user", "When is my invoice due?"))
    run(memory, LLMContextFrame(ctx))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for system in (None, "You are Kestrel's phone agent.", "ASYNC TOOLS: ..."):
            requests = [
                params(AnthropicLLMAdapter(), ctx, enable_prompt_caching=False, system_instruction=system)["messages"],
                params(AWSBedrockLLMAdapter(), ctx, system_instruction=system)["messages"],
                params(OpenAILLMAdapter(), ctx, system_instruction=system, convert_developer_to_user=False)["messages"],
                params(OpenAILLMAdapter(), ctx, system_instruction=system, convert_developer_to_user=True)["messages"],
            ]
            for sent in map(lambda r: json.dumps(r, default=str), requests):
                assert "Asha pays the invoice" in sent and "Keep answers short." in sent
    assert not [w for w in caught if "system" in str(w.message)], "no system message in the context to deprecate"

    persona = convo(("system", "You are Kestrel Foods' agent."), ("user", "When is my invoice due?"))
    run(GeniffyMemory(client([]).space("caller_1"), save=False), LLMContextFrame(persona))
    with warnings.catch_warnings(record=True):   # the app's own system message: Pipecat says it is deprecated
        sent = params(AnthropicLLMAdapter(), persona, enable_prompt_caching=False)
    assert sent["system"] == "You are Kestrel Foods' agent." and "Asha pays" in json.dumps(sent["messages"])


def test_one_briefing_moves_with_the_callers_words_and_every_other_message_stays():
    seen = []
    memory = GeniffyMemory(client(seen, briefing=lambda cue: f"Read for: {cue}").space("caller_1"), save=False)
    persona = {"role": "system", "content": "You are Kestrel Foods' agent. Never quote prices."}
    ctx = LLMContext(messages=[persona, {"role": "user", "content": "Is my payment still on Friday?"}])

    async def steps(worker):
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(0.3)
        ctx.add_message({"role": "assistant", "content": "Yes, Friday."})
        ctx.add_message({"role": "user", "content": "Make it Monday."})
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(0.3)
        ctx.add_message({"role": "assistant", "content": "Done."})
        # what an idle handler appends with run_llm=True: the user aggregator sends the context on as it is
        ctx.add_message({"role": "system", "content": "The caller has gone quiet; ask if they are still there."})
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(0.3)
        await worker.queue_frame(EndFrame())

    frames = call([memory], steps)
    assert [given for _, f, given in frames if isinstance(f, LLMContextFrame)][-1] == [
        "<memory>\nRead for: Make it Monday.\n</memory>"]
    assert ctx.get_messages()[0] is persona
    assert [m["role"] for m in ctx.get_messages()] == ["system", "user", "assistant", "developer", "user",
                                                       "assistant", "system"]
    assert ctx.get_messages()[-1]["content"].startswith("The caller has gone quiet")
    assert asked(seen).count("Make it Monday.") == 1, "the same words again: the briefing stands"


def test_the_opening_briefing_is_read_as_the_call_starts_and_greets_the_caller():
    seen = []
    memory = GeniffyMemory(client(seen).space("caller_1"))
    ctx = convo(("system", "Greet the caller by name if you know it."))
    run(memory, LLMContextFrame(ctx))
    assert asked(seen) == [OPENING_CUE], "read once, as the pipeline started"
    # a lone system message is sent as the caller's turn; with the briefing after it, it would become a system
    # prompt that a service with a system instruction drops, so the briefing goes first
    assert [m["role"] for m in ctx.get_messages()] == ["developer", "system"]
    assert not saved(seen), "the caller said nothing: nothing to remember"


def test_a_later_reply_waits_at_most_turn_timeout_and_the_new_briefing_comes_with_the_next():
    seen, sent = [], []
    memory = GeniffyMemory(client(seen, briefing=lambda cue: f"Read for: {cue}", slow={"Make it Monday.": 1.0})
                           .space("caller_1"), turn_timeout=0.05, save=False)
    ctx = convo(("user", "Is my payment still on Friday?"))

    async def steps(worker):
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(0.3)
        ctx.add_message({"role": "assistant", "content": "Yes, Friday."})
        ctx.add_message({"role": "user", "content": "Make it Monday."})
        sent.append(time.monotonic())
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(1.3)
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(0.2)
        await worker.queue_frame(EndFrame())

    replies = [(t, given) for t, f, given in call([memory], steps) if isinstance(f, LLMContextFrame)]
    (_, first), (second_at, second), (_, third) = replies
    assert first == ["<memory>\nRead for: Is my payment still on Friday?\n</memory>"]
    assert second_at - sent[0] < 0.5, "a slow read holds a later reply up for turn_timeout, no more"
    assert second == first, "the last briefing, until the new one comes"
    assert third == ["<memory>\nRead for: Make it Monday.\n</memory>"]
    assert asked(seen).count("Make it Monday.") == 1


def test_a_read_that_fails_never_tells_the_model_that_nothing_is_known():
    for trouble in ({"status": 502}, {"delay": 0.5}):
        seen = []
        memory = GeniffyMemory(client(seen, **trouble).space("caller_1"), timeout=0.05, save=False)
        ctx = convo(("user", "Did you get my payment from last week?"))
        run(memory, LLMContextFrame(ctx))
        given = ours(ctx)[0]["content"]
        assert UNAVAILABLE in given and NOTHING_KNOWN not in given and memory.briefing == ""
    memory = GeniffyMemory(client([], briefing=lambda cue: "").space("caller_1"), save=False)
    ctx = convo(("user", "Hello?"))
    run(memory, LLMContextFrame(ctx))
    assert NOTHING_KNOWN in ours(ctx)[0]["content"], "a read that came back empty: nothing is known yet"


# ── speculative replies (Pipecat's eager end of turn) ────────────────────────────────────────────────────────
def test_a_speculative_reply_never_waits_so_its_withdrawal_cannot_overtake_it():
    seen = []
    memory = GeniffyMemory(client(seen, slow={"I want to cancel my": 0.5}).space("caller_1"), save=False)
    ctx = convo(("user", "Hi"), ("assistant", "Hello, how can I help?"))
    guess = LLMContext(messages=[*ctx.get_messages(), {"role": "user", "content": "I want to cancel my"}])
    down = run(memory, LLMContextFrame(context=guess, speculation=True), SleepFrame(sleep=0.1),
               EagerEndOfTurnCancelFrame())
    assert [type(f) for f in down] == [LLMContextFrame, EagerEndOfTurnCancelFrame]
    assert len(ours(guess)) == 1 and not ours(ctx), "the guess gets the briefing at hand; the call is not touched"
    assert "I want to cancel my" in asked(seen), "a read for its words starts, for the replies after it"


def test_a_speculative_reply_withdrawn_before_it_got_here_is_dropped():
    memory = GeniffyMemory(client([], delay=1.0).space("caller_1"), timeout=0.5, save=False)
    ctx = convo(("user", "Where is my order?"))
    guess = LLMContext(messages=[*ctx.get_messages(), {"role": "user", "content": "And can I"}])
    down = run(memory, LLMContextFrame(ctx), LLMContextFrame(context=guess, speculation=True), SleepFrame(sleep=0.1),
               EagerEndOfTurnCancelFrame())
    assert [type(f) for f in down] == [EagerEndOfTurnCancelFrame, LLMContextFrame]
    assert down[1].context is ctx, "the reply that waited goes on; the guess queued behind it is never answered"


def test_a_confirmed_speculative_reply_is_saved_from_the_call_not_from_its_copy():
    seen = []
    memory = GeniffyMemory(client(seen).space("caller_1"))
    ctx = convo(("user", "I'll pay on Friday."))

    async def steps(worker):
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(0.2)
        ctx.add_message({"role": "assistant", "content": "Noted, Friday."})
        guess = LLMContext(messages=[*ctx.get_messages(), {"role": "user", "content": "make it monday"}])
        await worker.queue_frame(LLMContextFrame(context=guess, speculation=True))
        await asyncio.sleep(0.2)
        # confirmed: the turn as heard and the reply go into the call, and no new frame comes
        ctx.add_message({"role": "user", "content": "Make it Monday, please."})
        ctx.add_message({"role": "assistant", "content": "Done: your payment is now due Monday."})
        await worker.queue_frame(LLMContextAssistantTurnFrame(text="Done: your payment is now due Monday.",
                                                              timestamp="t"))
        await asyncio.sleep(0.2)
        await worker.queue_frame(EndFrame())

    call([memory], steps)
    assert [m["content"] for body in saved(seen) for m in body["messages"]] == [
        "I'll pay on Friday.", "Noted, Friday.", "Make it Monday, please.", "Done: your payment is now due Monday."]
    assert len(ours(ctx)) == 1


def test_a_call_heard_only_through_speculative_replies_is_still_saved():
    seen = []
    memory = GeniffyMemory(client(seen).space("caller_1"))
    first = convo(("user", "Hi, it's Asha. Move my payment to Monday."))

    async def steps(worker):
        await worker.queue_frame(LLMContextFrame(context=first, speculation=True))
        await asyncio.sleep(0.2)
        await worker.queue_frame(LLMContextAssistantTurnFrame(text="Done, Monday it is.", timestamp="t"))
        await asyncio.sleep(0.2)
        later = convo(("user", "Hi, it's Asha. Move my payment to Monday."), ("assistant", "Done, Monday it is."),
                      ("user", "And can I also"))
        await worker.queue_frame(LLMContextFrame(context=later, speculation=True))
        await asyncio.sleep(0.1)
        await worker.queue_frame(EagerEndOfTurnCancelFrame())   # the caller went on, then hung up
        await asyncio.sleep(0.1)
        await worker.queue_frame(EndFrame())

    call([memory], steps)
    assert [m["content"] for body in saved(seen) for m in body["messages"]] == [
        "Hi, it's Asha. Move my payment to Monday.", "Done, Monday it is."]


def test_the_callers_last_words_written_as_the_call_ends_are_saved_not_answered():
    seen = []
    ctx = convo(("user", "Move my payment to Monday."), ("assistant", "Done, Monday it is."))

    class Ending(FrameProcessor):
        """As the user aggregator ends a call: the EndFrame on, then the caller's last words into the call."""

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)
            if isinstance(frame, EndFrame):
                ctx.add_message({"role": "user", "content": "Thanks, bye."})
                await self.push_frame(LLMContextFrame(ctx))

    async def steps(worker):
        guess = convo(("user", "Move my payment to Monday."))
        await worker.queue_frame(LLMContextFrame(context=guess, speculation=True))
        await asyncio.sleep(0.2)
        await worker.queue_frame(LLMContextAssistantTurnFrame(text="Done, Monday it is.", timestamp="t"))
        await asyncio.sleep(0.2)
        await worker.queue_frame(EndFrame())

    call([Ending(), GeniffyMemory(client(seen).space("caller_1"))], steps)
    assert [m["content"] for body in saved(seen) for m in body["messages"]] == [
        "Move my payment to Monday.", "Done, Monday it is.", "Thanks, bye."]
    assert not ours(ctx), "the call is over: nothing is read for it, and nothing answers it"


# ── the call, saved as it goes ───────────────────────────────────────────────────────────────────────────────
def test_the_call_is_saved_as_it_goes_and_a_reply_said_twice_is_kept_both_times():
    seen, during = [], []
    memory = GeniffyMemory(client(seen).space("caller_1"))
    ctx = convo(("user", "Can you move my payment?"))

    async def steps(worker):
        for words in ("Can you move my payment?", "To Monday."):
            if words != "Can you move my payment?":
                ctx.add_message({"role": "user", "content": words})
            await worker.queue_frame(LLMContextFrame(ctx))
            await asyncio.sleep(0.2)
            ctx.add_message({"role": "assistant", "content": "Okay."})   # written, then told: the turn is over
            await worker.queue_frame(LLMContextAssistantTurnFrame(text="Okay.", timestamp="t"))
            await asyncio.sleep(0.3)
        during.extend(saved(seen))
        await worker.queue_frame(EndFrame())

    call([memory], steps)
    assert [body["messages"] for body in during] == [
        [{"role": "user", "content": "Can you move my payment?"}, {"role": "assistant", "content": "Okay."}],
        [{"role": "user", "content": "To Monday."}, {"role": "assistant", "content": "Okay."}]]
    assert len(saved(seen)) == 2, "nothing new at the end: nothing sent"
    assert len({body["session"] for body in during}) == 1 and during[0]["session"].startswith("call-")
    assert all(body["title"] == "Call" for body in during)


def test_a_call_of_any_length_is_saved_whole_into_one_conversation():
    seen = []
    memory = GeniffyMemory(client(seen).space("caller_1"))
    lines = [(role, f"{role} line {i}") for i in range(300) for role in ("user", "assistant")]
    run(memory, LLMContextFrame(convo(*lines)))
    sends = saved(seen)
    assert [len(body["messages"]) for body in sends] == [500, 100], "the API takes 500 a call"
    assert [m for body in sends for m in body["messages"]] == [{"role": r, "content": t} for r, t in lines]
    assert len({body["session"] for body in sends}) == 1


def test_end_and_cancel_go_on_at_once_and_the_rest_is_saved_after():
    seen, at = [], {}
    memory = GeniffyMemory(client(seen, save_delay=1.0).space("caller_1"))
    ctx = convo(("user", "Make it Monday."))

    async def steps(worker):
        await worker.queue_frame(LLMContextFrame(ctx))
        await asyncio.sleep(0.3)
        ctx.add_message({"role": "assistant", "content": "Done: Monday."})
        at["cancel"] = time.monotonic()
        await worker.cancel()   # the caller hung up

    frames = call([memory], steps)
    cancelled = next(t for t, f, _ in frames if isinstance(f, CancelFrame))
    assert cancelled - at["cancel"] < 0.5, "a cancel stops the pipeline now, not after a save"
    assert [body["messages"] for body in saved(seen)] == [
        [{"role": "user", "content": "Make it Monday."}, {"role": "assistant", "content": "Done: Monday."}]]


def test_the_agents_last_reply_is_saved_though_the_call_ended_while_it_was_still_coming():
    seen = []
    ctx = convo(("user", "Make it Monday then. Bye."))
    pair = LLMContextAggregatorPair(ctx)

    class Replying(FrameProcessor):
        """An LLM still answering when the call ends."""

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, LLMContextFrame):
                await self.push_frame(LLMFullResponseStartFrame())
                await asyncio.sleep(0.5)
                await self.push_frame(LLMTextFrame("Goodbye, your payment is now due Monday."))
                await self.push_frame(LLMFullResponseEndFrame())
            else:
                await self.push_frame(frame, direction)

    async def steps(worker):
        await worker.queue_frame(LLMRunFrame())
        await asyncio.sleep(0.2)
        await worker.queue_frame(EndFrame())   # the caller hung up mid-reply

    call([pair.user(), GeniffyMemory(client(seen).space("caller_1")), Replying(), pair.assistant()], steps)
    assert [m for body in saved(seen) for m in body["messages"]] == [
        {"role": "user", "content": "Make it Monday then. Bye."},
        {"role": "assistant", "content": "Goodbye, your payment is now due Monday."}]


# ── what it takes ────────────────────────────────────────────────────────────────────────────────────────────
def test_the_same_words_again_reuse_the_briefing():
    seen = []
    memory = GeniffyMemory(client(seen).space("caller_1"), save=False)
    ctx = convo(("user", "Is my payment still on Friday?"))
    run(memory, LLMContextFrame(ctx), LLMContextFrame(ctx))
    assert asked(seen).count("Is my payment still on Friday?") == 1
    assert len(ours(ctx)) == 1
    assert not saved(seen), "save=False saves nothing"


def test_one_memory_per_caller_and_the_async_client_are_required():
    with pytest.raises(ValueError, match="bound to the caller"):
        GeniffyMemory(client([]))
    blocking = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"briefing": BRIEFING}))))
    with pytest.raises(TypeError, match="AsyncGeniffy"):
        GeniffyMemory(blocking.space("caller_1"))   # it would hold the audio up on every read
