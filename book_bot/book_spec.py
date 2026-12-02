from __future__ import annotations

import re
from typing import Optional

from book_bot.models import TARGET_ISBN_DIGITS

STOP_KEYWORDS: tuple[str, ...] = (
    "dvd",
    "blu-ray",
    "bluray",
    "мультфильм",
    "фильм",
    "film",
    "soundtrack",
    "винил",
    "vinyl",
    "cd ",
    "audiokniha",
    "audiobook",
    "аудиокнига",
    "funko",
    "кукла",
    "лялька",
    "doll",
    "фигурк",
    "figurine",
    "брелок",
    "bagcharm",
    "keychain",
    "naszyjnik",
    "bransoletka",
    "kolczyki",
    "wisiorek",
    "наклейк",
    "значок",
    "плакат",
    "постер",
    "poster",
    "подушка",
    "рюкзак",
    "раскраск",
    "футболка",
    "худи",
    "ковролин",
    "ковралан",
    "alpaki",
    "filiżanka",
    "korale",
    "читаем в оригинале",
    "уровень 4",
    "upper-intermediate",
    "крис ридделл",
    "ридделл",
    "riddell",
    "крейг расселл",
    "графический роман",
    "graphic novel",
    "manga",
    "комикс",
    "komiks",
    "на английском",
    "английский язык",
    "english edition",
    "language: french",
    "language: german",
    "language: spanish",
    "language: italian",
    "język angielski",
    "po angielsku",
    "po polsku",
)

EDITION_POSITIVE_HINTS: tuple[str, ...] = (
    "2009",
    "2010",
    "астрель",
    "кононенко",
    "224",
    "скрипторий",
    "sophia",
    "маккин",
    "mckean",
    "стране кошмаров",
    "мягк",
)

# Books on Russian/Belarusian/Ukrainian platforms by other authors titled "Каролина"
NON_GAIMAN_KAROLINA_HINTS: tuple[str, ...] = (
    "каролина черри",
    "черри",
    "кэролайн черри",
    "каролина козка",
    "błogosławiona karolina",
    "karolina na wsi",
    "каролина эррера",
    "каролина принцесса",
    "принцесса каролина",
    "королева каролина",
    "леди каролина",
    "каролина кляйн",
    "каролина эндрюс",
    "каролина павлова",
)


def normalize_isbn_digits(text: str) -> str:
    return re.sub(r"[^0-9xX]", "", text or "").upper()


def has_target_isbn(text: str) -> Optional[str]:
    digits = normalize_isbn_digits(text)
    for isbn in TARGET_ISBN_DIGITS:
        if isbn in digits:
            return isbn
    # Also check raw hyphenated forms in text
    for raw in ("978-5-17-059627-0", "978-5-271-24001-0"):
        if raw in (text or ""):
            return raw.replace("-", "")
    return None


def classify_book_listing(
    title: str,
    description: str = "",
    *,
    query_used: str = "",
    is_book_category: bool = False,
    allow_karolina_typo: bool = False,
    require_title_match: bool = False,
) -> tuple[bool, str, str]:
    """
    Evaluate whether a listing is a valid candidate for:
      Neil Gaiman - Коралина / Коралина в Стране Кошмаров
      (ISBN 978-5-17-059627-0 / 978-5-271-24001-0, AST/Astrel 2009-2010).

    Returns (accepted, match_level, reason).
    """
    combined = f"{title or ''} {description or ''}".strip()
    lower = combined.lower()
    title_lower = (title or "").lower()

    # 1. Exact ISBN match always wins (unless clearly a non-book item)
    matched_isbn = has_target_isbn(combined)
    if matched_isbn:
        return True, "EXACT_ISBN", f"Exact ISBN {matched_isbn}"

    # 2. Reject obvious non-book / wrong-edition items
    for bad in STOP_KEYWORDS:
        if bad in lower:
            return False, "REJECT", f"stop-word: {bad.strip()}"

    # Reject explicit modern reprint catalog cards (e.g. "Год выхода 2022")
    if re.search(r"год\s+(?:выхода|издания)\s*[:\-]?\s*20(?:1[3-9]|2[0-9])", lower):
        return False, "REJECT", "newer edition publication year"

    title_has_koralina = bool(
        re.search(r"(коралин[аеуы]|коралін[аеуи]|koralin[aey]|coralin[ea])", title_lower)
    )
    has_koralina = title_has_koralina or (
        not require_title_match
        and bool(re.search(r"(коралин[аеуы]|коралін[аеуи]|koralin[aey]|coralin[ea])", lower))
    )
    has_karolina = bool(re.search(r"каролин[аеуы]", lower))
    has_gaiman = bool(
        re.search(r"(гейман|gaiman|gejman|geiman|ніл\s+гейман|нил\s+гейман)", lower)
    )

    # Reject completely unrelated titles (e.g. OLX Poland fuzzy-matching Karolina)
    if not has_koralina and not (allow_karolina_typo and has_karolina):
        # Allow a rare case where seller wrote only "Нил Гейман" + "стране кошмаров"
        if not (has_gaiman and "кошмар" in lower):
            return False, "REJECT", "no Coraline/Koralina/Коралина title match"

    if has_karolina and not has_koralina:
        for bad_k in NON_GAIMAN_KAROLINA_HINTS:
            if bad_k in lower:
                return False, "REJECT", f"non-Gaiman Karolina ({bad_k})"
        if has_gaiman or any(h in lower for h in ("кошмар", "астрель", "аст", "2009", "2010", "кононенко")):
            return True, "TYPO_CANDIDATE", "Каролина typo + Gaiman/edition hint"
        if allow_karolina_typo and is_book_category:
            # Explicit user request: also monitor Avito Books section for 'Каролина'
            return True, "TYPO_CANDIDATE", "Каролина in Books section (check photo)"
        return False, "REJECT", "Каролина without Gaiman/book context"

    # Reject non-Russian editions on EU/PL/CZ platforms unless title/text has Cyrillic or Russian hint
    if "coraline" in title_lower and not re.search(r"[а-яё]", lower):
        if not any(
            h in lower
            for h in (
                "rosyjsk",
                "russisch",
                "russian",
                "russe",
                "rusų",
                "rus",
                "ast",
                "аст",
                "2009",
                "2010",
            )
        ):
            return False, "REJECT", "foreign-language Coraline without Russian marker"

    matched_hints = [h for h in EDITION_POSITIVE_HINTS if h in lower]
    if matched_hints:
        return True, "EDITION_HINT", f"hints: {', '.join(matched_hints[:4])}"

    if has_gaiman:
        return True, "CANDIDATE", "Коралина + Гейман/Gaiman (verify edition by photo)"

    if is_book_category or any(w in lower for w in ("книга", "книг", "knyga", "książka", "ksiazka", "buch", "book")):
        return True, "CANDIDATE", "Коралина in book context (verify edition)"

    return False, "REJECT", "insufficient book/author signals"
