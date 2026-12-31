# -*- coding: utf-8 -*-
import logging
import re

_logger = logging.getLogger(__name__)

_ADDITION_KEYWORDS = frozenset({
    "bis", "ter", "bus", "box", "apt", "app", "unit", "flat",
    "etage", "verdieping", "verd", "hoog", "hs", "huis", "bg",
    "rdc", "zwart", "rood", "achter", "voor", "links", "rechts",
    "sou", "souterrain", "bel", "beletage", "tussen", "kamer",
    "suite", "ste", "i", "ii", "iii", "iv", "v", "vi",
})

_ORDINAL_RE = re.compile(r"^(?:\d{1,2}e|\d+(?:ste|de|st|nd|rd|th))$", re.IGNORECASE)
_LEADING_NR_PREFIX_RE = re.compile(r"^(?:nr\.?|no\.?|#)\s*(?=\d)", re.IGNORECASE)
_LEADING_SEP_RE = re.compile(r"^[\s\-/,.:;]+")
_HAS_LETTER_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]")
_RANGE_FOLLOWED_BY_NUM_RE = re.compile(r"^\d+\s*-\s*\d+\s+\d+")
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


def _is_valid_house_number(num_str):
    if not num_str or not num_str.isdigit():
        return False
    val = int(num_str)
    if val <= 0:
        return False
    if _is_year(num_str):
        return False
    return True


def _normalize_addition(raw):
    text = _clean_ws(raw)
    if not text:
        return ""
    return _LEADING_SEP_RE.sub("", text).strip()


def _is_ordinal_token(token):
    return bool(token and _ORDINAL_RE.match(token.strip()))


def _split_number_token(raw):
    """
    Split a house number value (e.g. '38-1', '181-G', '12A', '9a9', '12a/3', '12 - A')
    into (digits_only, addition). Rejects '0' and standalone years 1900-2099.
    """
    text = _clean_ws(raw)
    if not text:
        return "", ""
    text = _LEADING_NR_PREFIX_RE.sub("", text).strip()
    m = re.match(r"^(?P<num>\d+)(?P<rest>.*)$", text)
    if not m:
        return "", ""
    num = m.group("num")
    if not _is_valid_house_number(num):
        return "", ""
    add = _normalize_addition(m.group("rest"))
    return num, add


def _is_valid_addition_part(rest):
    """
    Return True if `rest` (the text following a house number) looks like a house-number
    addition rather than a street name (e.g. 'A', '-1', '-G', 'bis', 'A 2', '1', '2 hoog',
    'bus 3', 'a/3', 'a9', '- A', '/402').
    """
    text = _clean_ws(rest)
    if not text:
        return True

    # Strip leading hyphen/slash/comma for token inspection
    body = re.sub(r"^[\-/,\s]+", "", text).strip()
    if not body:
        return True

    # Split into whitespace/hyphen/slash tokens
    tokens = [t for t in re.split(r"[\s\-/,]+", body) if t]
    if not tokens or len(tokens) > 4:
        return False

    for tok in tokens:
        low = tok.lower()
        if tok.isdigit():
            continue
        if low in _ADDITION_KEYWORDS:
            continue
        # 1-2 letters (e.g. 'A', 'G', 'AB', 'hs')
        if re.match(r"^[A-Za-z]{1,2}$", tok):
            continue
        # Short alphanumeric addition tokens like 'a9', 'A2', '4B', '12a'
        if re.match(r"^(?:[A-Za-z]{1,2}\d{1,3}[A-Za-z]?|\d{1,3}[A-Za-z]{1,2})$", tok):
            continue
        return False
    return True


def _parse_pure_number_with_addition(text):
    """
    If `text` is ONLY a house number + optional addition (no street name),
    return (digits, addition); otherwise return ('', '').
    """
    s = _clean_ws(text)
    if not s:
        return "", ""
    s = _LEADING_NR_PREFIX_RE.sub("", s).strip()

    # Guard ordinal floor/street expressions like '3e etage', '2e verdieping', '2e Kerkstraat'
    first_tok = s.split(" ", 1)[0]
    if " " in s and _is_ordinal_token(first_tok):
        return "", ""

    m = re.match(r"^(?P<num>\d+)(?P<rest>.*)$", s)
    if not m:
        return "", ""
    num = m.group("num")
    if not _is_valid_house_number(num):
        return "", ""
    rest = m.group("rest") or ""

    # Attached letter right after digits with no space: reject if followed by non-addition word
    if rest and rest[0].isalpha():
        m_att = re.match(r"^(?P<att>[A-Za-z0-9/-]+)(?:\s+(?P<after>.+))?$", rest)
        if not m_att:
            return "", ""
        att = m_att.group("att")
        after = m_att.group("after") or ""
        if not _is_valid_addition_part(att):
            return "", ""
        if after and not _is_valid_addition_part(after):
            return "", ""
        return num, _normalize_addition(rest)

    if not _is_valid_addition_part(rest):
        return "", ""
    return num, _normalize_addition(rest)


def _merge_additions(primary, secondary):
    """Combine additions keeping the real addition first, avoiding duplicates."""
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
    Return True if `street2` merely repeats the full address, street name,
    house number, house number + addition, or existing addition.
    An explicit leading '-' or '/' (e.g. '-5', '-1', '-A') is treated as an
    explicit addition rather than a duplicate of `num` (unless it duplicates `add`).
    """
    s2 = _clean_ws(street2)
    if not s2:
        return True
    n_s2 = _norm_cmp(s2)
    if not n_s2:
        return True

    explicit_add_prefix = s2[0] in ("-", "/")

    if add and n_s2 == _norm_cmp(add):
        return True

    if explicit_add_prefix:
        # '-1', '-A', '-5' when no matching addition exists yet is an explicit addition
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


def _parse_single_street(text):
    """
    Parse a single street string into (street, number, addition).
    Priority:
      1. Trailing house number (first valid number after street name, skipping
         years 1900-2099 and ranges like '40-45' when another number follows).
      2. Attached trailing house number ('Heidetuin19').
      3. Leading house number ('1 Bijloopstraat', '12 Rue de Rivoli', '12 bis Rue de Rivoli',
         '12a Kerkstraat', '3 Place du 8 mai 1945'), guarding ordinals ('2e Kerkstraat').
    """
    s = _clean_ws(text)
    if not s:
        return "", "", ""

    # 1. Trailing house number
    for m in re.finditer(r"(?<=[\s,])(\d+)", s):
        prefix = s[:m.start()].rstrip(" ,")
        tail = s[m.start():].strip()
        num = m.group(1)

        if not _has_letters(prefix):
            continue
        if not _is_valid_house_number(num):
            continue
        # Range like '40-45' in 'Laan 40-45 12' belongs to street name when another number follows
        if _RANGE_FOLLOWED_BY_NUM_RE.match(tail):
            continue
        # Ordinal inside street name (e.g. '2e ...') followed by more text
        first_tok = tail.split(" ", 1)[0]
        if " " in tail and _is_ordinal_token(first_tok):
            continue

        # Handle comma-separated extra info after house number (e.g. 'Kerkstraat 12, 2e etage')
        if "," in tail:
            before_comma, after_comma = tail.split(",", 1)
            n_c, a_c = _parse_pure_number_with_addition(before_comma)
            if n_c:
                merged = _merge_additions(a_c, after_comma)
                return prefix, n_c, merged

        n_t, a_t = _parse_pure_number_with_addition(tail)
        if n_t:
            return prefix, n_t, a_t

    # 2. Attached trailing house number ('Heidetuin19', 'Heidetuin19A')
    m_att = _ATTACHED_TRAILING_RE.match(s)
    if m_att:
        st_part = m_att.group("street").strip(" ,")
        tail_part = m_att.group("tail").strip()
        n_a, a_a = _parse_pure_number_with_addition(tail_part)
        if n_a:
            return st_part, n_a, a_a

    # 3. Leading house number + explicit 'bis'/'ter' ('12 bis Rue de Rivoli')
    m_lead_kw = _LEADING_KW_STREET_RE.match(s)
    if m_lead_kw:
        num = m_lead_kw.group("num")
        kw = m_lead_kw.group("kw")
        st_part = m_lead_kw.group("street").strip(" ,")
        if _is_valid_house_number(num) and _has_letters(st_part):
            return st_part, num, kw

    # 4. Leading house number ('1 Bijloopstraat', '12 Rue de Rivoli', '12a Kerkstraat', '3 Place du 8 mai 1945')
    m_lead = _LEADING_NUM_STREET_RE.match(s)
    if m_lead:
        token = m_lead.group("token")
        st_part = m_lead.group("street").strip(" ,")
        if not _is_ordinal_token(token) and _has_letters(st_part):
            n_l, a_l = _split_number_token(token)
            if n_l:
                return st_part, n_l, a_l

    return s, "", ""


def split_street(street="", street2="", street_name="", street_number="", street_number2=""):
    """
    Improved address splitter returning (street_out, number_out, addition_out).
    Uses Odoo structured fields (street_name, street_number, street_number2) first
    when valid, re-splits dirty street_number values, handles street2 additions/numbers/
    swapped fields/duplicates, preserves non-addition street2 text in addition,
    and rejects '0' and years (1900-2099) as house numbers.
    """
    st = _clean_ws(street)
    st2 = _clean_ws(street2)
    s_name = _clean_ws(street_name)
    s_num = _clean_ws(street_number)
    s_num2 = _clean_ws(street_number2)

    s_out = ""
    num = ""
    add = ""
    street2_consumed = False

    # 1. Try structured Odoo street_number first (re-splitting dirty values like '38-1', '181-G', '12A', '9a9')
    if s_num:
        o_num, o_add = _split_number_token(s_num)
        if o_num:
            num = o_num
            add = _merge_additions(o_add, s_num2)
            if s_name and _has_letters(s_name):
                s_out = s_name
            elif st:
                # If street is pure number and street2 is street name, swap
                p_num, _p_add = _parse_pure_number_with_addition(st)
                if p_num and st2 and _has_letters(st2) and not _parse_pure_number_with_addition(st2)[0]:
                    s_out = st2
                    street2_consumed = True
                else:
                    parsed_st, _pn, _pa = _parse_single_street(st)
                    s_out = parsed_st or st
            elif st2 and _has_letters(st2) and not _parse_pure_number_with_addition(st2)[0]:
                s_out = st2
                street2_consumed = True

            # Recover addition from `street` if Odoo's street_number/street_number2 dropped it
            if not add and st:
                _ps, _pn, _pa = _parse_single_street(st)
                if _pn == num and _pa:
                    add = _pa

    # 2. Fall back to parsing street & street2 when street_number is empty or invalid (e.g. '0' or year 1944/1945)
    if not num:
        if not st and not st2:
            if s_name:
                s_out, num, add = _parse_single_street(s_name)
            else:
                return "", "", ""
        elif not st and st2:
            n2, a2 = _parse_pure_number_with_addition(st2)
            if n2 and s_name and _has_letters(s_name):
                s_out, num, add = s_name, n2, a2
                street2_consumed = True
            else:
                s_out, num, add = _parse_single_street(st2)
                street2_consumed = True
        else:
            # Check swapped case: street is ONLY a number (+ optional addition), street2 is street name
            sw_num, sw_add = _parse_pure_number_with_addition(st)
            if sw_num and st2 and _has_letters(st2) and not _parse_pure_number_with_addition(st2)[0]:
                s_out, num, add = st2, sw_num, sw_add
                street2_consumed = True
            else:
                s_out, num, add = _parse_single_street(st)
                if not num and st2:
                    n2, a2 = _parse_pure_number_with_addition(st2)
                    if n2:
                        s_out = st
                        num, add = n2, a2
                        street2_consumed = True

        if s_num2:
            if not (num and not add and _norm_cmp(s_num2) == _norm_cmp(num) and s_num2[0] not in ("-", "/")):
                add = _merge_additions(add, s_num2)

    # 3. Handle remaining street2 (addition or building/floor/department/c/o) without duplicating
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
