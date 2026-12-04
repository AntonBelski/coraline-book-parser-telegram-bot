from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from book_bot.models import TARGET_ISBN_DIGITS

ORIGINAL_EDITION_FACTS: dict[str, str] = {
    "title": "Коралина в Стране Кошмаров / Коралина",
    "author": "Нил Гейман (Neil Gaiman)",
    "isbns": "978-5-17-059627-0 (АСТ) / 978-5-271-24001-0 (Астрель)",
    "publishers": "АСТ, Астрель, Скрипторий 2003 (Mainstream)",
    "years": "2009 (7500 / 3000 экз.), доп. тираж 2010 (5000 экз.)",
    "series_cover": "Кино / кинообложка (Sophia Quach), ч/б илл. Дэйва Маккина",
    "binding": "Мягкая обложка",
    "pages": "219–224 стр.",
    "format": "70×90/16 (170×215 мм / 165×210 мм), серая/офсетная бумага",
    "translator": "Елена Кононенко",
    "language": "Русский",
}

_CYRILLIC_CHECK_RE = re.compile(r"[А-Яа-яЁё]")
_MIXED_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+")
_HOMOGLYPH_TABLE = str.maketrans(
    "AaBbCcEeHhKkMmOoPpTtXxYy",
    "АаВвСсЕеНнКкМмОоРрТтХхУу",
)


def _normalize_cyrillic_homoglyphs(text: str) -> str:
    """Convert Latin lookalikes inside Cyrillic words back to Cyrillic letters."""
    if not text:
        return ""
    return _MIXED_WORD_RE.sub(
        lambda m: (
            m.group(0).translate(_HOMOGLYPH_TABLE)
            if _CYRILLIC_CHECK_RE.search(m.group(0))
            else m.group(0)
        ),
        text,
    )


ALWAYS_REJECT_MERCH_KEYWORDS: tuple[str, ...] = (
    "dvd",
    "blu-ray",
    "bluray",
    "soundtrack",
    "винил",
    "vinyl",
    "cd ",
    "audiokniha",
    "audiobook",
    "аудиокнига",
    "funko",
    "тип: игрушки",
    "мягкая игрушка",
    "bagcharm",
    "keychain",
    "naszyjnik",
    "bransoletka",
    "kolczyki",
    "wisiorek",
    "ковролин",
    "ковралан",
    "alpaki",
    "filiżanka",
    "korale",
    "цифровая книга",
    "цифровой",
    "электронная книга",
    "электронный вариант",
    "в электронном виде",
    "электронная версия",
    "ebook",
    "e-book",
    "epub",
    "fb2",
    "mobi",
    "литрес",
)

CONTEXTUAL_MERCH_KEYWORDS: tuple[str, ...] = (
    "мультфильм",
    "фильм",
    "film",
    "кукла",
    "лялька",
    "doll",
    "фигурк",
    "figurine",
    "игрушк",
    "брелок",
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
)

NON_BOOK_TOY_OR_MERCH_KEYWORDS: tuple[str, ...] = (
    ALWAYS_REJECT_MERCH_KEYWORDS + CONTEXTUAL_MERCH_KEYWORDS
)

STOP_KEYWORDS: tuple[str, ...] = (
    "читаем в оригинале",
    "билингва",
    "метод чтения",
    "уровень 4",
    "upper-intermediate",
    "крейг расселл",
    "p. craig russell",
    "графический роман",
    "graphic novel",
    "manga",
    "комикс",
    "komiks",
    "книга на английском",
    "на английском",
    "английский язык",
    "english edition",
    "in english",
    "українською",
    "на украинском",
    "тверда обкладинка",
    "tajna ogledala",
    "tajemnicze drzwi",
    "kniha koralina",
    "language: french",
    "language: german",
    "language: spanish",
    "language: italian",
    "język angielski",
    "język polski",
    "po angielsku",
    "po polsku",
    "на польском",
    "auf deutsch",
    "en français",
)


def _has_non_negated_riddell(lower: str) -> bool:
    """Return True if Chris Riddell is referenced as illustrator (ignore negations like 'не Крис Ридделл')."""
    for m in re.finditer(
        r"(?:(?:крис[ауо]?|кріс[ауо]?|chris)\s+)?(?:ридделл?|рідделл?|riddell)",
        lower,
    ):
        prefix = lower[max(0, m.start() - 28):m.start()]
        if re.search(
            r"(?:^|[\s(\[«\"'—–-])(?:не|без(?:\s+илл\w*)?|кроме|not|no|nie|ohne)\s+$",
            prefix,
        ):
            continue
        return True
    return False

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

PROBABILITY_LABELS_RU: dict[str, str] = {
    "VERY_HIGH": "ОЧЕНЬ ВЫСОКАЯ",
    "HIGH": "ВЫСОКАЯ",
    "MEDIUM": "СРЕДНЯЯ",
    "LOW": "НИЗКАЯ",
}


@dataclass
class ProbabilityResult:
    accepted: bool
    level: str  # VERY_HIGH | HIGH | MEDIUM | LOW | REJECT
    label_ru: str
    score: int
    positive_signals: list[str] = field(default_factory=list)
    negative_signals: list[str] = field(default_factory=list)
    reason: str = ""
    match_level: str = "CANDIDATE"  # EXACT_ISBN | EDITION_HINT | CANDIDATE | TYPO_CANDIDATE | REJECT


def normalize_isbn_digits(text: str) -> str:
    return re.sub(r"[^0-9xX]", "", text or "").upper()


def has_target_isbn(text: str) -> Optional[str]:
    digits = normalize_isbn_digits(text)
    for isbn in TARGET_ISBN_DIGITS:
        if isbn in digits:
            return isbn
    for raw in ("978-5-17-059627-0", "978-5-271-24001-0"):
        if raw in (text or ""):
            return raw.replace("-", "")
    return None


def find_other_isbn(text: str) -> Optional[str]:
    """Return a non-target 13-digit 978/979 ISBN found in `text`, if any."""
    if not text:
        return None
    for m in re.finditer(r"\b(97[89](?:[-\s]?\d){10})\b", text):
        digits = re.sub(r"[^0-9]", "", m.group(1))
        if len(digits) == 13 and digits not in TARGET_ISBN_DIGITS:
            return digits
    return None


def score_book_probability(
    title: str,
    description: str = "",
    *,
    query_used: str = "",
    is_book_category: bool = False,
    allow_karolina_typo: bool = False,
    require_title_match: bool = False,
) -> ProbabilityResult:
    """
    Score how likely a listing is the exact target AST/Astrel 2009-2010 edition of
    Neil Gaiman's 'Коралина' (ISBN 978-5-17-059627-0 / 978-5-271-24001-0).

    Thresholds:
      >= 75 -> VERY_HIGH (ОЧЕНЬ ВЫСОКАЯ)
      45-74 -> HIGH (ВЫСОКАЯ)
      20-44 -> MEDIUM (СРЕДНЯЯ)
      < 20  -> LOW (НИЗКАЯ)
    """
    norm_title = _normalize_cyrillic_homoglyphs(title or "")
    norm_desc = _normalize_cyrillic_homoglyphs(description or "")
    combined = f"{norm_title} {norm_desc}".strip()
    lower = combined.lower()
    title_lower = norm_title.lower()

    # Always reject discs/digital books/explicit toy categories regardless of context
    for merch_kw in ALWAYS_REJECT_MERCH_KEYWORDS:
        if merch_kw in lower:
            return ProbabilityResult(
                accepted=False,
                level="REJECT",
                label_ru="ОТКЛОНЕНО",
                score=0,
                reason=f"stop-word: {merch_kw.strip()}",
                match_level="REJECT",
            )

    # Reject if contextual merch words appear directly in the listing title
    for merch_kw in CONTEXTUAL_MERCH_KEYWORDS:
        if merch_kw in title_lower:
            return ProbabilityResult(
                accepted=False,
                level="REJECT",
                label_ru="ОТКЛОНЕНО",
                score=0,
                reason=f"stop-word: {merch_kw.strip()}",
                match_level="REJECT",
            )

    # In description, tolerate contextual merch words (e.g. "обложкой из мультфильма",
    # "киноартом (кукла Коралина)", "подарки: мягкий брелок") ONLY when clearly selling a book.
    has_title_book_word = bool(
        re.search(r"\b(книг[аиуе]?|повест[ьи]|издани[ея]|book|ksi[aą][zż]ka|buch|knyga)\b", title_lower)
    )
    has_desc_book_meta = bool(
        re.search(r"(вид книги|издательств|перепл[её]т|обложк[аиуе]|страниц|тираж|isbn|повест[ьи])", lower)
    )
    is_clearly_a_book = has_title_book_word or has_desc_book_meta
    if not is_clearly_a_book:
        for merch_kw in CONTEXTUAL_MERCH_KEYWORDS:
            if merch_kw in lower:
                return ProbabilityResult(
                    accepted=False,
                    level="REJECT",
                    label_ru="ОТКЛОНЕНО",
                    score=0,
                    reason=f"stop-word: {merch_kw.strip()}",
                    match_level="REJECT",
                )

    matched_isbn = has_target_isbn(combined)
    if matched_isbn:
        pos = [f"ISBN {matched_isbn}"]
        score = 98
        if re.search(r"\b(2009|2010)\b", lower):
            pos.append("год 2009/2010")
            score = 100
        if "астрель" in lower or "astrel" in lower:
            pos.append("изд. Астрель")
            score = 100
        if re.search(r"коралин|koralin|coralin", lower):
            pos.append("название «Коралина»")
        return ProbabilityResult(
            accepted=True,
            level="VERY_HIGH",
            label_ru=PROBABILITY_LABELS_RU["VERY_HIGH"],
            score=score,
            positive_signals=pos,
            reason=f"Exact ISBN {matched_isbn}",
            match_level="EXACT_ISBN",
        )

    other_isbn = find_other_isbn(combined)
    if other_isbn:
        return ProbabilityResult(
            accepted=False,
            level="REJECT",
            label_ru="ОТКЛОНЕНО",
            score=0,
            reason=f"wrong ISBN: {other_isbn}",
            match_level="REJECT",
        )

    for bad in STOP_KEYWORDS:
        if bad in lower:
            return ProbabilityResult(
                accepted=False,
                level="REJECT",
                label_ru="ОТКЛОНЕНО",
                score=0,
                reason=f"stop-word: {bad.strip()}",
                match_level="REJECT",
            )

    if _has_non_negated_riddell(lower):
        return ProbabilityResult(
            accepted=False,
            level="REJECT",
            label_ru="ОТКЛОНЕНО",
            score=0,
            reason="stop-word: крис ридделл",
            match_level="REJECT",
        )

    if re.search(r"год\s+(?:выхода|издания)\s*[:\-]?\s*20(?:1[3-9]|2[0-9])", lower):
        return ProbabilityResult(
            accepted=False,
            level="REJECT",
            label_ru="ОТКЛОНЕНО",
            score=0,
            reason="newer edition publication year",
            match_level="REJECT",
        )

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

    if not has_koralina and not (allow_karolina_typo and has_karolina):
        if not (has_gaiman and "кошмар" in lower):
            return ProbabilityResult(
                accepted=False,
                level="REJECT",
                label_ru="ОТКЛОНЕНО",
                score=0,
                reason="no Coraline/Koralina/Коралина title match",
                match_level="REJECT",
            )

    is_karolina_only = has_karolina and not has_koralina
    if is_karolina_only:
        for bad_k in NON_GAIMAN_KAROLINA_HINTS:
            if bad_k in lower:
                return ProbabilityResult(
                    accepted=False,
                    level="REJECT",
                    label_ru="ОТКЛОНЕНО",
                    score=0,
                    reason=f"non-Gaiman Karolina ({bad_k})",
                    match_level="REJECT",
                )
        if not (
            has_gaiman
            or any(h in lower for h in ("кошмар", "астрель", "аст", "2009", "2010", "кононенко"))
            or (allow_karolina_typo and is_book_category)
        ):
            return ProbabilityResult(
                accepted=False,
                level="REJECT",
                label_ru="ОТКЛОНЕНО",
                score=0,
                reason="Каролина without Gaiman/book context",
                match_level="REJECT",
            )

    if "coraline" in title_lower and not re.search(r"[а-яё]", lower):
        if not any(
            h in lower
            for h in ("rosyjsk", "russisch", "russian", "russe", "rusų", "rus", "ast", "аст", "2009", "2010")
        ):
            return ProbabilityResult(
                accepted=False,
                level="REJECT",
                label_ru="ОТКЛОНЕНО",
                score=0,
                reason="foreign-language Coraline without Russian marker",
                match_level="REJECT",
            )

    if not (
        is_karolina_only
        or has_gaiman
        or is_book_category
        or any(w in lower for w in ("книга", "книг", "knyga", "książka", "ksiazka", "buch", "book", "стране кошмаров"))
    ):
        return ProbabilityResult(
            accepted=False,
            level="REJECT",
            label_ru="ОТКЛОНЕНО",
            score=0,
            reason="insufficient book/author signals",
            match_level="REJECT",
        )

    # Compute additive probability score
    score = 0
    pos_signals: list[str] = []
    neg_signals: list[str] = []

    if is_karolina_only:
        if has_gaiman:
            score += 15
            pos_signals.append("«Каролина» + Гейман")
        else:
            score += 5
            pos_signals.append("опечатка «Каролина» в разделе Книги")
    else:
        if has_gaiman:
            score += 25
            pos_signals.append("Коралина + Гейман")
        else:
            score += 15
            pos_signals.append("Коралина (раздел книг)")

    has_2009_2010 = bool(re.search(r"\b(2009|2010)\b", lower))
    if has_2009_2010:
        score += 25
        pos_signals.append("год 2009/2010")

    if "астрель" in lower or "astrel" in lower:
        score += 25
        pos_signals.append("изд. Астрель")

    if any(k in lower for k in ("скрипторий", "sophia quach", "кинообложк", "movie tie-in", "серия кино")):
        score += 20
        pos_signals.append("серия Кино / кинообложка / Скрипторий")

    if any(k in lower for k in ("мягк", "paperback", "softcover", "покет")):
        score += 15
        pos_signals.append("мягкая обложка")

    if "стране кошмаров" in lower or "strane koshmarov" in lower:
        score += 15
        pos_signals.append("«в Стране Кошмаров»")

    if "кононенко" in lower or "kononenko" in lower:
        score += 15
        pos_signals.append("пер. Кононенко")

    if "маккин" in lower or "mckean" in lower:
        score += 15
        pos_signals.append("илл. Д. Маккина")

    if re.search(r"(?:киноарт|генри\s+селик|селика|кукольн\w*\s+мультфильм)", lower):
        score += 15
        pos_signals.append("кинообложка / мультфильм Г. Селика")

    if re.search(
        r"(?:тираж\w*\D{0,25}(?:7\s?500|5\s?000|3\s?000)|(?:7\s?500|5\s?000)\s*(?:экз|штук))",
        lower,
    ):
        score += 15
        pos_signals.append("тираж 7500/5000 экз.")

    if re.search(r"\b(219|220|224)\s*(?:с\.|стр|pages|p\.)", lower) or re.search(r"страниц\s*[:\-]?\s*(219|220|224)\b", lower):
        score += 15
        pos_signals.append("219–224 стр.")

    if re.search(r"(70[xх×]90/16|170[xх×]215|165[xх×]210)", lower):
        score += 15
        pos_signals.append("формат 70×90/16")

    if re.search(r"(?<![а-яa-z])(аст|ast)(?![а-яa-z])", lower):
        score += 10
        pos_signals.append("изд. АСТ")

    if any(k in lower for k in ("русск", "russian", "rosyjsk", "russisch", "russe")) and not re.search(r"[а-яё]{4,}", title_lower):
        score += 10
        pos_signals.append("указан русский язык")

    # Negative / conflicting signals
    if any(k in lower for k in ("твёрд", "тверд", "hardcover", "twarda oprawa", "gebunden")):
        score -= 25
        neg_signals.append("твёрдый переплёт")

    newer_years = re.findall(r"\b(20(?:1[2-9]|2[0-9]))\b", lower)
    if newer_years and not has_2009_2010:
        score -= 25
        neg_signals.append(f"упомянут год {newer_years[0]}")

    other_pages = re.search(r"\b(160|192|208|256|320)\s*(?:с\.|стр|pages|p\.)", lower)
    if other_pages:
        score -= 20
        neg_signals.append(f"другой объём ({other_pages.group(1)} стр.)")

    if re.search(
        r"(?:комплект\s+книг|набор\s+книг|книг[иа]?\s+комплект|книг[иа]?\s+набор|"
        r"\bлотом\b|\bсерия\s+книг\b|\bzestaw\b|\bpakiet\b|\b[2-9]x\b|\b[2-9]\s+книг[и]?\b)",
        lower,
    ):
        score -= 10
        neg_signals.append("комплект/лот из нескольких книг")

    score = max(5, min(95, score))

    if score >= 75:
        level = "VERY_HIGH"
    elif score >= 45:
        level = "HIGH"
    elif score >= 20:
        level = "MEDIUM"
    else:
        level = "LOW"

    if is_karolina_only:
        match_level = "TYPO_CANDIDATE"
    elif any(k in pos_signals for k in ("год 2009/2010", "изд. Астрель", "«в Стране Кошмаров»", "мягкая обложка", "пер. Кононенко", "илл. Д. Маккина")):
        match_level = "EDITION_HINT"
    else:
        match_level = "CANDIDATE"

    reason_parts = list(pos_signals)
    if neg_signals:
        reason_parts.append("минусы: " + ", ".join(neg_signals))
    reason = "; ".join(reason_parts) if reason_parts else "базовое совпадение"

    return ProbabilityResult(
        accepted=True,
        level=level,
        label_ru=PROBABILITY_LABELS_RU[level],
        score=score,
        positive_signals=pos_signals,
        negative_signals=neg_signals,
        reason=reason,
        match_level=match_level,
    )


def classify_book_listing(
    title: str,
    description: str = "",
    *,
    query_used: str = "",
    is_book_category: bool = False,
    allow_karolina_typo: bool = False,
    require_title_match: bool = False,
) -> tuple[bool, str, str]:
    """Backward-compatible wrapper around `score_book_probability`."""
    res = score_book_probability(
        title=title,
        description=description,
        query_used=query_used,
        is_book_category=is_book_category,
        allow_karolina_typo=allow_karolina_typo,
        require_title_match=require_title_match,
    )
    return res.accepted, res.match_level, res.reason
