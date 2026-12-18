"""Keyword relevance scoring so non-AI items never become academy tutorials."""

from __future__ import annotations

import re

_TERMS = [
    r"\bai\b", r"\bllms?\b", r"\bgpt[-\s]?\d*\b", r"\bclaude\b", r"\banthropic\b",
    r"\bopenai\b", r"\bgemini\b", r"\bmistral\b", r"\bllama\b", r"\bdeepseek\b",
    r"\btransformers?\b", r"\bneural\b", r"machine learning", r"deep learning",
    r"\bml\b", r"\bagent(?:s|ic)?\b", r"\brag\b", r"\bembeddings?\b", r"fine[-\s]?tun",
    r"\bprompt(?:s|ing)?\b", r"\bdiffusion\b", r"\bcopilot\b", r"hugging\s?face",
    r"\blangchain\b", r"\bmcp\b", r"model context protocol", r"vector (?:database|search|store)",
    r"\binference\b", r"generative", r"\bchatbots?\b", r"\bcodex\b", r"\bcursor\b",
]
_PATTERNS = [re.compile(t, re.IGNORECASE) for t in _TERMS]
_AWESOME = re.compile(r"(^|[/\s])awesome[-_]", re.IGNORECASE)


def relevance_score(*texts: str) -> float:
    """Number of distinct AI terms found across the given texts."""
    blob = " ".join(t for t in texts if t)
    return float(sum(1 for p in _PATTERNS if p.search(blob)))


def is_awesome_list(title: str = "", url: str = "") -> bool:
    return bool(_AWESOME.search(title or "") or _AWESOME.search(url or ""))


def is_ai_relevant(*texts: str, min_score: float = 1.0) -> bool:
    return relevance_score(*texts) >= min_score
