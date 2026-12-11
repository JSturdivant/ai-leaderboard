"""Credential scrubbing for text we store or export (the Chooser log: agents' conversations can quote .env files,
config, shell output and tool arguments that carry API keys and passwords).

`scrub(text)` works on JSON text as well as plain text: no pattern can match a double quote or a backslash outside
an escape, and every replacement is plain ASCII, so scrubbed JSON stays valid JSON with the same structure.

It runs on the Chooser's request path, so it avoids scanning the text with slow patterns: a credential format's
regex runs only when its literal prefix occurs at all, and named values are found with str.find on a lowercased copy
and checked with an anchored match at each hit (a few ms for 100 KB, usually far less).
"""

import re

_T = r"[A-Za-z0-9_-]"
# (kind, literal that must occur for the regex to run, regex): whole-value formats with distinctive prefixes
_FORMATS = [
    ("private_key", ("PRIVATE KEY-----",),
     r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[^"\\]|\\.)*?-----END [A-Z0-9 ]*PRIVATE KEY-----'),
    ("anthropic_key", ("sk-ant-",), r"\bsk-ant-" + _T + r"{20,}"),
    ("openrouter_key", ("sk-or-",), r"\bsk-or-" + _T + r"{20,}"),
    ("openai_key", ("sk-",), r"\bsk-(?:proj-|svcacct-|admin-)?" + _T + r"{32,}"),
    ("stripe_key", ("k_live_", "k_test_"), r"\b[srp]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    ("webhook_secret", ("whsec_",), r"\bwhsec_" + _T + r"{16,}"),
    ("lom_key", ("mf_live_", "mf_test_", "mfi_"), r"\bmf_(?:live|test)_" + _T + r"{16,}|\bmfi_" + _T + r"{20,}"),
    ("aws_key_id", ("AKIA", "ASIA"), r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("github_token", ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
     r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}"),
    ("gitlab_token", ("glpat-",), r"\bglpat-" + _T + r"{20,}"),
    ("slack_token", ("xox",), r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    ("google_key", ("AIza",), r"\bAIza[0-9A-Za-z_-]{35}"),
    ("huggingface_token", ("hf_",), r"\bhf_[A-Za-z0-9]{30,}"),
    ("jwt", ("eyJ",), r"\beyJ" + _T + r"{8,}\.eyJ" + _T + r"{8,}\." + _T + r"{8,}"),
]
_FORMATS = [(kind, lits, re.compile(rx)) for kind, lits, rx in _FORMATS]

# a value after a telling name, which must end there (max_tokens is not a token): API_KEY=x, password: x, and JSON
# fields, plain ("password": "x") or escaped inside a JSON string (\"password\": \"x\"); plus "Bearer x" and
# "Authorization: Basic x". (keyword found with str.find on the lowercased text, regex for what may follow it)
_VALUE = re.compile(r'"\s*:\s*"([^"\\]{6,})(?=")'                          # "name": "value"
                    r'|\\"\s*:\s*\\"([^"\\]{6,})(?=\\")'                   # \"name\": \"value\"
                    r"|\s*[=:]\s*(?![\"'\\\[])([^\s\"'\\,;&]{8,})")        # name=value, name: value
_KEY_SUFFIX = re.compile(r"[_-]?key")
_NAMED = {"secret": None, "token": None, "password": None, "passwd": None, "authorization": None,
          "api": _KEY_SUFFIX, "private": _KEY_SUFFIX, "access": _KEY_SUFFIX}
_BEARER = re.compile(r"\s+([A-Za-z0-9._~+/=-]{16,})")
_BASIC = re.compile(r"\s*[:=]\s*basic\s+([A-Za-z0-9+/=]{8,})")  # matched on the lowercased text after "authorization"


def _named_spans(text):
    """[(start, end)] of values to replace with [REDACTED] (the names themselves are kept)."""
    low = text.lower()
    if len(low) != len(text):  # a few non-ASCII characters change length when lowercased: fold ASCII only
        low = text.translate({c: c + 32 for c in range(65, 91)})
    spans = []
    for word, suffix in _NAMED.items():
        i = low.find(word)
        while i >= 0:
            end = i + len(word)
            if suffix is not None:
                m = suffix.match(low, end)
                end = m.end() if m else -1
            if end >= 0:
                m = _VALUE.match(text, end)
                if m:
                    g = next(k for k in (1, 2, 3) if m.group(k) is not None)
                    spans.append(m.span(g))
                elif word == "authorization":
                    m = _BASIC.match(low, end)
                    if m:
                        spans.append(m.span(1))
            i = low.find(word, i + 1)
    i = low.find("bearer")
    while i >= 0:
        m = _BEARER.match(text, i + 6)
        if m and (i == 0 or not low[i - 1].isalnum()):
            spans.append(m.span(1))
        i = low.find("bearer", i + 1)
    return spans


def scrub(text):
    """`text` with credentials replaced: known formats by [REDACTED:<kind>], values after a telling name by
    [REDACTED]. Returns (text, number of replacements)."""
    if not text:
        return text, 0
    n = 0

    def count(kind):
        def sub(_m):
            nonlocal n
            n += 1
            return f"[REDACTED:{kind}]"
        return sub

    for kind, lits, rx in _FORMATS:
        if any(lit in text for lit in lits):
            text = rx.sub(count(kind), text)
    spans = sorted(set(_named_spans(text)))
    if not spans:
        return text, n
    out, at = [], 0
    for start, end in spans:
        if start < at or text.startswith("[REDACTED", start):
            continue
        out += [text[at:start], "[REDACTED]"]
        at = end
        n += 1
    out.append(text[at:])
    return "".join(out), n
