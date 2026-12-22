"""The one parse of LLM_API_KEY, shared by both of triage's LLM paths.

A key that cannot legally be a header value is the dangerous case rather than
merely the useless one: httpx raises LocalProtocolError and quotes the whole
header value in the message, so any caller interpolating the exception prints
the credential. On the worker path that reaches the log AND the queue's error
column via _fail_job.

Both paths ask here instead of each deciding for itself, because the first
version of this check lived in similarity.py alone and refused whitespace --
which let a NUL byte through to exactly the leak it was written to stop.
"""

from __future__ import annotations


class InvalidAPIKey(ValueError):
    """A key is configured but cannot be sent.

    Its message never contains the key: the whole point is that this value
    must not reach a log.
    """


def normalized_api_key(raw: str | None) -> str | None:
    """The key with surrounding whitespace removed, or None when unset.

    Raises:
        InvalidAPIKey: a value is configured but unusable.
    """
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        raise InvalidAPIKey("LLM_API_KEY is blank")
    # An allowlist. isprintable() rejects control characters including NUL,
    # isascii() rejects what would raise UnicodeEncodeError, and isspace()
    # covers the plain space that isprintable() permits.
    if not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
        raise InvalidAPIKey(
            "LLM_API_KEY contains characters that cannot be sent in a header"
        )
    return key
