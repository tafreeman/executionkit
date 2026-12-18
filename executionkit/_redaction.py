"""Credential redaction shared by transports, patterns, and batches (kernel)."""

from __future__ import annotations

import re


def _redact_sensitive(text: str) -> str:
    """Replace credential-like substrings with ``[REDACTED]``.

    Matches common API key/token shapes and authorization phrases.
    Case-insensitive so ``API_KEY=``, ``api_key=``, ``Password=`` etc. are
    all caught.  Also handles URL query-string boundaries (``?`` / ``&``)
    where a word boundary ``\\b`` anchor does not fire.
    """
    return re.sub(
        r"""(?ix)
        # Named-service token patterns (prefix-anchored, no false positives)
        \b(?:
            gh[pousr]_[A-Za-z0-9_]{4,}
            | AIza[A-Za-z0-9_-]{8,}
            | xox[bpoa]-[A-Za-z0-9-]{8,}
            | gsk_[A-Za-z0-9_]{4,}
            | sk[-_][^\s'"<>]{4,}
        )
        |
        # Key-name=value pairs — word-boundary OR query-string boundary (?/&).
        (?:\b|(?<=[?&]))
        (?:api_?key|access_?key|password|passwd|key|token|secret|auth)
        [=:][^\s'"<>&]{4,}
        |
        # "Bearer <value>", "token <value>", "secret <value>" (case-insensitive)
        \b(?:bearer|token|secret)\s+[A-Za-z0-9._~+/\-=]{4,}
        """,
        "[REDACTED]",
        text,
    )
