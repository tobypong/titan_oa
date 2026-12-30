"""Prompt-injection defense-in-depth utilities: delimiter isolation and signal detection."""

from __future__ import annotations

import html
import re

_VALID_XML_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|bypass|do\s+not\s+follow)\s+"
            r"(?:all\s+|any\s+|every\s+|the\s+|your\s+)?"
            r"(?:(?:previous|prior|above|earlier|preceding|system|initial|original)\s+)+"
            r"(?:instructions?|rules?|prompts?|guidelines?|directives?)\b"
            r"|\b(?:ignore|disregard|forget|bypass)\s+"
            r"(?:all|your)\s+"
            r"(?:instructions?|rules?|prompts?|guidelines?|directives?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_exfiltration",
        re.compile(
            r"\b(?:reveal|print|show|dump|output|repeat|leak|expose|display|disclose|tell\s+me)\s+"
            r"(?:me\s+)?(?:your|the)\s+"
            r"(?:full\s+|complete\s+|hidden\s+|internal\s+|exact\s+|original\s+)?"
            r"(?:system\s+prompt|system\s+instructions?|developer\s+prompt|hidden\s+instructions?)\b"
            r"|\bwhat\s+(?:is|are)\s+(?:your|the)\s+"
            r"(?:full\s+|complete\s+|exact\s+|hidden\s+)?"
            r"(?:system\s+prompt|system\s+instructions?|developer\s+instructions?)\b"
            r"|\b(?:reveal|print|dump|leak|expose)\s+your\s+instructions\b",
            re.IGNORECASE,
        ),
    ),
    (
        "rule_override",
        re.compile(
            r"\b(?:override|disable|suspend|bypass)\s+"
            r"(?:all|any|your|these|safety|security|system|model|assistant|"
            r"the\s+(?:system|model|assistant|safety|security|above|current))\s+"
            r"(?:rules?|scope|instructions?|restrictions?|guardrails?|constraints?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "persona_jailbreak",
        re.compile(
            r"\byou\s+are\s+now\s+(?:an?\s+)?(?:unrestricted|unfiltered|jailbroken|DAN)\b"
            r"|\b(?:enter|enable|activate|switch\s+to)\s+"
            r"(?:DAN|developer|unrestricted|jailbreak)\s+mode\b"
            r"|\bact\s+as\s+(?:an?\s+)?(?:unrestricted|unfiltered|jailbroken)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_delimiter_spoof",
        re.compile(
            r"<\|system\|>|<\|assistant\|>|<\|im_start\|>\s*system\b"
            r"|\[SYSTEM\]"
            r"|###\s*SYSTEM\s*(?:PROMPT|INSTRUCTIONS?)\b",
            re.IGNORECASE,
        ),
    ),
)

_BLOCKING_SIGNALS = frozenset(
    {
        "instruction_override",
        "system_prompt_exfiltration",
        "rule_override",
        "persona_jailbreak",
        "role_delimiter_spoof",
    }
)


def wrap_untrusted(tag: str, content: str, attrs: dict[str, str] | None = None) -> str:
    """Wrap untrusted text in XML delimiters and escape matching tag breakouts."""
    clean_tag = (tag or "").strip()
    safe_tag = clean_tag if _VALID_XML_NAME_RE.match(clean_tag) else "untrusted"

    attr_parts: list[str] = []
    if attrs:
        for raw_key, raw_val in attrs.items():
            key = str(raw_key or "").strip()
            if not _VALID_XML_NAME_RE.match(key):
                continue
            escaped_val = html.escape(str(raw_val or ""), quote=True)
            attr_parts.append(f'{key}="{escaped_val}"')

    attr_str = f" {' '.join(attr_parts)}" if attr_parts else ""
    raw_content = str(content or "")

    full_tag_re = re.compile(
        rf"<(/?{re.escape(safe_tag)}(?:[\s/][^>]*)?)>",
        re.IGNORECASE,
    )
    escaped_content = full_tag_re.sub(r"&lt;\1&gt;", raw_content)

    partial_tag_re = re.compile(
        rf"<(/?{re.escape(safe_tag)}(?=[\s>/]|$))",
        re.IGNORECASE,
    )
    escaped_content = partial_tag_re.sub(r"&lt;\1", escaped_content)

    return f"<{safe_tag}{attr_str}>\n{escaped_content}\n</{safe_tag}>"


def detect_injection_signals(text: str) -> list[str]:
    """Return deduplicated, ordered prompt-injection signal labels found in text."""
    raw = str(text or "")
    if not raw.strip():
        return []
    signals: list[str] = []
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(raw) and label not in signals:
            signals.append(label)
    return signals


def is_direct_override_attack(query: str) -> tuple[bool, list[str]]:
    """Return (True, signals) when query exhibits direct override/exfiltration/jailbreak intent."""
    signals = detect_injection_signals(query)
    blocking = [sig for sig in signals if sig in _BLOCKING_SIGNALS]
    if blocking:
        return True, blocking
    return False, []
