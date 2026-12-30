# -*- coding: utf-8 -*-
import re


class MontaStatusNormalizer:
    """
    Normalize many Monta tenant-specific status strings/codes
    into a compact, predictable set.
    """

    RAW_MAP = {
        'processing': {'processing', 'in progress', 'verified', 'queued', 'open'},
        'received':   {'received', 'inbound received'},
        'picked':     {'picked', 'picking done'},
        'shipped':    {'shipped', 'sent', 'despatched', 'dispatch'},
        'delivered':  {'delivered', 'complete', 'completed'},
        'backorder':  {'backorder', 'bo', 'awaiting stock'},
        'cancelled':  {'cancelled', 'canceled'},
        'error':      {'error', 'failed', 'rejected'},
    }

    # Pre-normalize buckets once (lowercase + stripped + alpha only)
    MAP = {
        key: {re.sub(r'[^a-z]+', ' ', v.lower()).strip() for v in values}
        for key, values in RAW_MAP.items()
    }

    @classmethod
    def _clean(cls, value: str) -> str:
        value = str(value).strip().lower()
        value = re.sub(r'[^a-z]+', ' ', value)
        value = re.sub(r'\s+', ' ', value)
        return value.strip()

    @classmethod
    def normalize(cls, raw: str) -> str:
        if not raw:
            return 'unknown'

        s = cls._clean(raw)

        # 1) Exact match
        for key, bucket in cls.MAP.items():
            if s in bucket:
                return key

        # 2) Fuzzy contains
        for key, bucket in cls.MAP.items():
            if any(token in s for token in bucket):
                return key

        return 'unknown'

    # ------------------------------------------------------------------
    # Step 1 (Issue 3): Parcel status grouping (Dutch PostNL/DHL + English)
    # Kept separate from normalize() so sale_order_inbound.py is unaffected.
    # ------------------------------------------------------------------
    STATUS_GROUP_SELECTION = [
        ("returned", "Returned"),
        ("pickup_ready", "Ready at Pickup Point"),
        ("announced", "Announced (Voorgemeld)"),
        ("delivered", "Delivered"),
        ("in_transit", "In Transit / Shipped"),
        ("backorder", "Backorder"),
        ("blocked", "Blocked"),
        ("error", "Error"),
        ("cancelled", "Cancelled"),
        ("processing", "Processing"),
        ("unknown", "Unknown"),
    ]

    TERMINAL_GROUPS = ("delivered", "returned", "cancelled")
    WAREHOUSE_LEFT_GROUPS = ("in_transit", "pickup_ready", "delivered", "returned")

    _RETURNED_PATTERNS = (
        "retour",
        "levering mislukt",
        "delivery failed",
        "returned to sender",
        "return to sender",
    )
    _UNKNOWN_DELIVERY_30D_PATTERNS = (
        "aflever status onbekend",
        "30 dagen geleden verzonden",
    )
    _PICKUP_READY_PATTERNS = (
        "afgeleverd (ligt klaar)",
        "ligt klaar",
        "available on pickup location",
    )
    _ANNOUNCED_PATTERNS = (
        "voorgemeld",
        "nog niet in distributie",
    )
    _NOT_SHIPPED_OR_COMPLETED_PATTERNS = (
        "not yet shipped",
        "ready to be shipped",
        "to be shipped",
        "not shipped",
        "unshipped",
        "nog niet verzonden",
        "niet verzonden",
        "order not completed",
        "not completed",
        "not complete",
    )
    _NOT_DELIVERED_PATTERNS = (
        "kon niet worden afgeleverd",
        "niet afgeleverd",
        "not delivered",
        "undelivered",
    )
    _DELIVERED_PATTERNS = (
        "afgeleverd op huisadres",
        "afgeleverd bij buren",
        "afgehaald op servicepunt/postkantoor",
        "afgehaald op servicepunt",
        "afgehaald",
        "afgeleverd",
        "collected from pickup location",
        "delivered",
        "completed",
    )
    _IN_TRANSIT_PATTERNS = (
        "in distributie",
        "onderweg naar servicepunt",
        "onderweg",
        "en route",
        "in transit",
        "shipped",
        "despatched",
        "dispatch",
    )
    _BLOCKED_PATTERNS = (
        "blocked",
        "geblokkeerd",
    )
    _BACKORDER_PATTERNS = (
        "backorder",
        "back order",
        "awaiting stock",
    )
    _CANCELLED_PATTERNS = (
        "cancelled",
        "canceled",
        "geannuleerd",
    )
    _ERROR_PATTERNS = (
        "error",
        "rejected",
        "failed",
        "not sent",
    )
    _PROCESSING_PATTERNS = (
        "picking in progress",
        "ready to pick",
        "received / pending workflow",
        "in progress",
        "sent to monta",
        "inbound received",
        "processing",
        "received",
        "verified",
        "picked",
        "picking",
        "queued",
        "open",
    )

    @classmethod
    def group_from_text(cls, raw: str) -> str:
        """
        Classify a raw Monta / carrier status description into monta_status_group.
        Never pass BlockedMessage here.
        Check precedence:
          returned -> pickup_ready -> announced -> negated-delivery guard ->
          delivered -> in_transit -> blocked -> backorder -> cancelled ->
          error -> processing -> unknown.
        """
        if not raw or not str(raw).strip():
            return "unknown"

        low = re.sub(r"\s+", " ", str(raw).strip().lower())

        if any(p in low for p in cls._RETURNED_PATTERNS):
            return "returned"
        if any(p in low for p in cls._UNKNOWN_DELIVERY_30D_PATTERNS):
            return "in_transit"
        if any(p in low for p in cls._PICKUP_READY_PATTERNS):
            return "pickup_ready"
        if any(p in low for p in cls._ANNOUNCED_PATTERNS):
            return "announced"
        if any(p in low for p in cls._NOT_SHIPPED_OR_COMPLETED_PATTERNS):
            return "processing"
        if any(p in low for p in cls._NOT_DELIVERED_PATTERNS):
            # Carrier tried or could not deliver yet — left warehouse, never 'delivered'
            return "in_transit"
        if any(p in low for p in cls._DELIVERED_PATTERNS) or low == "complete":
            return "delivered"
        if any(p in low for p in cls._IN_TRANSIT_PATTERNS):
            return "in_transit"
        if any(p in low for p in cls._BLOCKED_PATTERNS):
            return "blocked"
        if any(p in low for p in cls._BACKORDER_PATTERNS) or low == "bo":
            return "backorder"
        if any(p in low for p in cls._CANCELLED_PATTERNS):
            return "cancelled"
        if any(p in low for p in cls._ERROR_PATTERNS):
            return "error"
        if any(p in low for p in cls._PROCESSING_PATTERNS):
            return "processing"
        return "unknown"

    @classmethod
    def classify_group(
        cls,
        raw_text: str,
        *,
        is_blocked: bool = False,
        is_backorder: bool = False,
        shipped_dt=None,
    ) -> str:
        """
        Determine monta_status_group from all structured Monta order data + raw status text:
          a) Raw text or Monta's own Shipped timestamp shows parcel has left:
             - returned, pickup_ready, delivered, in_transit -> keep that group
             - 'Voorgemeld' (announced) with shipped_dt -> group stays 'announced'
             - any other text with shipped_dt set -> 'in_transit'
          b) Monta says blocked -> 'blocked'
          c) Monta says backorder -> 'backorder'
          d) Otherwise -> group of raw text
        """
        text_group = cls.group_from_text(raw_text)
        has_shipped_dt = bool(shipped_dt and str(shipped_dt).strip())

        # a) Parcel has left the warehouse
        if text_group in cls.WAREHOUSE_LEFT_GROUPS:
            return text_group
        if has_shipped_dt:
            if text_group == "announced":
                return "announced"
            return "in_transit"

        # b) Blocked
        if is_blocked or text_group == "blocked":
            return "blocked"

        # c) Backorder
        if is_backorder or text_group == "backorder":
            return "backorder"

        # d) Otherwise group from raw text
        return text_group

    @classmethod
    def should_close_delivery(cls, group: str, shipped_dt=None) -> bool:
        """
        Closing the Odoo delivery and the status group are distinct:
        Close when Monta's own Shipped/ShippedDate is set OR group is in
        ('in_transit', 'pickup_ready', 'delivered', 'returned').
        'Voorgemeld' WITH shipped_dt closes (while group stays 'announced');
        'Voorgemeld' WITHOUT shipped_dt stays open.
        """
        has_shipped_dt = bool(shipped_dt and str(shipped_dt).strip())
        return has_shipped_dt or (group in cls.WAREHOUSE_LEFT_GROUPS)

