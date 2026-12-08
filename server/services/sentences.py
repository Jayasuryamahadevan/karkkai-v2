from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from typing import Any

from server.services.spellcheck import spell_checker
from server.services.translation import translation_service, TranslationError

TOKEN_RE = re.compile(r"[஀-௿]+")


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


@lru_cache(maxsize=256)
def _roundtrip(text: str) -> tuple[str, str] | None:
    """Return (english, tamil_backtranslation) or None."""
    text = text.strip()
    if not text:
        return None
    try:
        en = translation_service.translate(text, "ta", "en")["translation"].strip()
        if not en:
            return None
        ta = translation_service.translate(en, "en", "ta")["translation"].strip()
        if not ta:
            return None
        return (en, ta)
    except (TranslationError, Exception):
        return None


def check(text: str, extra_words=None) -> dict[str, Any]:
    text = text or ""
    result = spell_checker.check(text, extra_words)
    issues = list(result.get("issues", []))

    # Sentence-level sugar: translation round-trip as a review suggestion.
    normalized = _normalize(text)
    if len(normalized.split()) >= 3:
        rt = _roundtrip(normalized)
        if rt:
            en, suggested = rt
            if suggested and suggested != normalized:
                # Highlight whole sentence as "review" with a suggested rewrite.
                # Avoid duplicating an identical suggestion.
                if not any(i.get("kind") == "grammar" for i in issues):
                    issues.append(
                        {
                            "id": "grammar-0",
                            "kind": "grammar",
                            "severity": "review",
                            "word": normalized,
                            "start": 0,
                            "end": len(text),
                            "suggestions": [suggested],
                            "message": "Possible rewrite suggested by round-trip translation. Review before using.",
                        }
                    )
            result["translation"] = en
            result["suggested"] = suggested

    result["issues"] = issues[:120]
    result["stats"]["total"] = len(result["issues"])
    if "translation" in result:
        result["engine"] = "google"
    return result
