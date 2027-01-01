"""Refuse a write that holds an obvious password or key.

Everything in a store reaches git through the exports, and `forget` keeps the old text in the
history, so a credential written once takes a procedure to remove (README, "Taking text out for
good"). Only shapes that are almost certainly a credential count: a check that cries wolf gets
switched off. Measured 2027-01-01 on three real stores (about 750 issues, 84 memories and their
whole history, much of it about tokens and keys): nothing was refused.

It catches the known shapes below and nothing else; a password in a sentence passes.
"""

from __future__ import annotations

import re
from typing import Any, Optional

_KNOWN = (
    ("a private key", r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----(?:\\n|\s|[A-Za-z-]+: [^\n]*\n)*([A-Za-z0-9+/=]{40,})"),
    ("an AWS access key", r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"),
    ("a GitHub token", r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})"),
    ("a GitLab token", r"\b(glpat-[\w-]{20,})"),
    ("an API key (sk-...)", r"\b(sk-(?=[\w-]*\d)[A-Za-z0-9_-]{32,})"),
    ("a Slack token", r"\b(xox[abposr]-[A-Za-z0-9-]{20,})"),
    ("a Google API key", r"\b(AIza[\w-]{35})"),
    ("a Hugging Face token", r"\b(hf_[A-Za-z0-9]{30,})"),
    ("an npm token", r"\b(npm_[A-Za-z0-9]{36})\b"),
    ("a Stripe key", r"\b([rs]k_live_[A-Za-z0-9]{20,})"),
    ("a Telegram bot token", r"\b(\d{8,10}:AA[\w-]{33})(?![\w-])"),
    ("a signed token (JWT)", r"\b(eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,})"),
    ("a password in a URL", r"\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]{1,100}:([^\s/@<>${}*]{6,100})@[\w.-]+"),
    ("a password or token", r"(?i)(?:password|passwd|secret|token|api[_-]?key)[\"']?\s{0,3}[:=]\s{0,3}[\"']?"
                            r"(?=[^\s\"']{0,200}\d)(?=[^\s\"']{0,200}[a-z])([a-z0-9+][a-z0-9+/_~-]{15,})(?![\w.(\[/])"),
)
KNOWN = tuple((name, re.compile(pattern)) for name, pattern in _KNOWN)
MIN_DISTINCT = 8          # ghp_xxxxxxxx... and AKIA0000... are placeholders
PLACEHOLDERS = {"password", "passwd", "changeme", "secret", "example"}


def found(text: Any) -> Optional[str]:
    """What kind of credential the text holds, or None. Never the value."""
    if not isinstance(text, str):
        return None
    for name, pattern in KNOWN:
        for match in pattern.finditer(text):
            value = match.group(1)
            if value.lower() in PLACEHOLDERS:
                continue
            if len(value) < 16 or len(set(value)) >= MIN_DISTINCT:
                return name
    return None
