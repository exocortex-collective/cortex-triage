"""The one parse of LLM_API_KEY, shared by both of triage's LLM paths.

It checks whether a key can be SENT, not what the key may reach: a valid key
still reaches every model the proxy serves, cloud ones included. See
triage-1780 for that, which this module does nothing about.

A key that cannot legally be a header value is the dangerous case rather than
merely the useless one: httpx raises LocalProtocolError and quotes the whole
header value in the message, so any caller interpolating the exception prints
the credential. On the worker path that reaches the log AND the queue's error
column via _fail_job.
"""

from __future__ import annotations

from cortex_utils.logging import get_logger

logger = get_logger(__name__)


class InvalidAPIKey(ValueError):
    """A key is configured but cannot be sent.

    Its message never contains the key: the whole point is that this value
    must not reach a log.
    """


def normalized_api_key(raw: str | None) -> str | None:
    """The key with surrounding whitespace removed, or None when there is none.

    A blank value counts as none, and warns rather than raising. It holds no
    key material to leak, and a compose `${VAR}` whose variable is absent
    delivers "" -- so treating blank as fatal would crash-loop a keyless
    deployment over a value that cannot hurt anyone.

    Raises:
        InvalidAPIKey: a value is configured that cannot be sent at all.
    """
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        logger.warning("LLM_API_KEY is set but blank; treating it as unset")
        return None
    # An allowlist. isprintable() rejects control characters including NUL,
    # isascii() rejects what would raise UnicodeEncodeError, and isspace()
    # covers the plain space that isprintable() permits.
    if not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
        raise InvalidAPIKey(
            "LLM_API_KEY contains characters that cannot be sent in a header"
        )
    return key
