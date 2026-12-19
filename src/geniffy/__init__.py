"""The official Python SDK for Geniffy, the memory infrastructure for AI applications and agents.

    from geniffy import Geniffy

    g = Geniffy()                     # reads GENIFFY_API_KEY
    g.memories.add("Priya Nair signs the Lumen renewal, and it comes up in March.")
    print(g.ask("Who signs the Lumen renewal?").answer)

A model client that remembers, in one line: client.space(user.id).wrap(Anthropic(), session=chat.id).

Told the moment learning ends: client.webhooks.create(url), and verify_webhook(body, signature, secret) where it lands.

Claude's memory tool, stored in Geniffy, is in geniffy.claude (pip install "geniffy[claude]"). Memory for Pipecat
voice agents is in geniffy.pipecat (pip install "geniffy[pipecat]", Python 3.11 or later).
"""
from ._client import DEFAULT_BASE_URL, REGIONS, AsyncGeniffy, AsyncSession, Geniffy, Session, __version__
from ._errors import (APIConnectionError, AuthenticationError, BadRequestError, GeniffyError, InternalServerError,
                      NotFoundError, RateLimitError, UnreadableError, UsageLimitError, WebhookSignatureError)
from ._types import (Answer, File, FileInfo, FilePage, Key, Memory, MemoryDetail, MemoryPage, Source, SourcePage,
                     SourceRef, Webhook, WebhookDelivery, WebhookEvent)
from ._webhooks import verify_webhook

__all__ = ["Geniffy", "AsyncGeniffy", "Session", "AsyncSession", "DEFAULT_BASE_URL", "REGIONS", "__version__",
           "Answer", "File", "FileInfo", "FilePage", "Key", "Memory", "MemoryDetail", "MemoryPage", "Source",
           "SourcePage", "SourceRef", "Webhook", "WebhookDelivery", "WebhookEvent", "verify_webhook",
           "GeniffyError", "APIConnectionError", "AuthenticationError", "BadRequestError", "UnreadableError",
           "NotFoundError", "RateLimitError", "UsageLimitError", "InternalServerError", "WebhookSignatureError"]
