"""Flag OCR text that carries characters a subtitle should never contain.

The recogniser can glue background letters onto a caption ("LHHTJH贴纸啊光"),
emit replacement glyphs, or return kana when the Chinese model was selected.
These readings stay in ``groups.json``, but they are also collected into
``ocr_suspects.jsonl`` and logged, so a bad episode is easy to find without
reading every frame.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from creator_agent.subtitle_extractor.ocr import normalize_language

_COMMON_RANGES = (
    (0x0020, 0x007E),  # printable ASCII
    (0x00A0, 0x024F),  # Latin-1 supplement and Latin extended A/B
    (0x2010, 0x205E),  # dashes, quotes, ellipsis, primes
    (0x3000, 0x303F),  # CJK punctuation (、。「」『』【】…)
    (0xFF01, 0xFF60),  # fullwidth ASCII forms
    (0xFFE0, 0xFFE6),  # fullwidth currency/symbol variants
)
_LANGUAGE_RANGES = {
    "japan": (
        (0x3040, 0x309F),  # hiragana
        (0x30A0, 0x30FF),  # katakana (includes ー and ・)
        (0x31F0, 0x31FF),  # katakana phonetic extensions
        (0x3400, 0x4DBF),  # CJK extension A
        (0x4E00, 0x9FFF),  # CJK unified ideographs
        (0xF900, 0xFAFF),  # CJK compatibility ideographs
        (0xFF61, 0xFF9F),  # halfwidth katakana
    ),
    "ch": (
        (0x3400, 0x4DBF),
        (0x4E00, 0x9FFF),
        (0xF900, 0xFAFF),
    ),
    "korean": (
        (0x1100, 0x11FF),  # hangul jamo
        (0x3130, 0x318F),  # hangul compatibility jamo
        (0xAC00, 0xD7AF),  # hangul syllables
        (0x3400, 0x4DBF),  # hanja
        (0x4E00, 0x9FFF),
    ),
}
# Symbols that legitimately appear inside subtitles but sit outside the ranges.
_ALLOWED_SYMBOLS = frozenset("♪♫♬♩★☆♡♥〇◦※→←↑↓⇒⇔～ー・・©®™°±×÷・")
_CJK = re.compile("[぀-ヿ㐀-䶿一-鿿가-힯]")
_LATIN_RUN = re.compile(r"[A-Za-z]{4,}")
_VOWELS = frozenset("aeiouAEIOU")


@dataclass(frozen=True)
class TextAudit:
    reasons: tuple[str, ...]
    characters: tuple[str, ...]

    @property
    def suspect(self) -> bool:
        return bool(self.reasons)


def _in_ranges(codepoint: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(low <= codepoint <= high for low, high in ranges)


def _allowed(codepoint: int, language: str) -> bool:
    if chr(codepoint) in _ALLOWED_SYMBOLS:
        return True
    if _in_ranges(codepoint, _COMMON_RANGES):
        return True
    return _in_ranges(codepoint, _LANGUAGE_RANGES.get(language, ()))


def _suspicious_latin_run(text: str) -> bool:
    """A vowel-less Latin blob touching CJK is background noise, not a word."""
    for match in _LATIN_RUN.finditer(text):
        run = match.group()
        if len(run) > 12 or set(run) & _VOWELS:
            continue
        before = text[match.start() - 1] if match.start() > 0 else ""
        after = text[match.end()] if match.end() < len(text) else ""
        if _CJK.match(before) or _CJK.match(after):
            return True
    return False


def audit_text(text: str, language: str, limit: int = 8) -> TextAudit:
    """Return the reasons ``text`` looks wrong and the offending code points."""
    if not text:
        return TextAudit((), ())
    language = normalize_language(language) if language.strip() else "japan"
    reasons: list[str] = []
    characters: list[str] = []
    for char in text:
        codepoint = ord(char)
        category = unicodedata.category(char)
        if category == "Co":
            reason = "private_use"
        elif char == chr(0xFFFD):
            reason = "replacement_char"
        elif category in {"Cc", "Cf", "Cs", "Cn"}:
            reason = "control_char"
        elif not _allowed(codepoint, language):
            reason = "unexpected_chars"
        else:
            continue
        if reason not in reasons:
            reasons.append(reason)
        label = f"U+{codepoint:04X}"
        if label not in characters and len(characters) < limit:
            characters.append(label)
    if _suspicious_latin_run(text):
        reasons.append("suspicious_latin_run")
    return TextAudit(tuple(reasons), tuple(characters))
