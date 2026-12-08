from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import requests

from server.config import DATA_DIR
from server.utils import is_tamil_word, tamil_ratio

CACHE_PATH = DATA_DIR / "online_dictionary.json"

_PROXY = os.getenv("DICTIONARY_PROXY", "").strip()
PROXIES = {"http": _PROXY, "https": _PROXY} if _PROXY else None

_WIKTIONARY = "https://en.wiktionary.org/w/api.php"
_GOOGLE_TRANSLATE = "https://translate.googleapis.com/translate_a/single"


class DictionaryEnrichment:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._pending: set[str] = set()
        self._load()

    def _load(self) -> None:
        if CACHE_PATH.exists():
            try:
                data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._entries = {str(k).lower(): v for k, v in data.items() if isinstance(v, dict)}
            except Exception:
                self._entries = {}

    def _persist(self) -> None:
        try:
            tmp = CACHE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._entries, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(CACHE_PATH)
        except Exception:
            pass

    def get(self, word: str) -> dict[str, Any] | None:
        key = (word or "").strip().lower()
        if not key:
            return None
        with self._lock:
            return self._entries.get(key)

    def get_or_schedule(self, word: str) -> dict[str, Any] | None:
        key = (word or "").strip().lower()
        if not key:
            return None
        with self._lock:
            if key in self._entries:
                return self._entries[key]
            if key in self._pending:
                return None
            self._pending.add(key)
        threading.Thread(target=self._fetch_and_store, args=(word.strip(),), daemon=True).start()
        return None

    def fetch_sync(self, word: str, timeout: float = 6.0) -> dict[str, Any] | None:
        key = (word or "").strip().lower()
        cached = self.get(word)
        if cached:
            return cached
        thread = threading.Thread(target=self._fetch_and_store, args=(word.strip(),), daemon=True)
        thread.start()
        thread.join(timeout)
        return self.get(word)

    def _fetch_and_store(self, word: str) -> None:
        key = (word or "").strip().lower()
        try:
            entry = self._build_entry(word.strip())
        except Exception:
            entry = None
        with self._lock:
            if entry:
                self._entries[key] = entry
                self._persist()
                try:
                    from server.services.lexicon import get_lexicon
                    lex = get_lexicon()
                    if entry.get("ta") and entry["ta"] not in lex.word_set:
                        lex.word_set.add(entry["ta"])
                        lex.words.append(entry["ta"])
                        lex.sorted_words = sorted(lex.word_set)
                except Exception:
                    pass
            self._pending.discard(key)

    def _build_entry(self, word: str) -> dict[str, Any] | None:
        if not word:
            return None
        is_ta = is_tamil_word(word) or tamil_ratio(word) >= 0.1

        en_glosses: list[str] = []
        synonyms: list[str] = []
        ta_word = word
        example_ta = None
        example_en = None

        if is_ta:
            try:
                res = _google_translate(word, "ta", "en")
                if res:
                    en_glosses.append(res)
            except Exception:
                pass
        else:
            try:
                res = _google_translate(word, "en", "ta")
                if res:
                    ta_word = res.split("\n")[0].strip() or ta_word
                    en_glosses.append(word)
            except Exception:
                pass

        try:
            glosses, syns, ex = _wiktionary(word if is_ta else ta_word)
            for g in glosses:
                if g not in en_glosses:
                    en_glosses.append(g)
            synonyms.extend(s for s in syns if s not in synonyms)
            if ex and not example_ta:
                example_ta, example_en = ex
        except Exception:
            pass

        if not en_glosses:
            en_glosses = [word]

        entry = {
            "ta": ta_word,
            "en": en_glosses[:5],
            "category": "online",
            "synonyms": synonyms[:8],
            "frequency": {"zipf": 0.0, "rank": None, "common": False},
            "source": "online (Wiktionary + translate)",
        }
        if example_ta:
            entry["example"] = example_ta
        if example_en:
            entry["example_en"] = example_en
        return entry


def _google_translate(text: str, src: str, tgt: str) -> str:
    params = {"client": "gtx", "sl": src, "tl": tgt, "dt": "t", "q": text}
    resp = requests.get(
        _GOOGLE_TRANSLATE,
        params=params,
        timeout=6,
        proxies=PROXIES,
        headers={"User-Agent": "Karkkai/1.0"},
    )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list) and data and isinstance(data[0], list):
        chunks = [item[0] for item in data[0] if isinstance(item, list) and item]
        return "".join(chunks).strip()
    return ""


def _wiktionary(title: str):
    if not title:
        return [], [], None
    params = {
        "action": "query",
        "prop": "extracts",
        "explaintext": "true",
        "exintro": "true",
        "format": "json",
        "titles": title,
    }
    resp = requests.get(_WIKTIONARY, params=params, timeout=6, proxies=PROXIES, headers={"User-Agent": "Karkkai/1.0"})
    resp.raise_for_status()
    data = resp.json()
    pages = data.get("query", {}).get("pages", {})
    glosses: list[str] = []
    for page in pages.values():
        if page.get("missing"):
            continue
        text = (page.get("extract") or "").strip()
        if not text:
            continue
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        for ln in lines[:4]:
            if len(ln) > 180:
                ln = ln[:177] + "..."
            if ln not in glosses:
                glosses.append(ln)
    return glosses[:4], [], None


_enrichment = None


def get_enrichment() -> DictionaryEnrichment:
    global _enrichment
    if _enrichment is None:
        _enrichment = DictionaryEnrichment()
    return _enrichment
