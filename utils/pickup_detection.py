# -*- coding: utf-8 -*-
"""
Pure-Python pickup-point address detection for Step 8 (home_delivery_only).

Used both on website checkout (non-blocking warning) and in the backend
"Change to home delivery" wizard. Uses word boundaries so normal street names
such as "Postkantoorstraat" or "Kerkstraat 12" never trigger false positives.
"""
import re

# Word-boundary regexes (case-insensitive) matching pickup-point indicators
# in partner name, company_name, street, or street2.
_PICKUP_KEYWORD_PATTERNS = (
    re.compile(r"\bpakketautomaat\b", re.IGNORECASE),
    re.compile(r"\bpakketpunt\b", re.IGNORECASE),
    re.compile(r"\bservicepunt\b", re.IGNORECASE),
    re.compile(r"\bpostnl[\s-]+punt\b", re.IGNORECASE),
    re.compile(r"\bpostkantoor\b", re.IGNORECASE),
    re.compile(r"\bpackstation\b", re.IGNORECASE),
    re.compile(r"\bpaketshop\b", re.IGNORECASE),
    re.compile(r"\bparcel[\s-]+locker\b", re.IGNORECASE),
    re.compile(r"\bpba\b", re.IGNORECASE),
)


def text_matches_pickup_keyword(text):
    """Return True if text contains a pickup-point keyword as a whole word/phrase."""
    if not text:
        return False
    val = str(text).strip()
    if not val:
        return False
    return any(pattern.search(val) for pattern in _PICKUP_KEYWORD_PATTERNS)


def partner_matches_pickup_keywords(name="", company_name="", street="", street2=""):
    """
    Return True if any of name, company_name, street, or street2 looks like a
    pickup point based on the configured word-boundary keyword list.
    """
    for field_val in (name, company_name, street, street2):
        if text_matches_pickup_keyword(field_val):
            return True
    return False

