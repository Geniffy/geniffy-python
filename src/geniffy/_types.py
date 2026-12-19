"""What the API returns, as plain objects. Unknown fields are kept in `.raw`, so a newer API never breaks
an older client."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional

Kind = Literal["all", "people", "plan", "pref", "detail"]


@dataclass
class SourceRef:
    """Where a memory came from: a note, a file or a link you added, or "other"."""
    id: Optional[str]
    kind: str
    title: str
    labels: Dict[str, str] = field(default_factory=dict)   # the labels on that source

    @classmethod
    def from_json(cls, d: Optional[Dict[str, Any]]) -> Optional["SourceRef"]:
        if not d:
            return None
        return cls(id=d.get("id"), kind=str(d.get("kind") or "other"), title=str(d.get("title") or ""),
                   labels=dict(d.get("labels") or {}))


@dataclass
class Memory:
    """One thing your memory knows."""
    id: int
    text: str
    kind: str                          # people, plan, pref or detail
    about: Optional[str] = None
    status: str = "current"            # current, or clash when two memories disagree
    learned_at: Optional[str] = None
    said_at: Optional[str] = None      # when it was said
    date: Optional[str] = None         # the day it is about, when it is about one
    source: Optional[SourceRef] = None
    quote: Optional[str] = None        # the sentence it came from (on get())
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "Memory":
        return cls(id=int(d["id"]), text=str(d.get("text") or ""), kind=str(d.get("kind") or "detail"),
                   about=d.get("about"), status=str(d.get("status") or "current"), learned_at=d.get("learned_at"),
                   said_at=d.get("said_at"), date=d.get("date"), source=SourceRef.from_json(d.get("source")),
                   quote=d.get("quote"), raw=d)


@dataclass
class MemoryPage:
    memories: List[Memory]
    counts: Dict[str, int]
    total: int
    next: Optional[int] = None

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "MemoryPage":
        return cls(memories=[Memory.from_json(m) for m in d.get("memories") or []], counts=dict(d.get("counts") or {}),
                   total=int(d.get("total") or 0), next=d.get("next"))


@dataclass
class MemoryDetail:
    memory: Memory
    history: List[Memory]

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "MemoryDetail":
        return cls(memory=Memory.from_json(d["memory"]), history=[Memory.from_json(h) for h in d.get("history") or []])


@dataclass
class Source:
    """Something you added: a note, a file or a link, and how learning from it went."""
    id: str
    kind: str                          # note, file or link
    title: str
    status: str                        # reading, learned, failed, or waiting: saved past this month's use, learned later
    error: Optional[str] = None        # why it failed, in plain words
    facts: Optional[int] = None
    url: Optional[str] = None
    file_name: Optional[str] = None
    file_type: Optional[str] = None
    size_bytes: Optional[int] = None
    added_by: Optional[str] = None
    added_at: Optional[str] = None
    external_id: Optional[str] = None  # your own id for it, when you gave one
    labels: Dict[str, str] = field(default_factory=dict)  # your own name/value pairs on it
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def done(self) -> bool:
        return self.status in ("learned", "failed")

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "Source":
        return cls(id=str(d["id"]), kind=str(d.get("kind") or ""), title=str(d.get("title") or ""),
                   status=str(d.get("status") or ""), error=d.get("error"), facts=d.get("facts"), url=d.get("url"),
                   file_name=d.get("file_name"), file_type=d.get("file_type"), size_bytes=d.get("size_bytes"),
                   added_by=d.get("added_by"), added_at=d.get("added_at"), external_id=d.get("external_id"),
                   labels=dict(d.get("labels") or {}), raw=d)


@dataclass
class Key:
    """A key limited to one of your users: it reads and writes their memory and nothing else."""
    id: int
    name: str
    space: str                         # the user it is limited to
    key: Optional[str] = None          # the key itself: only when it is made, never again
    starts_with: Optional[str] = None
    created_at: Optional[str] = None
    last_used_at: Optional[str] = None
    expires_at: Optional[str] = None   # when it stops working by itself; None: when it is revoked
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "Key":
        return cls(id=int(d["id"]), name=str(d.get("name") or ""), space=str(d.get("space") or ""),
                   key=d.get("key"), starts_with=d.get("starts_with"), created_at=d.get("created_at"),
                   last_used_at=d.get("last_used_at"), expires_at=d.get("expires_at"), raw=d)


@dataclass
class Webhook:
    """An address of yours that Geniffy tells the moment a source is learned or fails."""
    id: int
    url: str
    events: List[str]                     # source.learned, source.failed
    description: str = ""
    secret: Optional[str] = None          # what each delivery is signed with: only when it is made, never again
    created_at: Optional[str] = None
    delivered_at: Optional[str] = None    # when a delivery last arrived
    failing_since: Optional[str] = None   # when deliveries began failing; None while they arrive
    last_error: Optional[str] = None      # what went wrong last, while they fail
    disabled_at: Optional[str] = None     # when Geniffy stopped calling it, after failing for 3 days: make a new one
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "Webhook":
        return cls(id=int(d["id"]), url=str(d.get("url") or ""), events=list(d.get("events") or []),
                   description=str(d.get("description") or ""), secret=d.get("secret"), created_at=d.get("created_at"),
                   delivered_at=d.get("delivered_at"), failing_since=d.get("failing_since"),
                   last_error=d.get("last_error"), disabled_at=d.get("disabled_at"), raw=d)


@dataclass
class WebhookDelivery:
    """One event sent to a webhook, and how it went."""
    id: str                               # the event's id: the same on every try (its Geniffy-Delivery header)
    event: str                            # source.learned, source.failed or ping
    attempts: int
    source_id: Optional[str] = None
    space: Optional[str] = None
    created_at: Optional[str] = None
    status: Optional[int] = None          # what the address answered last
    error: Optional[str] = None
    ms: Optional[int] = None
    delivered_at: Optional[str] = None
    gave_up_at: Optional[str] = None      # after 6 tries over about 9 hours
    next_at: Optional[str] = None         # when it is tried next, while it still is
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "WebhookDelivery":
        return cls(id=str(d["id"]), event=str(d.get("event") or ""), attempts=int(d.get("attempts") or 0),
                   source_id=d.get("source_id"), space=d.get("space"), created_at=d.get("created_at"),
                   status=d.get("status"), error=d.get("error"), ms=d.get("ms"), delivered_at=d.get("delivered_at"),
                   gave_up_at=d.get("gave_up_at"), next_at=d.get("next_at"), raw=d)


@dataclass
class WebhookEvent:
    """What a delivery carries, once geniffy.webhooks.verify has checked it came from Geniffy."""
    id: str                               # the same on every try: drop one you already had
    type: str                             # source.learned, source.failed or ping
    created_at: str
    data: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def source(self) -> Optional[Source]:
        """The source as sources.get() would have returned it when learning ended; None for a ping."""
        s = self.data.get("source")
        return Source.from_json(s) if isinstance(s, dict) else None

    @property
    def space(self) -> Optional[str]:
        """Which of your users it is about; None for your own memory."""
        return self.data.get("space")

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "WebhookEvent":
        return cls(id=str(d.get("id") or ""), type=str(d.get("type") or ""), created_at=str(d.get("created_at") or ""),
                   data=dict(d.get("data") or {}), raw=d)


@dataclass
class SourcePage:
    sources: List[Source]
    total: int
    next: Optional[int] = None

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "SourcePage":
        return cls(sources=[Source.from_json(s) for s in d.get("sources") or []], total=int(d.get("total") or 0),
                   next=d.get("next"))


@dataclass
class FileInfo:
    """A file held under a path, without its text: how long it is, when it last changed and, from put(), whether
    the path was new and the source Geniffy learns it from."""
    path: str
    size: int                          # characters of text
    updated_at: Optional[str] = None
    created: bool = False              # put(): True when nothing was held at the path before
    source: Optional[SourceRef] = None  # put(): the source Geniffy learns it as, a note titled by the path
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "FileInfo":
        return cls(path=str(d.get("path") or ""), size=int(d.get("size") or 0), updated_at=d.get("updated_at"),
                   created=bool(d.get("created")), source=SourceRef.from_json(d.get("source")), raw=d)


@dataclass
class File:
    """A file and its text, exactly as it was put."""
    path: str
    text: str
    size: int                          # characters of text
    updated_at: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "File":
        text = d.get("text")
        return cls(path=str(d.get("path") or ""), text="" if text is None else str(text),
                   size=int(d.get("size") or 0), updated_at=d.get("updated_at"), raw=d)


@dataclass
class FilePage:
    files: List[FileInfo]              # sorted by path
    total: int
    next: Optional[int] = None

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "FilePage":
        return cls(files=[FileInfo.from_json(f) for f in d.get("files") or []], total=int(d.get("total") or 0),
                   next=d.get("next"))


@dataclass
class Answer:
    """The answer, from your memory only. `answer` is None when nothing you added supports one; `message`
    then says so, and `why` says why in a word: never_told (nothing added says it), forgotten (forgotten on
    request), out_of_date (what was said no longer holds) or held (it reads as someone else's private detail)."""
    question: str
    answer: Optional[str]
    memories: List[Memory]
    message: Optional[str] = None
    clash: bool = False
    why: Optional[str] = None

    def __str__(self) -> str:
        return self.answer if self.answer is not None else (self.message or "")

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "Answer":
        return cls(question=str(d.get("question") or ""), answer=d.get("answer"),
                   memories=[Memory.from_json(m) for m in d.get("memories") or []], message=d.get("message"),
                   clash=bool(d.get("clash")), why=d.get("why"))
