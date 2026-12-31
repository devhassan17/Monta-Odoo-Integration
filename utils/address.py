# -*- coding: utf-8 -*-
import logging
import re

_logger = logging.getLogger(__name__)

_MONTH_NAMES_RE = re.compile(
    r"^(?:"
    # Dutch
    r"januari|februari|maart|april|mei|juni|juli|augustus|september|oktober|november|december|"
    # French / English / German
    r"janvier|f[eé]vrier|mars|avril|mai|juin|juillet|ao[uû]t|septembre|octobre|novembre|d[eé]cembre|"
    r"january|february|march|may|june|july|august|october|december|"
    r"januar|februar|m[aä]rz|juni|juli|oktober|dezember"
    r")",
    re.IGNORECASE,
)

_ORDINAL_RE = re.compile(r"^(?:\d{1,2}e|\d+(?:ste|de|st|nd|rd|th))$", re.IGNORECASE)
_LEADING_NR_PREFIX_RE = re.compile(r"^(?:nr\.?|no\.?|#)\s*(?=\d)", re.IGNORECASE)
_LEADING_SEP_RE = re.compile(r"^[\s\-/,.:;]+")
_TRAILING_PUNCT_RE = re.compile(r"[\s,;]+$")
_HAS_LETTER_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")
_RANGE_FOLLOWED_BY_NUM_RE = re.compile(r"^\d+\s*-\s*\d+\s+\d+")
_DUTCH_POSTCODE_START_RE = re.compile(r"^[1-9]\d{3}\s?[A-Za-z]{2}(?:$|[\s,;.\-/])")
_DUTCH_POSTCODE_ANY_RE = re.compile(r"(?:^|[\s,])([1-9]\d{3}\s?[A-Za-z]{2})(?:$|[\s,;])")
_PHONE_LIKE_RE = re.compile(
    r"^(?:(?:tel\.?|mob\.?|phone\.?|gsm\.?|t\.?|m\.?)\s*[:.]?\s*)?\+?[\d][\d\s().\-/]{5,}$",
    re.IGNORECASE,
)
_LEADING_KW_STREET_RE = re.compile(
    r"^(?P<num>\d+)\s+(?P<kw>bis|ter)[\s,]+(?P<street>.+)$",
    re.IGNORECASE,
)
_LEADING_NUM_STREET_RE = re.compile(
    r"^(?P<token>\d+(?:[-/][A-Za-z0-9]+|[A-Za-z][A-Za-z0-9/-]*)?)[\s,]+(?P<street>.+)$"
)
_ATTACHED_TRAILING_RE = re.compile(
    r"^(?P<street>[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ\s'.-]*[A-Za-zÀ-ÖØ-öø-ÿ]{2,})(?P<tail>\d.*)$"
)
_STRICT_NUM_TOKEN_RE = re.compile(
    r"^(?:nr\.?|no\.?|#)?\s*(?P<num>\d{1,5})(?:(?:\s*[-/]\s*[A-Za-z0-9]{1,6})|[A-Za-z][A-Za-z0-9/-]{0,5})?$",
    re.IGNORECASE,
)


def split_street_legacy(street, street2=""):
    """Exact pre-Step-7 splitter preserved for when use_improved_address_split is OFF."""
    full = (street or "") + " " + (street2 or "")
    full = full.strip()
    m = re.match(r"^(?P<street>.*?)[\s,]+(?P<number>\d+)(?P<suffix>\s*\w*)$", full)
    if m:
        return m.group("street").strip(), m.group("number").strip(), (m.group("suffix") or "").strip()
    return full, "", ""


def _clean_ws(value):
    return re.sub(r"\s+", " ", (value or "").strip())


def _norm_cmp(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _has_letters(value):
    return bool(_HAS_LETTER_RE.search(value or ""))


def _is_year(num_str):
    return bool(num_str and num_str.isdigit() and len(num_str) == 4 and 1900 <= int(num_str) <= 2099)


def _is_phone_like(text):
    """Return True if text looks like a phone number (>= 6 digits, no real address words)."""
    s = _clean_ws(text)
    if not s:
        return False
    digits = re.sub(r"\D", "", s)
    if len(digits) < 6:
        return False
    return bool(_PHONE_LIKE_RE.match(s))


def _is_dutch_postcode_tail(tail):
    return bool(tail and _DUTCH_POSTCODE_START_RE.match(tail.strip()))


def _is_ordinal_token(token):
    return bool(token and _ORDINAL_RE.match(token.strip()))


def _is_date_month_pair(num_str, rest_after_num):
    """Return True if `num_str` (1-31) is followed by a month name (e.g. '18 Septemberplein', '5 Meistraat', '8 mai')."""
    if not num_str or not num_str.isdigit():
        return False
    day = int(num_str)
    if not (1 <= day <= 31):
        return False
    after = (rest_after_num or "").lstrip(" ")
    if not after:
        return False
    m_word = re.match(r"^([A-Za-zÀ-ÖØ-öø-ÿ]+)", after)
    if not m_word:
        return False
    return bool(_MONTH_NAMES_RE.match(m_word.group(1)))


def _is_valid_positive_number(num_str, allow_long=False):
    if not num_str or not num_str.isdigit():
        return False
    if int(num_str) <= 0:
        return False
    if not allow_long and len(num_str) > 5:
        return False
    return True


def _normalize_addition(raw):
    text = _clean_ws(raw)
    if not text:
        return ""
    text = _LEADING_SEP_RE.sub("", text).strip()
    text = _TRAILING_PUNCT_RE.sub("", text).strip()
    if _is_phone_like(text):
        return ""
    return text


def _strip_dutch_postcode_from_street(street_text):
    """Remove a stray Dutch postcode (e.g. '1015pj') from a street name if street text remains."""
    s = _clean_ws(street_text)
    if not s:
        return s
    cleaned = _clean_ws(_DUTCH_POSTCODE_ANY_RE.sub(" ", s)).strip(" ,;-")
    return cleaned if _has_letters(cleaned) else s


def _split_number_token(raw, allow_long=False):
    """
    Split a house number token (e.g. '38-1', '181-G', '12A', '9a9', '12a/3', '12 - A',
    '300 PBA', '12 Bakkerij') into (digits_only, addition).
    Rejects '0', phone numbers (> 5 digits), ordinals followed by words, and date-month pairs.
    """
    text = _clean_ws(raw)
    if not text or _is_phone_like(text):
        return "", ""
    text = _LEADING_NR_PREFIX_RE.sub("", text).strip()
    first_tok = text.split(" ", 1)[0]
    if " " in text and _is_ordinal_token(first_tok):
        return "", ""
    m = re.match(r"^(?P<num>\d+)(?P<rest>.*)$", text)
    if not m:
        return "", ""
    num = m.group("num")
    rest = m.group("rest") or ""
    if not _is_valid_positive_number(num, allow_long=allow_long):
        return "", ""
    if rest.startswith(" ") and _is_date_month_pair(num, rest):
        return "", ""
    add = _normalize_addition(rest)
    return num, add


def _is_strict_number_only(text):
    """
    Return (num, add) iff `text` is strictly a house number + short addition
    (e.g. '12', '12a', '38-1', '12 - A'), with NO street name words.
    Used to detect swapped fields ('12' + 'Kerkstraat').
    """
    s = _clean_ws(text).rstrip(",;")
    if not s or _is_phone_like(s) or _is_dutch_postcode_tail(s):
        return "", ""
    if _is_ordinal_token(s):
        return "", ""
    if not _STRICT_NUM_TOKEN_RE.match(s):
        return "", ""
    return _split_number_token(s)


def _street2_has_house_number(st2):
    """Return True if `street2` starts with a usable house number (not phone, postcode, ordinal, date-month)."""
    s2 = _clean_ws(st2)
    if not s2 or _is_phone_like(s2) or _is_dutch_postcode_tail(s2):
        return False
    num, _add = _split_number_token(s2)
    return bool(num)


def _has_leading_house_number(s):
    """Return True if `s` starts with a valid leading house number (not ordinal, not phone, not postcode, not date-month)."""
    m_kw = _LEADING_KW_STREET_RE.match(s)
    if m_kw:
        num = m_kw.group("num")
        st_part = m_kw.group("street").strip(" ,")
        if _is_valid_positive_number(num) and _has_letters(st_part):
            return True

    m_lead = _LEADING_NUM_STREET_RE.match(s)
    if not m_lead:
        return False
    token = m_lead.group("token")
    st_part = m_lead.group("street").strip(" ,")
    if _is_ordinal_token(token) or _is_dutch_postcode_tail(token) or not _has_letters(st_part):
        return False
    num, add = _split_number_token(token)
    if not num:
        return False
    if not add and _is_date_month_pair(num, " " + st_part):
        return False
    return True


def _merge_additions(primary, secondary):
    """Combine additions keeping the real addition first, avoiding duplicates and phone numbers."""
    p = _normalize_addition(primary)
    s = _normalize_addition(secondary)
    if not p:
        return s
    if not s:
        return p
    if _norm_cmp(p) == _norm_cmp(s):
        return p
    if len(s) <= 3 and " " not in s and "," not in s:
        return f"{p} {s}"
    return f"{p}, {s}"


def _is_duplicate_street2(street2, street_raw, s_out, num, add):
    """
    Return True if `street2` is empty, phone-like, or repeats the full address,
    street name, house number, house number + addition, or existing addition.
    An explicit leading '-' or '/' (e.g. '-1', '-A', '-5') is treated as an
    explicit addition unless it duplicates `add`.
    """
    s2 = _clean_ws(street2)
    if not s2 or _is_phone_like(s2):
        return True
    n_s2 = _norm_cmp(s2)
    if not n_s2:
        return True

    explicit_add_prefix = s2[0] in ("-", "/")

    if add and n_s2 == _norm_cmp(add):
        return True

    if explicit_add_prefix:
        return False

    candidates = set()
    if street_raw:
        candidates.add(_norm_cmp(street_raw))
    if s_out:
        candidates.add(_norm_cmp(s_out))
    if num:
        candidates.add(_norm_cmp(f"{s_out} {num}"))
        if add:
            candidates.add(_norm_cmp(f"{s_out} {num} {add}"))
            candidates.add(_norm_cmp(f"{num}{add}"))
            candidates.add(_norm_cmp(f"{num} {add}"))
        else:
            candidates.add(_norm_cmp(num))
    candidates.discard("")
    return n_s2 in candidates


def _parse_single_street(text, external_alt_number=False):
    """
    Parse a single street string into (street, number, addition).

    Rules:
      - Trailing house number: first valid positive number (<= 5 digits) after a
        street prefix containing letters.
      - Year (1900-2099) is street text ONLY when another house number exists
        (later in street, at the start of street, or in street2). If it is the
        only number ('Kerkstraat 1948', 'Plein 1944'), it IS the house number.
      - Range ('40-45') is street text when another number follows ('Laan 40-45 12').
      - Dutch postcode ('1015pj') is skipped when another house number exists.
      - Phone numbers (> 5 digits) are never house numbers when another number exists,
        and never placed in addition.
      - Date streets with month names ('18 Septemberplein 3', '5 Meistraat 7',
        '3 Place du 8 mai 1945') keep the day in the street name.
      - Attached trailing numbers ('Heidetuin19', 'Kerkstraat12a,') split cleanly.
      - Leading numbers ('1 Bijloopstraat', '12 Rue de Rivoli', '12 bis Rue de Rivoli',
        '12a Kerkstraat', '3 Place du 8 mai 1945') guard ordinals and date streets.
    """
    s = _clean_ws(text).rstrip(",;")
    if not s:
        return "", "", ""
    if _is_phone_like(s):
        return s, "", ""

    has_leading_alt = _has_leading_house_number(s)

    # Pre-collect trailing numeric candidates so we know whether another valid number follows
    matches = list(re.finditer(r"(?<=[\s,])(\d+)", s))

    def _has_another_valid_number_after(idx):
        for later in matches[idx + 1:]:
            l_num = later.group(1)
            l_tail = s[later.start():].strip()
            if not _is_valid_positive_number(l_num):
                continue
            if _is_dutch_postcode_tail(l_tail):
                continue
            l_first = l_tail.split(" ", 1)[0]
            if " " in l_tail and _is_ordinal_token(l_first):
                continue
            if _is_date_month_pair(l_num, l_tail[len(l_num):]):
                continue
            return True
        return False

    # 1. Trailing house number (left-to-right first valid candidate)
    for idx, m in enumerate(matches):
        prefix = s[:m.start()].rstrip(" ,")
        tail = s[m.start():].strip()
        num = m.group(1)
        rest_after = tail[len(num):]

        if not _has_letters(prefix):
            continue
        if not _is_valid_positive_number(num):
            continue

        another_exists = external_alt_number or has_leading_alt or _has_another_valid_number_after(idx)

        # Year 1900-2099: street text ONLY when another house number exists
        if _is_year(num) and another_exists:
            continue

        # Dutch postcode (4 digits + 2 letters): skip when another house number exists
        if _is_dutch_postcode_tail(tail) and another_exists:
            continue

        # Range like '40-45' followed by another number ('Laan 40-45 12')
        if _RANGE_FOLLOWED_BY_NUM_RE.match(tail):
            continue

        # Ordinal inside street name followed by more text
        first_tok = tail.split(" ", 1)[0]
        if " " in tail and _is_ordinal_token(first_tok):
            continue

        # Date inside street name (e.g. '8 mai 1945' in '3 Place du 8 mai 1945')
        if rest_after.startswith(" ") and _is_date_month_pair(num, rest_after) and another_exists:
            continue

        # Valid trailing house number found! Everything after it is addition (normalized).
        street_clean = _strip_dutch_postcode_from_street(prefix) if another_exists else prefix
        add = _normalize_addition(rest_after)
        return street_clean, num, add

    # 2. Attached trailing house number ('Heidetuin19', 'Kerkstraat12a,')
    m_att = _ATTACHED_TRAILING_RE.match(s)
    if m_att:
        st_part = m_att.group("street").strip(" ,")
        tail_part = m_att.group("tail").strip()
        if not (_is_dutch_postcode_tail(tail_part) and (external_alt_number or has_leading_alt)):
            n_a, a_a = _split_number_token(tail_part)
            if n_a and not (_is_year(n_a) and (external_alt_number or has_leading_alt)):
                return st_part, n_a, a_a

    # 3. Leading house number + explicit 'bis'/'ter' ('12 bis Rue de Rivoli')
    m_lead_kw = _LEADING_KW_STREET_RE.match(s)
    if m_lead_kw:
        num = m_lead_kw.group("num")
        kw = m_lead_kw.group("kw")
        st_part = m_lead_kw.group("street").strip(" ,")
        if _is_valid_positive_number(num) and _has_letters(st_part):
            return st_part, num, kw

    # 4. Leading house number ('1 Bijloopstraat', '12 Rue de Rivoli', '12a Kerkstraat', '3 Place du 8 mai 1945')
    m_lead = _LEADING_NUM_STREET_RE.match(s)
    if m_lead:
        token = m_lead.group("token")
        st_part = m_lead.group("street").strip(" ,")
        if not _is_ordinal_token(token) and not _is_dutch_postcode_tail(token) and _has_letters(st_part):
            n_l, a_l = _split_number_token(token)
            if n_l and not (not a_l and _is_date_month_pair(n_l, " " + st_part)):
                return st_part, n_l, a_l

    return s, "", ""


def _parse_street_and_street2(st, st2):
    """
    Step (a): Parse street + street2 text WITHOUT looking at Odoo structured fields.
    Returns (s_out, num, add, street2_consumed).
    """
    # Phone number in `street` when `street2` holds the real address ('015100000000' + 'Teststraße 27')
    if st and _is_phone_like(st) and st2 and not _is_phone_like(st2):
        s_out, num, add = _parse_single_street(st2, external_alt_number=False)
        return s_out, num, add, True

    if not st and not st2:
        return "", "", "", True

    if not st and st2:
        if _is_phone_like(st2):
            return "", "", "", True
        s_out, num, add = _parse_single_street(st2, external_alt_number=False)
        return s_out, num, add, True

    # Swapped fields: `street` is strictly a number (+ short addition) and `street2` is a street name
    sw_num, sw_add = _is_strict_number_only(st)
    if sw_num and st2 and _has_letters(st2) and not _is_phone_like(st2):
        # If street2 itself already contains street + number (e.g. '12' + 'Kerkstraat 12'), parse street2
        p2_st, p2_num, p2_add = _parse_single_street(st2, external_alt_number=False)
        if p2_num and _norm_cmp(p2_num) == _norm_cmp(sw_num):
            return p2_st, p2_num, _merge_additions(p2_add, sw_add), True
        if not p2_num and not _street2_has_house_number(st2):
            return st2.rstrip(",;"), sw_num, sw_add, True

    ext_alt = _street2_has_house_number(st2)
    s_out, num, add = _parse_single_street(st, external_alt_number=ext_alt)

    if not num and st2 and ext_alt:
        n2, a2 = _split_number_token(st2)
        if n2:
            cleaned_st = _strip_dutch_postcode_from_street(st.rstrip(",;"))
            return cleaned_st, n2, a2, True

    return s_out, num, add, False


def split_street(street="", street2="", street_name="", street_number="", street_number2=""):
    """
    Improved address splitter returning (street_out, number_out, addition_out).

    Resolution order:
      a. Parse `street` + `street2` text first (without Odoo structured fields).
      b. If no number is found: fall back to `split_street_legacy(street, street2)`
         whenever it returns a number > 0 (so no house number the old splitter
         found is ever lost).
      c. Only if there is still no number: use Odoo's `street_name`,
         `street_number`, `street_number2`.
    """
    st = _clean_ws(street)
    st2 = _clean_ws(street2)
    s_name = _clean_ws(street_name)
    s_num = _clean_ws(street_number)
    s_num2 = _clean_ws(street_number2)

    # ── (a) Parse street + street2 text first ────────────────────────────────
    s_out, num, add, street2_consumed = _parse_street_and_street2(st, st2)

    # ── (b) Legacy fallback if no number found and legacy finds number > 0 ───
    if not num and (st or st2):
        leg_st, leg_num, leg_add = split_street_legacy(st, st2)
        if leg_num and leg_num.isdigit() and int(leg_num) > 0:
            s_out = leg_st.strip(" ,;")
            num = leg_num
            add = _normalize_addition(leg_add)
            street2_consumed = True

    # ── (c) Odoo structured fields ONLY if still no number found ─────────────
    if not num:
        if s_num and not (_is_ordinal_token(s_num) and st.lower().startswith(s_num.lower() + " ")):
            o_num, o_add = _split_number_token(s_num)
            if o_num:
                num = o_num
                add = _merge_additions(o_add, s_num2)
                if s_name and _has_letters(s_name):
                    s_out = s_name
                elif st and not _is_phone_like(st):
                    p_num, _pa = _is_strict_number_only(st)
                    if p_num and st2 and _has_letters(st2) and not _is_phone_like(st2):
                        s_out = st2.rstrip(",;")
                        street2_consumed = True
                    else:
                        s_out = st.rstrip(",;")
                elif st2 and _has_letters(st2) and not _is_phone_like(st2):
                    s_out = st2.rstrip(",;")
                    street2_consumed = True

        if not s_out and s_name:
            s_out, num, add = _parse_single_street(s_name, external_alt_number=False)
            if s_num2:
                add = _merge_additions(add, s_num2)

    # If step (a) found the exact same house number as Odoo's street_number (or Odoo
    # street_number is empty) and street_number2 has a non-duplicate addition, keep it.
    if num and s_num2:
        o_num_digits = ""
        if s_num:
            m_on = re.match(r"^(\d+)", s_num)
            o_num_digits = m_on.group(1) if m_on else ""
        if (not s_num or o_num_digits == num) and not (
            not add and _norm_cmp(s_num2) == _norm_cmp(num) and s_num2[0] not in ("-", "/")
        ):
            add = _merge_additions(add, s_num2)

    # ── Merge remaining non-duplicate, non-phone street2 into addition ───────
    if st2 and not street2_consumed:
        if not _is_duplicate_street2(st2, st, s_out, num, add):
            add = _merge_additions(add, st2)

    return s_out.strip(), num.strip(), add.strip()


def split_street_safe(street="", street2="", street_name="", street_number="", street_number2="", log_ref=""):
    """
    Safety wrapper (Correction 7): if split_street raises an unexpected error,
    fall back to split_street_legacy, log ONLY the delivery/order reference (no PII),
    and never stop a parcel.
    """
    try:
        return split_street(
            street=street,
            street2=street2,
            street_name=street_name,
            street_number=street_number,
            street_number2=street_number2,
        )
    except Exception:
        _logger.warning(
            "[Monta Address] %s: unexpected address splitter error, falling back to legacy split.",
            log_ref or "-",
        )
        return split_street_legacy(street, street2)
