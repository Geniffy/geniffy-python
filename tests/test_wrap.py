"""mem.wrap(client), through the real Anthropic and OpenAI SDKs with only the network faked: what reaches the model, what
reaches Geniffy, tool steps, streaming, and a Geniffy that can't be reached."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")

from geniffy import AsyncGeniffy, Geniffy  # noqa: E402

# The HTTP library the model SDKs are built on: httpx2 in the current ones, httpx before.
wire = getattr(anthropic._base_client, "httpx2", httpx)

KEY = "gnf_live_" + "k" * 43
MODEL = "any-model"


class Net:
    """Both ends of the wire: Geniffy's API and the model's, each recording what it was sent."""

    def __init__(self, reply=None, briefing="- Prefers WhatsApp.  [note, 2026-10-05]", down=False):
        self.reply, self.briefing, self.down = reply, briefing, down
        self.briefed, self.saved, self.model_got = [], [], []

    def memory(self, r: httpx.Request) -> httpx.Response:
        body = json.loads(r.content or b"{}")
        if self.down:
            return httpx.Response(401, json={"error": {"code": "bad_key", "message": "No."}})
        if r.url.path == "/v1/briefing":
            self.briefed.append(body)
            return httpx.Response(200, json={"briefing": self.briefing})
        if r.url.path == "/v1/memories":
            self.saved.append(body)
            return httpx.Response(201, json={"source": {"id": "a" * 32, "kind": "note", "title": "t", "status": "reading"}})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": r.url.path}})

    def model(self, r: "wire.Request") -> "wire.Response":
        self.model_got.append(json.loads(r.content))
        out = self.reply[0] if isinstance(self.reply, list) and len(self.reply) > 1 else None
        reply = self.reply.pop(0) if out is not None else (self.reply[0] if isinstance(self.reply, list) else self.reply)
        if isinstance(reply, str):
            return wire.Response(200, headers={"content-type": "text/event-stream"}, content=reply.encode())
        return wire.Response(200, json=reply)

    def geniffy(self):
        return Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(self.memory))).space("user_1")

    def async_geniffy(self):
        return AsyncGeniffy(api_key=KEY, http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.memory))).space("user_1")

    def claude(self):
        return anthropic.Anthropic(api_key="x", max_retries=0, http_client=wire.Client(transport=wire.MockTransport(self.model)))

    def async_claude(self):
        return anthropic.AsyncAnthropic(api_key="x", max_retries=0, http_client=wire.AsyncClient(transport=wire.MockTransport(self.model)))

    def gpt(self):
        return openai.OpenAI(api_key="x", max_retries=0, http_client=wire.Client(transport=wire.MockTransport(self.model)))

    def async_gpt(self):
        return openai.AsyncOpenAI(api_key="x", max_retries=0, http_client=wire.AsyncClient(transport=wire.MockTransport(self.model)))


def anthropic_reply(text="Noted.", stop="end_turn", content=None):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "stop_reason": stop, "stop_sequence": None,
            "content": content if content is not None else [{"type": "text", "text": text}],
            "usage": {"input_tokens": 1, "output_tokens": 1}}


def chat_reply(text="Noted.", finish="stop", tool_calls=None):
    message = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"id": "c1", "object": "chat.completion", "created": 1, "model": MODEL,
            "choices": [{"index": 0, "finish_reason": finish, "message": message}]}


def response_reply(text="Noted.", output=None):
    return {"id": "r1", "object": "response", "created_at": 1, "model": MODEL, "status": "completed", "tools": [],
            "parallel_tool_calls": True, "tool_choice": "auto",
            "output": output if output is not None else [
                {"type": "message", "id": "m1", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": text, "annotations": []}]}]}


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def anthropic_stream(words=("Not", "ed."), stop="end_turn"):
    return sse({"type": "message_start", "message": {**anthropic_reply(content=[], stop=None)}},
               {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
               *[{"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": w}} for w in words],
               {"type": "content_block_stop", "index": 0},
               {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 2}},
               {"type": "message_stop"})


def chat_stream(words=("Not", "ed.")):
    chunk = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": MODEL}
    parts = [{**chunk, "choices": [{"index": 0, "delta": {"content": w}, "finish_reason": None}]} for w in words]
    parts.append({**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    return "".join(f"data: {json.dumps(p)}\n\n" for p in parts) + "data: [DONE]\n\n"


def responses_stream(words=("Not", "ed.")):
    return sse(*[{"type": "response.output_text.delta", "delta": w, "item_id": "m1", "output_index": 0, "content_index": 0,
                  "sequence_number": i} for i, w in enumerate(words)],
               {"type": "response.completed", "response": response_reply("".join(words)), "sequence_number": 9})


HISTORY = [{"role": "user", "content": "Hi there"}, {"role": "assistant", "content": "Hello"},
           {"role": "user", "content": "I prefer WhatsApp"}]


# ── Anthropic ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_anthropic_gets_the_briefing_after_its_own_system_and_saves_only_this_turn():
    net = Net(reply=anthropic_reply())
    claude = net.geniffy().wrap(net.claude(), session="chat-9", project="billing")
    out = claude.messages.create(model=MODEL, max_tokens=10, system="You are kind.", messages=HISTORY)
    assert out.content[0].text == "Noted."                     # what the app gets is the SDK's own object
    assert net.briefed == [{"project": "billing", "cue": "I prefer WhatsApp", "budget_chars": 6000}]
    system = net.model_got[0]["system"]
    assert system.startswith("You are kind.\n\n") and "<memory>\n- Prefers WhatsApp.  [note, 2026-10-05]\n</memory>" in system
    assert net.model_got[0]["messages"] == HISTORY             # the conversation itself is left alone
    assert len(net.saved) == 1
    save = net.saved[0]
    assert save["session"] == "chat-9" and save["labels"] == {"project": "billing"} and save["title"] == "I prefer WhatsApp"
    assert save["messages"] == [{"role": "user", "content": "I prefer WhatsApp"}, {"role": "assistant", "content": "Noted."}]


def test_the_model_is_told_the_conversation_is_kept_only_when_it_is():
    net = Net(reply=anthropic_reply())
    net.geniffy().wrap(net.claude()).messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert "saved to that memory as it goes" in net.model_got[-1]["system"]
    net.geniffy().wrap(net.claude(), remember=False).messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert "saved to that memory" not in net.model_got[-1]["system"]


def test_a_cached_system_prompt_keeps_its_prefix():
    net = Net(reply=anthropic_reply())
    own = [{"type": "text", "text": "Long rules", "cache_control": {"type": "ephemeral"}}]
    net.geniffy().wrap(net.claude()).messages.create(model=MODEL, max_tokens=10, system=own, messages=HISTORY)
    system = net.model_got[0]["system"]
    assert system[0] == own[0] and len(system) == 2 and "<memory>" in system[1]["text"]


def test_no_system_prompt_and_an_empty_memory_still_tell_the_model():
    net = Net(reply=anthropic_reply(), briefing="")
    net.geniffy().wrap(net.claude()).messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert "Nothing is remembered about this user yet." in net.model_got[0]["system"]


def test_a_run_with_tools_asks_once_and_saves_the_whole_run_at_the_end():
    step = anthropic_reply(stop="tool_use", content=[{"type": "text", "text": "Checking."},
                                                     {"type": "tool_use", "id": "t1", "name": "lookup", "input": {"id": 7}}])
    net = Net(reply=[step, anthropic_reply("It shipped.")])
    claude = net.geniffy().wrap(net.claude(), session="chat-9")
    messages = [{"role": "user", "content": "Where is order 7?"}]
    first = claude.messages.create(model=MODEL, max_tokens=10, messages=messages)
    assert net.saved == []                                    # a step that only called a tool is not an answer
    messages += [{"role": "assistant", "content": first.content},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "shipped"}]}]
    claude.messages.create(model=MODEL, max_tokens=10, messages=messages)
    assert len(net.briefed) == 1                              # the same question: Geniffy is asked once
    assert net.briefed[0]["cue"] == "Where is order 7?"
    assert net.saved[0]["messages"] == [
        {"role": "user", "content": "Where is order 7?"},
        {"role": "assistant", "content": "Checking.", "tool_calls": [{"name": "lookup", "args": {"id": 7}, "id": "t1"}]},
        {"role": "tool", "content": "shipped", "tool_call_id": "t1"},
        {"role": "assistant", "content": "It shipped."}]


def test_a_stream_passes_through_and_saves_at_its_end():
    net = Net(reply=anthropic_stream())
    claude = net.geniffy().wrap(net.claude(), session="s")
    stream = claude.messages.create(model=MODEL, max_tokens=10, messages=HISTORY, stream=True)
    texts = [e.delta.text for e in stream if e.type == "content_block_delta"]
    assert texts == ["Not", "ed."]
    assert net.saved[0]["messages"][-1] == {"role": "assistant", "content": "Noted."}


def test_a_stream_left_early_saves_nothing():
    net = Net(reply=anthropic_stream())
    with net.geniffy().wrap(net.claude()).messages.create(model=MODEL, max_tokens=10, messages=HISTORY, stream=True) as stream:
        next(stream)
    assert net.saved == []


def test_the_stream_helper_keeps_its_own_interface_and_saves_on_leaving():
    net = Net(reply=anthropic_stream())
    claude = net.geniffy().wrap(net.claude(), session="s")
    with claude.messages.stream(model=MODEL, max_tokens=10, messages=HISTORY) as stream:
        assert "".join(stream.text_stream) == "Noted."
        assert stream.get_final_message().content[0].text == "Noted."
    assert "<memory>" in net.model_got[0]["system"]
    assert net.saved[0]["messages"][-1] == {"role": "assistant", "content": "Noted."}


def test_asyncio_anthropic():
    net = Net(reply=anthropic_reply())

    async def run():
        claude = net.async_geniffy().wrap(net.async_claude(), session="s")
        return await claude.messages.create(model=MODEL, max_tokens=10, messages=HISTORY)

    assert asyncio.run(run()).content[0].text == "Noted."
    assert "<memory>" in net.model_got[0]["system"] and len(net.saved) == 1


def test_asyncio_anthropic_streams():
    net = Net(reply=anthropic_stream())

    async def run():
        claude = net.async_geniffy().wrap(net.async_claude(), session="s")
        stream = await claude.messages.create(model=MODEL, max_tokens=10, messages=HISTORY, stream=True)
        said = [e.delta.text async for e in stream if e.type == "content_block_delta"]
        async with claude.messages.stream(model=MODEL, max_tokens=10, messages=HISTORY) as helper:
            whole = await helper.get_final_message()
        return said, whole.content[0].text

    assert asyncio.run(run()) == (["Not", "ed."], "Noted.")
    assert len(net.saved) == 2 and net.saved[1]["messages"][-1]["content"] == "Noted."


# ── OpenAI ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_openai_chat_gets_the_briefing_after_its_system_messages():
    net = Net(reply=chat_reply())
    gpt = net.geniffy().wrap(net.gpt(), session="s")
    sent = [{"role": "system", "content": "Be kind."}, *HISTORY]
    out = gpt.chat.completions.create(model=MODEL, messages=sent)
    assert out.choices[0].message.content == "Noted."
    got = net.model_got[0]["messages"]
    assert got[0] == sent[0] and got[1]["role"] == "system" and "<memory>" in got[1]["content"] and got[2:] == HISTORY
    assert sent == [{"role": "system", "content": "Be kind."}, *HISTORY]      # the app's list is not touched
    assert net.saved[0]["messages"] == [{"role": "user", "content": "I prefer WhatsApp"}, {"role": "assistant", "content": "Noted."}]


def test_openai_chat_tool_steps():
    call = {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{\"id\": 7}"}}
    net = Net(reply=[chat_reply(None, "tool_calls", [call]), chat_reply("It shipped.")])
    gpt = net.geniffy().wrap(net.gpt(), session="s")
    messages = [{"role": "user", "content": "Where is order 7?"}]
    first = gpt.chat.completions.create(model=MODEL, messages=messages)
    assert net.saved == []
    messages += [first.choices[0].message, {"role": "tool", "tool_call_id": "c1", "content": "shipped"}]
    gpt.chat.completions.create(model=MODEL, messages=messages)
    assert len(net.briefed) == 1
    assert net.saved[0]["messages"] == [
        {"role": "user", "content": "Where is order 7?"},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "lookup", "args": {"id": 7}, "id": "c1"}]},
        {"role": "tool", "content": "shipped", "tool_call_id": "c1"},
        {"role": "assistant", "content": "It shipped."}]


def test_openai_chat_streams():
    net = Net(reply=chat_stream())
    gpt = net.geniffy().wrap(net.gpt(), session="s")
    stream = gpt.chat.completions.create(model=MODEL, messages=HISTORY, stream=True)
    assert [c.choices[0].delta.content for c in stream][:2] == ["Not", "ed."]
    assert net.saved[0]["messages"][-1]["content"] == "Noted."


def test_openai_responses_with_plain_input():
    net = Net(reply=response_reply())
    gpt = net.geniffy().wrap(net.gpt(), session="s")
    out = gpt.responses.create(model=MODEL, instructions="Be kind.", input="I prefer WhatsApp")
    assert out.output_text == "Noted."
    assert net.model_got[0]["instructions"].startswith("Be kind.\n\n") and "<memory>" in net.model_got[0]["instructions"]
    assert net.briefed[0]["cue"] == "I prefer WhatsApp"
    assert net.saved[0]["messages"] == [{"role": "user", "content": "I prefer WhatsApp"}, {"role": "assistant", "content": "Noted."}]


def test_openai_responses_tool_steps_and_streams():
    step = response_reply(output=[{"type": "function_call", "id": "f1", "call_id": "c1", "name": "lookup",
                                   "arguments": "{\"id\": 7}", "status": "completed"}])
    net = Net(reply=[step, response_reply("It shipped."), responses_stream()])
    gpt = net.geniffy().wrap(net.gpt(), session="s")
    items = [{"role": "user", "content": "Where is order 7?"}]
    gpt.responses.create(model=MODEL, input=items)
    assert net.saved == []
    items += [{"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": "{\"id\": 7}"},
              {"type": "function_call_output", "call_id": "c1", "output": "shipped"}]
    gpt.responses.create(model=MODEL, input=items)
    assert len(net.briefed) == 1
    assert net.saved[0]["messages"] == [
        {"role": "user", "content": "Where is order 7?"},
        {"role": "assistant", "content": "", "tool_calls": [{"name": "lookup", "args": {"id": 7}, "id": "c1"}]},
        {"role": "tool", "content": "shipped", "tool_call_id": "c1"},
        {"role": "assistant", "content": "It shipped."}]
    stream = gpt.responses.create(model=MODEL, input="Thanks", stream=True)
    assert [e.delta for e in stream if e.type == "response.output_text.delta"] == ["Not", "ed."]
    assert net.saved[1]["messages"][-1]["content"] == "Noted."


def test_asyncio_openai():
    net = Net(reply=chat_stream())

    async def run():
        gpt = net.async_geniffy().wrap(net.async_gpt(), session="s")
        stream = await gpt.chat.completions.create(model=MODEL, messages=HISTORY, stream=True)
        return [c.choices[0].delta.content async for c in stream][:2]

    assert asyncio.run(run()) == ["Not", "ed."]
    assert net.saved[0]["messages"][-1]["content"] == "Noted."


# ── what goes wrong, and the switches ───────────────────────────────────────────────────────────────────────────
def test_a_geniffy_that_cannot_be_reached_never_stops_the_reply():
    net, heard = Net(reply=anthropic_reply(), down=True), []
    claude = net.geniffy().wrap(net.claude(), on_error=heard.append)
    out = claude.messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert out.content[0].text == "Noted."
    assert "system" not in net.model_got[0]                   # no memory, and no empty block either
    assert len(heard) == 2                                    # the read and the save


def test_a_broken_on_error_is_not_the_replys_problem():
    net = Net(reply=anthropic_reply(), down=True)

    def broken(_):
        raise RuntimeError("the app's own bug")

    out = net.geniffy().wrap(net.claude(), on_error=broken).messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert out.content[0].text == "Noted."


def test_the_switches():
    net = Net(reply=anthropic_reply())
    net.geniffy().wrap(net.claude(), remember=False).messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert net.saved == [] and "<memory>" in net.model_got[-1]["system"]
    net.briefed.clear()
    net.geniffy().wrap(net.claude(), briefing=False).messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert net.briefed == [] and len(net.saved) == 1 and "system" not in net.model_got[-1]
    net.geniffy().wrap(net.claude(), instructions="").messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert net.model_got[-1]["system"].startswith("<memory>")


def test_without_a_session_each_run_is_its_own_memory():
    net = Net(reply=anthropic_reply())
    claude = net.geniffy().wrap(net.claude())
    claude.messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    claude.messages.create(model=MODEL, max_tokens=10, messages=[*HISTORY, {"role": "assistant", "content": "Noted."},
                                                                 {"role": "user", "content": "Thanks"}])
    assert net.saved[0]["session"].startswith("run-") and net.saved[0]["session"] != net.saved[1]["session"]


def test_the_rest_of_the_client_is_its_own():
    net = Net(reply=anthropic_reply())
    client = net.claude()
    claude = net.geniffy().wrap(client)
    assert claude.api_key == "x" and claude.models is client.models
    faster = claude.with_options(timeout=5.0)
    faster.messages.create(model=MODEL, max_tokens=10, messages=HISTORY)
    assert "<memory>" in net.model_got[-1]["system"]           # memory stays on


def test_refusals():
    net = Net()
    plain = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(net.memory)))
    with pytest.raises(ValueError, match="needs a user"):
        plain.wrap(net.claude())
    plain.wrap(net.claude(), own_memory=True)                  # said out loud, it is allowed
    with pytest.raises(TypeError, match="Anthropic or OpenAI"):
        net.geniffy().wrap(object())
    with pytest.raises(TypeError, match="async"):
        net.geniffy().wrap(net.async_claude())
    with pytest.raises(TypeError, match="async"):
        net.async_geniffy().wrap(net.claude())
    with pytest.raises(TypeError, match="stream"):
        net.geniffy().wrap(net.gpt()).chat.completions.stream(model=MODEL, messages=HISTORY)
    with pytest.raises(TypeError, match="stream"):
        net.geniffy().wrap(net.gpt()).responses.stream(model=MODEL, input="Hi")
