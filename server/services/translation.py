from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from typing import Any

import requests

from server.config import (
    MYMEMORY_EMAIL,
    TRANSLATE_TIMEOUT,
    TRANSLATION_ENGINE,
)
from server.utils import (
    TTLCache,
    detect_source_lang,
    group_chunks,
    split_paragraphs,
    split_sentences,
    validate_lang,
)

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PROVIDER_LABELS = {
    "google": "Google Translate",
    "mymemory": "MyMemory",
}


class TranslationError(RuntimeError):
    pass


class TranslationService:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json,text/plain,*/*",
                "Accept-Language": "en-US,en;q=0.9,ta;q=0.8",
            }
        )
        self.cache = TTLCache(ttl_seconds=6 * 3600, max_items=512)
        self._rpc_lock = threading.Lock()
        self._rpc_sid: str | None = None
        self._rpc_bl: str | None = None
        self._rpc_tokens_at = 0.0

    # ----------------------------------------------------------------- public
    def translate(
        self,
        text: str,
        source: str = "auto",
        target: str = "ta",
        engine: str | None = None,
    ) -> dict[str, Any]:
        text = (text or "").strip()
        if not text:
            raise ValueError("Text is empty")
        source = validate_lang(source, allow_auto=True)
        target = validate_lang(target)
        if source != "auto" and source.lower() == target.lower():
            return {
                "translation": text,
                "source_lang": source,
                "target_lang": target,
                "engine": "none",
                "engine_label": "Same language",
                "latency_ms": 0,
                "cached": False,
                "warnings": [],
            }

        preferred = (engine or TRANSLATION_ENGINE or "auto").strip().lower()
        if preferred not in {"auto", "google", "mymemory"}:
            preferred = "auto"

        cache_key = (
            preferred,
            source.lower(),
            target.lower(),
            hashlib.sha256(text.encode("utf-8")).hexdigest(),
        )
        cached = self.cache.get(cache_key)
        if cached is not None:
            result = dict(cached)
            result["cached"] = True
            result["latency_ms"] = 0
            return result

        started = time.perf_counter()
        detected = source
        if source == "auto":
            detected = detect_source_lang(text)

        providers = self._provider_order(preferred)
        warnings: list[str] = []
        last_error: Exception | None = None
        result: dict[str, Any] | None = None
        used_provider = ""
        for index, provider in enumerate(providers):
            try:
                if source == "auto" and provider == "google":
                    translated, detected_by_provider = self._google(text, "auto", target)
                    if detected_by_provider:
                        detected = detected_by_provider
                else:
                    translated = self._translate_with(provider, text, detected, target)
                if not translated.strip():
                    raise TranslationError("The provider returned an empty translation")
                used_provider = provider
                result = {"translation": translated}
                break
            except Exception as exc:  # provider failures are expected; try next
                logger.warning("Translation provider %s failed: %s", provider, exc)
                last_error = exc
                if index == len(providers) - 1:
                    break
                warnings.append(
                    f"{PROVIDER_LABELS.get(provider, provider)} was unavailable; using a fallback."
                )

        if result is None:
            raise TranslationError(
                "Translation failed. Check your internet connection and try again."
            ) from last_error

        response = {
            "translation": result["translation"].strip(),
            "source_lang": detected,
            "target_lang": target,
            "engine": used_provider,
            "engine_label": PROVIDER_LABELS.get(used_provider, used_provider),
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "cached": False,
            "warnings": warnings,
        }
        self.cache.set(cache_key, response)
        return response

    def status(self) -> dict[str, Any]:
        return {
            "available": {
                "google": True,
                "mymemory": True,
            },
            "preferred": TRANSLATION_ENGINE,
            "labels": PROVIDER_LABELS,
        }

    # -------------------------------------------------------------- providers
    def _provider_order(self, preferred: str) -> list[str]:
        if preferred == "mymemory":
            return ["mymemory", "google"]
        return ["google", "mymemory"]

    def _translate_with(
        self, provider: str, text: str, source: str, target: str
    ) -> str:
        if provider == "google":
            translated, _ = self._google(text, source, target)
            return translated
        if provider == "mymemory":
            return self._mymemory(text, source, target)
        raise TranslationError(f"Unknown translation provider: {provider}")

    def _google(
        self, text: str, source: str, target: str
    ) -> tuple[str, str | None]:
        """Translate exactly the way translate.google.com does.

        The web app calls the ``MkEWBc`` batchexecute RPC. Using that same RPC
        (with a session token scraped from the page) gives the same model and
        the same output as the browser. The Chrome-extension endpoint and the
        legacy translate_a/single endpoint are kept as fallbacks.
        """
        last_error: Exception | None = None
        try:
            translated, detected = self._google_webapp(text, source, target)
            if translated.strip():
                return translated, detected
        except Exception as exc:
            last_error = exc
            logger.info("Google webapp endpoint failed: %s", exc)

        try:
            translated, detected = self._google_clients5(text, source, target)
            if translated.strip():
                return translated, detected
            last_error = TranslationError("Google returned no text")
        except Exception as exc:
            last_error = exc
            logger.info("Google clients5 endpoint failed: %s", exc)

        params = {
            "client": "at",
            "sl": source,
            "tl": target,
            "hl": "en",
            "dt": "t",
        }
        for attempt in range(2):
            try:
                response = self.session.post(
                    "https://translate.google.com/translate_a/single",
                    params=params,
                    data={"q": text},
                    timeout=TRANSLATE_TIMEOUT,
                )
                if response.status_code != 200:
                    raise TranslationError(f"Google HTTP {response.status_code}")
                data = response.json()
                segments = data[0] if isinstance(data, list) and data else []
                translated = "".join(
                    str(seg[0])
                    for seg in segments
                    if isinstance(seg, list) and seg and seg[0]
                )
                detected = None
                if len(data) > 2 and isinstance(data[2], str):
                    detected = data[2]
                if translated.strip():
                    return translated, detected
                raise TranslationError("Google returned no text")
            except Exception as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(0.2)

        raise TranslationError(f"Google Translate failed: {last_error}")

    def _google_webapp(
        self, text: str, source: str, target: str
    ) -> tuple[str, str | None]:
        for attempt in range(2):
            sid, bl = self._rpc_tokens(force=attempt > 0)
            try:
                return self._mkewbc_call(text, source, target, sid, bl)
            except Exception:
                if attempt == 0:
                    continue
                raise
        raise TranslationError("Google webapp request failed")

    def _rpc_tokens(self, force: bool = False) -> tuple[str, str]:
        now = time.time()
        with self._rpc_lock:
            if (
                not force
                and self._rpc_sid
                and self._rpc_bl
                and now - self._rpc_tokens_at < 20 * 60
            ):
                return self._rpc_sid, self._rpc_bl

            response = self.session.get(
                "https://translate.google.com/?sl=auto&tl=ta&op=translate",
                timeout=TRANSLATE_TIMEOUT,
            )
            if response.status_code != 200:
                raise TranslationError(f"Google page HTTP {response.status_code}")
            html = response.text
            sid = re.search(r'"FdrFJe":"(-?\d+)"', html)
            bl = re.search(r'"cfb2h":"([^"]+)"', html)
            if not sid or not bl:
                raise TranslationError("Could not read Google session tokens")

            self._rpc_sid = sid.group(1)
            self._rpc_bl = bl.group(1)
            self._rpc_tokens_at = now
            return self._rpc_sid, self._rpc_bl

    def _mkewbc_call(
        self, text: str, source: str, target: str, sid: str, bl: str
    ) -> tuple[str, str | None]:
        payload = json.dumps(
            [[text, source, target, 1, None, 2], []], ensure_ascii=False
        )
        freq = json.dumps(
            [[["MkEWBc", payload, None, "generic"]]], ensure_ascii=False
        )
        response = self.session.post(
            (
                "https://translate.google.com/_/TranslateWebserverUi/data/"
                "batchexecute"
            ),
            params={
                "rpcids": "MkEWBc",
                "source-path": "/",
                "f.sid": sid,
                "bl": bl,
                "hl": "en",
                "soc": "1",
            },
            data={"f.req": freq},
            headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "X-Same-Domain": "1",
            },
            timeout=TRANSLATE_TIMEOUT,
        )
        if response.status_code != 200:
            raise TranslationError(f"Google RPC HTTP {response.status_code}")

        start = response.text.find('[["wrb.fr"')
        if start < 0:
            raise TranslationError("Google RPC returned an unexpected response")
        outer, _ = json.JSONDecoder().raw_decode(response.text[start:])

        inner_payload: str | None = None
        for item in outer:
            if (
                isinstance(item, list)
                and len(item) >= 3
                and item[1] == "MkEWBc"
                and isinstance(item[2], str)
            ):
                inner_payload = item[2]
                break
        if inner_payload is None:
            raise TranslationError("Google RPC returned no translation")

        data = json.loads(inner_payload)
        detected = None
        if (
            isinstance(data, list)
            and data
            and isinstance(data[0], list)
            and len(data[0]) > 2
            and isinstance(data[0][2], str)
        ):
            detected = data[0][2]

        groups = []
        if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
            groups = data[1][0] if data[1] else []

        translated = ""
        for group in groups:
            if not (
                isinstance(group, list)
                and len(group) > 5
                and isinstance(group[5], list)
            ):
                continue
            for segment in group[5]:
                if not (
                    isinstance(segment, list)
                    and segment
                    and isinstance(segment[0], str)
                ):
                    continue
                part = segment[0]
                if (
                    translated
                    and part
                    and not part[0].isspace()
                    and not translated[-1].isspace()
                ):
                    translated += " "
                translated += part

        if not translated.strip():
            raise TranslationError("Google RPC returned no text")
        return translated, detected

    def _google_clients5(
        self, text: str, source: str, target: str
    ) -> tuple[str, str | None]:
        if len(text) <= 4500:
            chunks = [text]
        else:
            chunks = group_chunks(split_sentences(text), 4500) or [text[:4500]]
        parts: list[str] = []
        detected: str | None = None
        for chunk in chunks:
            response = self.session.get(
                "https://clients5.google.com/translate_a/t",
                params={
                    "client": "dict-chrome-ex",
                    "sl": source,
                    "tl": target,
                    "q": chunk,
                },
                timeout=TRANSLATE_TIMEOUT,
            )
            if response.status_code != 200:
                raise TranslationError(f"Google HTTP {response.status_code}")
            translated, lang = self._parse_clients5(response.json())
            if translated.strip():
                parts.append(translated)
            if lang and not detected:
                detected = lang
        return " ".join(parts), detected

    def _parse_clients5(self, data: Any) -> tuple[str, str | None]:
        """Parse the dict-chrome-ex payload.

        With sl=auto Google answers ``[[translation, "en"]]`` instead of the
        plain ``[translation]`` it sends for a fixed source language, so the
        language code must never be joined into the translated text.
        """
        if isinstance(data, str):
            return data, None
        if isinstance(data, dict):
            for key in ("translatedText", "translation", "text"):
                value = data.get(key)
                if isinstance(value, str):
                    return value, None
            return "", None
        if not isinstance(data, list):
            return "", None

        texts: list[str] = []
        detected: str | None = None
        for item in data:
            if isinstance(item, str):
                texts.append(item)
            elif isinstance(item, list) and item:
                if isinstance(item[0], str):
                    texts.append(item[0])
                if (
                    len(item) > 1
                    and isinstance(item[1], str)
                    and re.fullmatch(r"[a-z]{2,3}(?:-[A-Za-z]{2,8})?", item[1])
                ):
                    detected = item[1]
        return "".join(texts), detected

    def _mymemory(self, text: str, source: str, target: str) -> str:
        if source == "auto":
            source = detect_source_lang(text)
        results: list[str] = []
        for chunk in group_chunks(split_sentences(text), 450):
            params = {
                "q": chunk,
                "langpair": f"{source}|{target}",
                "mt": "1",
            }
            if MYMEMORY_EMAIL:
                params["de"] = MYMEMORY_EMAIL
            response = self.session.get(
                "https://api.mymemory.translated.net/get",
                params=params,
                timeout=TRANSLATE_TIMEOUT,
            )
            if response.status_code != 200:
                raise TranslationError(f"MyMemory HTTP {response.status_code}")
            payload = response.json()
            if str(payload.get("responseStatus")) != "200":
                raise TranslationError(payload.get("responseDetails") or "MyMemory error")
            translated = (payload.get("responseData") or {}).get("translatedText") or ""
            if not translated:
                raise TranslationError("MyMemory returned no text")
            results.append(translated)
        return " ".join(results)


# ------------------------------------------------------------------ helpers
def chunk_for_translation(text: str, max_len: int = 1800) -> list[str]:
    """Return chunks that preserve paragraph boundaries where possible."""
    paragraphs = split_paragraphs(text)
    chunks: list[str] = []
    for paragraph in paragraphs:
        if not paragraph:
            chunks.append("")
            continue
        if len(paragraph) <= max_len:
            chunks.append(paragraph)
            continue
        sentence_chunks = group_chunks(split_sentences(paragraph), max_len)
        chunks.extend(sentence_chunks or [paragraph[:max_len]])
    return chunks


translation_service = TranslationService()
