# -*- coding: utf-8 -*-
"""
Pure-Python pickup-point address detection and checkout texts for Step 8.

Used both on website checkout (notice, delivery speed block, non-blocking warning)
and in the backend "Change to home delivery" wizard. Uses word boundaries so normal
street names such as "Postkantoorstraat" or "Kerkstraat 12" never trigger false positives.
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

# Checkout texts keyed by 2-letter language code ('en', 'nl', 'de'), fallback 'en'.
# Used directly in Python because Odoo 18's .po loader regex (\w+) skips hyphenated
# module names like "Monta-Odoo-Integration".
CHECKOUT_TEXTS = {
    "en": {
        "notice": "We deliver to home and business addresses, not to pickup points.",
        "warning": "This looks like a pickup point. Please choose a home or business address.",
        "delivery_speed_title": "Choose your delivery speed",
        "two_day_label": "Standard: 2-day delivery",
        "two_day_tooltip": "Delivered within 2 business days at no extra cost",
        "two_day_desc": "Delivered within 2 business days",
        "next_day_label": "Priority: Next day delivery",
        "next_day_tooltip": "Order before cut-off time for next business day delivery",
        "next_day_desc": "Next business day — surcharge applies for next day delivery",
    },
    "nl": {
        "notice": "We bezorgen op huis- en bedrijfsadressen, niet bij afhaalpunten.",
        "warning": "Dit lijkt een afhaalpunt te zijn. Kies een huis- of bedrijfsadres.",
        "delivery_speed_title": "Kies je bezorgsnelheid",
        "two_day_label": "Standaard: bezorging in 2 dagen",
        "two_day_tooltip": "Bezorgd binnen 2 werkdagen zonder extra kosten",
        "two_day_desc": "Bezorgd binnen 2 werkdagen",
        "next_day_label": "Prioriteit: bezorging de volgende dag",
        "next_day_tooltip": "Bestel voor de sluitingstijd voor bezorging op de volgende werkdag",
        "next_day_desc": "Volgende werkdag, met toeslag",
    },
    "de": {
        "notice": "Wir liefern an Privat- und Firmenadressen, nicht an Abholstationen.",
        "warning": "Das sieht nach einer Abholstation aus. Bitte wählen Sie eine Privat- oder Firmenadresse.",
        "delivery_speed_title": "Wählen Sie Ihre Liefergeschwindigkeit",
        "two_day_label": "Standard: Lieferung in 2 Tagen",
        "two_day_tooltip": "Lieferung innerhalb von 2 Werktagen ohne Aufpreis",
        "two_day_desc": "Lieferung innerhalb von 2 Werktagen",
        "next_day_label": "Priorität: Lieferung am nächsten Tag",
        "next_day_tooltip": "Bestellen Sie vor Annahmeschluss für eine Lieferung am nächsten Werktag",
        "next_day_desc": "Nächster Werktag, mit Aufpreis",
    },
}


def get_checkout_text(key, lang=None):
    """Return translated checkout text for key and lang (first 2 letters), fallback English."""
    try:
        lang_code = str(lang or "").strip()[:2].lower()
        table = CHECKOUT_TEXTS.get(lang_code) or CHECKOUT_TEXTS["en"]
        if key in table:
            return table[key]
        return CHECKOUT_TEXTS["en"].get(key, "")
    except Exception:
        return CHECKOUT_TEXTS["en"].get(key, "")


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
