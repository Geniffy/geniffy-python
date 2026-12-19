# Changelog

## 0.9.0

- `webhooks`: told the moment learning ends, instead of waiting on it. `client.webhooks.create(url)` makes one, an
  https address on a public host, for `source.learned`, `source.failed` or both (the default), with its `secret` shown
  this once; `list()`, `test(id)` (a ping, sent now), `deliveries(id)` and `delete(id)` too, sync and async.
- `verify_webhook(body, signature, secret)`, where a delivery lands: checks its `Geniffy-Signature` header and returns
  the event (`event.type`, `event.source`, `event.space`), or raises `WebhookSignatureError` for a signature that
  doesn't match or is more than 5 minutes old.

## 0.8.0

- `client.space("customer_1042").set_person("Rina Das", about="...")` says who one of your users is, and `person()`
  reads it back, sync and async. What is said of them by name, or by "the user", is then theirs: a doctor's note about
  a patient in the patient's own space is kept, while a third party's private details are still held back. Naming
  someone later keeps what was held back about them; the answer says how many (`released`).
- The key: `api_key=`, else `GENIFFY_API_KEY`, else a `GENIFFY_API_KEY=` line in a `.env` file in the folder you run
  from. Each is used only when the one before it is not set. Quotes and spaces around a key are removed, and the
  docs' example key, or a variable's name sent as the key, is refused at once with what to do.
- A space name the API would refuse is refused before any call, in the API's own words: a name with letters outside
  A to Z used to fail inside the HTTP library. Space names may hold `@` and `+`, so an email address or a phone number
  can name one.
- An answer that holds back says why in `why`: `never_told`, `forgotten`, `out_of_date` or `held`.
- `search_full()` brings `saved`: saved text whose own words match, so what you added a moment ago is found before
  its memories are learned.

## 0.7.0

- `skills`: how-tos a session proved, each with its steps, how to check it and the proof that it worked, for any agent
  that saves its runs with `session().save()` or `wrap()`, tool calls included. `skills.match(error, command=...,
  project=...)` brings the ones that bear on an error the moment a tool fails (an unrelated error brings an empty list);
  put each `card` into the agent's next prompt. `skills.outcome(id, helped=...)` says whether it fixed the work, and a
  skill that fails three times without ever helping retires. `skills.list()` and `skills.check(id, ok=..., missing=...)`
  too, sync and async, on a bound space as well. A long error is sent as its first and last lines and the lines
  between them that read as an error.
- `skills.report(month)`: a month of skills in numbers (learned, handed out, helped, failed, retired) and the ones
  that helped most. `skills.retired()` lists the ones that retired, with why; `skills.retire(id)` and
  `skills.restore(id)` are a person's word on one.

## 0.6.0

- `mem.wrap(client)`: a model client that remembers, in one line. Hand it an Anthropic or OpenAI client and use what
  comes back the same way: the user's briefing goes in the system prompt before each reply, and each finished run is
  saved, tool calls included, into one memory for the conversation. On `messages.create`, `messages.stream`,
  `chat.completions.create` and `responses.create`, with `stream=True` too, sync and async. If Geniffy can't be reached
  the reply goes on without memory, and `on_error` hears about it.
- `changes(since=, limit=)`: what ended, was replaced, was done or moved after a cursor. `briefing_full()` carries the
  cursor to start from.
- `set_timezone()`, `timezone()`, and `timezone=` on `memories.add()` and `session()`: "tomorrow" reads on the person's
  own clock.
- `sources.text(id)` or `sources.text(external_id=...)`: what a source said, word for word and whole.
- `sources.learn_again(id)`: read a source again from the words it holds. It counts like any save.
- `graph(history=True)` adds the lines that ended. `resolve_duplicate(id, same=...)` and `undo_merge(merge_id)` decide
  the graph's possible duplicates.
- `Memory.date`: the day a memory is about, apart from `said_at`, when it was said.
- From the API, with no code to change: `briefing_full()` has `last`, `unread` and `cursor`, each of `now()` has
  `status`, and each promise has `due` and `overdue`. Needs the API of November 2026.

## 0.5.1

- The package now describes Geniffy as the memory infrastructure for AI applications and agents.
- `usage()` no longer quotes a price for extra learning: past a plan, it is billed at the rate on
  geniffy.com/pricing. No code changed.

## 0.5.0

- `search_full(q)`: search, with the lessons (rules and how-tos), episodes (what happened) and open promises that
  bear on the query beside the memories, matched by meaning and by the words themselves, so "port 6543" finds the
  how-to that holds it. `search()` is unchanged. On `AsyncGeniffy` too. Needs the API of October 2026.
- `geniffy.pipecat.GeniffyMemory` (`pip install "geniffy[pipecat]"`, Python 3.11 or later and Pipecat 1.9 or
  later): memory for Pipecat voice agents. Before each reply the caller's briefing, cued by what they just said,
  goes in a message of its own just before those words, so Anthropic, Gemini and OpenAI services all send it,
  whatever sets their system instruction; no other message is touched. The first reply waits up to 1.5 seconds for
  the briefing, and a later one up to 0.3 seconds for a fresh one before it goes on with the last. The call is
  saved as it goes, into one conversation.
- Each lesson and promise from `lessons()`, `intentions()`, `briefing_full()` and `search_full()` names the sources
  it was learned from last, five at most and the oldest of them first, and `sources_total` says how many in all. In
  `usage()`, `plan` may also be `"startup"` or `"scale"`, a company's plan. Needs the API of October 2026.
- Each promise also says when it was due before a later conversation moved it (`moved_from`, oldest first). Needs
  the API of October 2026.
- `export()` also holds the stories, lessons and promises, each with every source, and where things stand
  (`episodes`, `lessons`, `intentions` and `now`). Needs the API of October 2026.
- `session(id).save()` no longer loses turns when a message repeats the last one it sent: an agent that says
  "Okay." again had the turns before it skipped.
- A `GENIFFY_BASE_URL` or `base_url` of spaces only counts as not set, as an empty one always has, and one with
  spaces around it is trimmed.
- The HTTP client the SDK makes for itself keeps an idle connection for a minute instead of 5 seconds, so an app
  that calls on every turn of a chat or a call reuses it rather than connecting again.

## 0.4.0

- Briefings. `briefing(project=, cue=)` is what a session opens with, written out for your prompt: where the
  project stands (goal, focus, open items, decisions, next steps), what is due or was promised, the rules and
  lessons that apply, what happened, then the memories, each dated. `briefing_full()` has its parts. `now()`,
  `episodes()`, `lessons()` and `intentions()` read each part on its own, and `set_intention(id, "done")` marks a
  promise kept. `memory_health()`: how well the memory answers about its own work, from the questions it asks
  itself each night. On `AsyncGeniffy` too. Needs the API with briefings (October 2026).
- `memories.add(messages=...)` takes a whole session: the assistant's tool calls and what came back go in too, in
  the shapes OpenAI, Anthropic, the Vercel AI SDK, Gemini and LangChain hold them. Facts come only from what was
  said; the tool turns tell Geniffy what happened. Secrets are removed before anything is kept.
- Sessions saved as they go. `session(id).save(messages)`, after every turn, sends only the messages after the last
  one it sent, 500 a call, into one memory for the whole session however long it gets; if the agent rewrites its
  history, what it holds now is saved again rather than lost. `memories.add(messages=new_turns, session=id)` does
  the same for turns you track yourself. Needs the API with sessions (October 2026).
- `usage()`: this month's use for the whole account, what it comes to in dollars, what your plan includes, the
  most the month can come to, and when it resets. `UsageLimitError` (402, code `allowance_used`): raised when this
  month's use is up and what waits to be learned has reached its limit; search and recall keep working; not
  retried. A source saved past this month's use comes back with `status` `"waiting"`, learned once there is room.

## 0.3.0

- `files`: files kept exactly as they were written, each under a path such as `/memories/notes.md`.
  `files.put(path, text)` creates or replaces one, and `files.get(path).text` is that text character for
  character, spaces and line endings included. Geniffy also learns from each file like a note, so `context()` and
  `ask()` recall what it says; a replace learns only what changed. `files.list(prefix)` lists them by path,
  `files.move(from_path, to_path)` moves a file or every file in a folder without learning anything again, and
  `files.delete(path)` and `files.delete_prefix(prefix)` delete them, with what only they taught. `export()` lists
  every file by path under `"files"`, without its text: `files.get(path)` reads each one. On `AsyncGeniffy` too.
  Needs the API with `/v1/files` (October 2026).
- `geniffy.claude.GeniffyMemoryTool`: Claude's memory tool (`memory_20250818`), stored in Geniffy. Pass it in
  `tools=` to Anthropic's `client.beta.messages.tool_runner`, on a client bound to one of your users, and their
  Claude keeps its notes as files in their memory under `/memories`, labelled `{"channel": "claude-memory"}`. Every
  command answers in the words of Anthropic's memory tool documentation, and a path that could lead out of
  `/memories` is refused, typed or URL-encoded. `AsyncGeniffyMemoryTool` does the same for `AsyncAnthropic`. Install
  it with `pip install "geniffy[claude]"`; `import geniffy` still needs nothing but httpx.
- Putting a file is retried like a read: the same text put again changes nothing.

## 0.2.0

- `memories.add(..., said_at=...)`: when a note or conversation from the past was said (a datetime, a date or
  an ISO 8601 string), so what it teaches is dated by it. Needs the API with `said_at` (October 2026).
- `external_id=` on `memories.add` and `add_file`: your own id for a source. Sent again under the same id,
  the source is updated rather than added twice, and only what changed is learned. `sources.get` and
  `sources.delete` take `external_id=` too. `Source.external_id` says which id a source was added under.
- `labels=` on `memories.add` and `add_file`: up to 20 of your own name/value pairs on a source
  (`{"channel": "email"}`), and as a filter on `search`, `context`, `ask`, `memories.list`, `memories.iter` and
  `brief`: every name must match, and a list of values is any one of them. `Source.labels` shows a source's.
  `sources.list(labels=...)` lists the sources carrying them, and `sources.delete_labelled(labels)` deletes
  them all, with what only they taught (for a data source your user disconnected); with `keep=` (the
  external_ids a sync still has) it deletes only the rest, such as what is gone from the source. Needs the API
  with labels (October 2026).
- `export()`: everything held, as the user's own copy (on `client.space(id)`, for a user who asks what you hold).
- `sections`: the sections profiles are grouped into. `client.sections.create(name, keywords=...)` adds one
  for every one of your users; on `client.space(id)`, for that user only. `list()` and `delete(id)` too.
- `keys` on a client bound to one of your users: `client.space(id).keys.create(name=..., rpm=...)` makes a key
  limited to that user (it reads and writes their memory and nothing else), and `keys.list()` and
  `keys.revoke(id)` manage them. `expires_at=` makes one that stops by itself. Needs the API with `/v1/keys`
  (October 2026).
- `space()`, `forget_space()` and `space=` refuse a blank space (`ValueError`) and anything that isn't a
  string or an int (`TypeError`). A blank space used to mean your own memory, so a user with a missing id
  landed in it. Your own memory is still the client with no space. An int id is taken as its digits.

## 0.1.1

- The package page links to the source on GitHub, the docs and the issue tracker.
- The examples in the docstrings use the same sample note as the docs.

## 0.1.0 (5 October 2026)

The first release.

- `Geniffy` and `AsyncGeniffy`, reading `GENIFFY_API_KEY` and, to point at another server, `GENIFFY_BASE_URL`.
- Spaces: `space()` binds a client to one of your users; `spaces()` lists them; `forget_space()` erases one.
- Memories: add a note, a web page, a conversation, a PDF or Word file, or up to a hundred at once; list,
  iterate, get with the sentence each came from, correct and delete.
- Sources: list, get, wait until learned, and delete with everything only they taught.
- Recall: `context()` for your prompt, `ask()` for an answer or an honest "nothing stored", and `search()`.
- `profile()`, `brief()`, `graph()` and `me()`.
- Typed errors that carry the API's own sentence and the request id. Reads are retried; adding is retried
  only when it cannot save a note twice.
