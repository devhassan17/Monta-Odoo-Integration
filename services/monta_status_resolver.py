# -*- coding: utf-8 -*-
import json
import logging
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin

import requests

_logger = logging.getLogger(__name__)


class MontaResolverHttpError(Exception):
    """Raised when Monta returns HTTP 429 / 5xx / auth error or times out (not 'not found')."""

    def __init__(self, message, status_code=0, retry_after=None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class MontaStatusResolver:
    """
    Freshest wins (shipments → orderevents → orders), but:
    The ORDER HEADER is authoritative for Blocked / Backorder.
    Final override priority: Blocked > Backorder > (shipments/events/header).
    """

    _LIST_KEYS = ("Items", "items", "Data", "data", "results", "Results", "value")
    # Pacing: at most 5 requests per second
    _MIN_REQUEST_INTERVAL = 0.2
    # HTTP 429 handling in the cron: wait Retry-After (default 30s, max 60s) and retry once
    _RETRY_AFTER_DEFAULT = 30
    _RETRY_AFTER_MAX = 60
    _MATCH_FIELDS = (
        "OrderNumber",
        "Reference",
        "ClientReference",
        "WebshopOrderId",
        "InternalWebshopOrderId",
        "EorderGUID",
        "EorderGuid",
        "MontaEorderGuid",
    )

    def __init__(self, env, company=None):
        self.env = env
        self.company = company or env.company

        cfg = env["monta.config"].sudo().get_for_company(self.company)
        if not cfg:
            raise ValueError(f"Monta config missing or company not allowed: {self.company.display_name}")

        self.base = (cfg.base_url or "").strip()
        self.user = (cfg.username or "").strip()
        self.pwd = (cfg.password or "").strip()
        self.timeout = int(cfg.timeout or 20)
        self.allow_loose = bool(cfg.match_loose)

        if not (self.base and self.user and self.pwd):
            raise ValueError("Missing Monta Configuration: base_url / username / password")

        if not self.base.endswith("/"):
            self.base += "/"

        self.s = requests.Session()
        self.s.auth = (self.user, self.pwd)
        self.s.headers.update(
            {"Accept": "application/json", "Cache-Control": "no-cache", "Pragma": "no-cache"}
        )
        self._disabled_endpoints = set()
        self._last_request_at = None
        # Only the cron sets this to True; forms and the clean-up button stop at once on 429.
        self.wait_on_rate_limit = False

    # -------------------------
    # Small helpers
    # -------------------------
    def _sleep(self, seconds):
        """The only place that waits. Tests mock this method."""
        if seconds and seconds > 0:
            time.sleep(seconds)

    def _pace(self):
        """Keep at most 5 requests per second."""
        now = time.monotonic()
        if self._last_request_at is not None:
            wait = self._MIN_REQUEST_INTERVAL - (now - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
                now = time.monotonic()
        self._last_request_at = now

    @classmethod
    def _retry_after_seconds(cls, response):
        """Retry-After in seconds: 30 when missing or unreadable, never more than 60."""
        raw = None
        try:
            raw = (response.headers or {}).get("Retry-After")
        except Exception:
            raw = None
        seconds = None
        if isinstance(raw, (str, bytes, int, float)) and not isinstance(raw, bool):
            txt = raw.decode() if isinstance(raw, bytes) else str(raw)
            txt = txt.strip()
            try:
                seconds = float(txt)
            except ValueError:
                try:
                    when = parsedate_to_datetime(txt)
                    seconds = when.timestamp() - time.time()
                except Exception:
                    seconds = None
        if seconds is None:
            seconds = cls._RETRY_AFTER_DEFAULT
        return max(0.0, min(float(cls._RETRY_AFTER_MAX), float(seconds)))

    def _send_get(self, url, path, params):
        self._pace()
        try:
            return self.s.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise MontaResolverHttpError(
                f"Network/timeout error on GET {path}: {exc}",
                status_code=0,
            ) from exc

    def _get(self, path, params=None):
        params = dict(params or {})
        params["_ts"] = int(time.time())
        url = urljoin(self.base, (path or "").lstrip("/"))
        r = self._send_get(url, path, params)

        if r.status_code == 429 and self.wait_on_rate_limit:
            wait_s = self._retry_after_seconds(r)
            try:
                cfg = self.env["monta.config"].sudo().get_singleton()
                if cfg and callable(getattr(cfg, "set_rate_limit_until", None)):
                    cfg.set_rate_limit_until(seconds=wait_s)
            except Exception:
                pass
            _logger.warning("[Monta] HTTP 429 on GET %s; waiting %.0fs and retrying once.", path, wait_s)
            self._sleep(wait_s)
            r = self._send_get(url, path, params)

        if r.status_code == 429 or r.status_code >= 500 or r.status_code in (401, 403):
            body_preview = (r.text or "")[:300]
            retry_after = self._retry_after_seconds(r) if r.status_code == 429 else None
            if r.status_code == 429:
                try:
                    cfg = self.env["monta.config"].sudo().get_singleton()
                    if cfg and callable(getattr(cfg, "set_rate_limit_until", None)):
                        cfg.set_rate_limit_until(seconds=retry_after)
                except Exception:
                    pass
            raise MontaResolverHttpError(
                f"Monta HTTP {r.status_code} on GET {path}: {body_preview}",
                status_code=r.status_code,
                retry_after=retry_after,
            )

        try:
            data = r.json()
        except Exception:
            data = None
        _logger.debug("[Monta] GET %s params=%s -> %s", url, params, r.status_code)
        return r.status_code, data

    @staticmethod
    def _lower(value):
        return str(value or "").strip().lower()

    @classmethod
    def _as_list(cls, payload):
        if payload is None:
            return []
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for k in cls._LIST_KEYS:
                if isinstance(payload.get(k), list):
                    return payload[k]
            return [payload]
        return []

    @staticmethod
    def _pick(d, *keys):
        if not isinstance(d, dict):
            return None
        for k in keys:
            v = d.get(k)
            if v not in (None, "", []):
                return v
        return None

    @staticmethod
    def _truthy_flag(val):
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return val != 0
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes")
        return False

    @classmethod
    def _extract_order_shipped_dt(cls, o):
        """
        Return ONLY the order's own Shipped / ShippedDate timestamp string.
        Never use PlannedShipmentDate, DeliveryDate, or estimated dates.
        """
        if not isinstance(o, dict):
            return None
        for key in ("Shipped", "ShippedDate", "shippedDate"):
            val = o.get(key)
            if isinstance(val, str) and val.strip() and val.strip().lower() not in ("false", "none", "null"):
                return val.strip()
        return None

    # -------------------------
    # Matching / search helpers
    # -------------------------
    def _score(self, target, rec):
        """Exact case-insensitive match only. 'C123' must never match 'C123-PICK9'."""
        t = self._lower(target)
        if not t or not isinstance(rec, dict):
            return (0, "")

        for f in self._MATCH_FIELDS:
            val = self._pick(rec, f)
            s = self._lower(val)
            if not s:
                continue
            if s == t:
                return (100, val or "")

        return (0, "")

    def _pick_best(self, target, payload):
        lst = self._as_list(payload)
        if not lst:
            return None

        for rec in lst:
            candidate = rec.get("Order") if (isinstance(rec, dict) and isinstance(rec.get("Order"), dict)) else rec
            sc, _ = self._score(target, candidate)
            if sc == 100:
                return candidate

        return None

    def _iter_lookup_params(self, refs: dict, endpoint_kind: str):
        """
        Generates lookup param dicts in the same order you used before.
        endpoint_kind: 'shipments' or 'orderevents'
        """
        # NOTE: keep ordering exactly as before
        order_id = refs.get("orderId")
        order_number = refs.get("orderNumber")
        order_reference = refs.get("orderReference")
        client_reference = refs.get("clientReference")
        order_guid = refs.get("orderGuid")
        webshop_order_id = refs.get("webshopOrderId")

        if endpoint_kind == "shipments":
            candidates = [
                ({"orderId": order_id}, "shipments"),
                ({"orderNumber": order_number}, "shipments"),
                ({"orderReference": order_reference}, "shipments"),
                ({"clientReference": client_reference}, "shipments"),
                ({"orderGuid": order_guid}, "shipments"),
                ({"webshopOrderId": webshop_order_id}, "shipments"),
            ]
        else:  # orderevents
            candidates = [
                ({"orderId": order_id, "limit": 1, "sort": "desc"}, "orderevents"),
                ({"orderNumber": order_number, "limit": 1, "sort": "desc"}, "orderevents"),
                ({"orderReference": order_reference, "limit": 1, "sort": "desc"}, "orderevents"),
                ({"clientReference": client_reference, "limit": 1, "sort": "desc"}, "orderevents"),
                ({"orderGuid": order_guid, "limit": 1, "sort": "desc"}, "orderevents"),
                ({"webshopOrderId": webshop_order_id, "limit": 1, "sort": "desc"}, "orderevents"),
            ]

        for params, lbl in candidates:
            p = {k: v for k, v in (params or {}).items() if v}
            if p:
                yield p, lbl

    # -------------------------
    # Header status logic
    # -------------------------
    @staticmethod
    def _status_from_flags(o):
        if not isinstance(o, dict):
            return None

        if MontaStatusResolver._is_blocked_header(o):
            msg = MontaStatusResolver._pick(o, "BlockedMessage", "blockedMessage", "message")
            return "Blocked" + (f" — {msg}" if msg else "")

        if MontaStatusResolver._is_backorder_header(o):
            return "Backorder"

        shipped_date = MontaStatusResolver._extract_order_shipped_dt(o)
        is_shipped = MontaStatusResolver._truthy_flag(
            MontaStatusResolver._pick(o, "IsShipped", "isShipped")
        ) or bool(shipped_date)
        if is_shipped:
            st = "Shipped"
            tt_code = MontaStatusResolver._pick(o, "TrackAndTraceCode", "trackAndTraceCode", "track_and_trace_code", "TrackAndTraceLink", "trackAndTraceLink")
            if tt_code:
                st += f" (T&T: {tt_code})"
            if shipped_date:
                st += f" on {shipped_date}"
            return st

        if MontaStatusResolver._pick(o, "Picked", "picked"):
            return "Picked"
        if MontaStatusResolver._truthy_flag(
            MontaStatusResolver._pick(o, "Picking", "IsPicking", "isPicking", "picking")
        ):
            return "Picking in progress"
        ready = MontaStatusResolver._pick(o, "ReadyToPick", "readyToPick", "ready_to_pick")
        if ready and ready != "NotReady":
            return "Ready to pick"

        for k in ("EstimatedDeliveryTo", "EstimatedDeliveryFrom", "LatestDeliveryDate", "estimatedDeliveryTo", "estimatedDeliveryFrom", "latestDeliveryDate"):
            v = MontaStatusResolver._pick(o, k)
            if v:
                return f"In progress — ETA {v}"

        return None

    @staticmethod
    def _status_from_text(o):
        txt = MontaStatusResolver._pick(o, "DeliveryStatusDescription", "deliveryStatusDescription", "Status", "status", "CurrentStatus", "currentStatus")
        low = (txt or "").lower()
        if "blocked" in low:
            return "Blocked"
        if "backorder" in low or "back order" in low:
            return "Backorder"
        return txt or None

    @staticmethod
    def _is_blocked_header(o):
        if not isinstance(o, dict):
            return False
        for k in ("Blocked", "IsBlocked", "isBlocked", "blocked"):
            if k in o and MontaStatusResolver._truthy_flag(o.get(k)):
                return True

        status_text = MontaStatusResolver._lower(
            MontaStatusResolver._pick(o, "DeliveryStatusDescription", "deliveryStatusDescription", "Status", "status", "CurrentStatus", "currentStatus") or ""
        )
        return ("blocked" in status_text) or ("geblokkeerd" in status_text)

    @staticmethod
    def _is_backorder_header(o):
        if not isinstance(o, dict):
            return False
        for k in ("Backorder", "IsBackorder", "IsBackOrder", "isBackorder", "isBackOrder", "backorder"):
            if k in o and MontaStatusResolver._truthy_flag(o.get(k)):
                return True

        status_text = MontaStatusResolver._lower(
            MontaStatusResolver._pick(o, "DeliveryStatusDescription", "deliveryStatusDescription", "Status", "status", "CurrentStatus", "currentStatus") or ""
        )
        return ("backorder" in status_text) or ("back order" in status_text)

    # -------------------------
    # Find order (exact match only, unwraps OrderDto)
    # -------------------------
    def _find_order(self, order_ref, tried):
        """
        Our order number is always the Monta WebshopOrderId, so ONE request to
        GET order/{ref} decides: a 404 there IS 'not found'. No /orders searches.
        """
        tried.append({"direct": f"order/{order_ref}"})
        scd, direct = self._get(f"order/{order_ref}")
        if 200 <= scd < 300 and isinstance(direct, dict) and direct:
            if isinstance(direct.get("Order"), dict):
                cand = direct["Order"]
            else:
                items = self._as_list(direct)
                cand = items[0] if items and isinstance(items[0], dict) else direct
            if isinstance(cand, dict) and cand:
                has_any_ref = any(self._pick(cand, f) for f in self._MATCH_FIELDS)
                if not has_any_ref or self._score(order_ref, cand)[0] == 100:
                    return cand

        return None

    # -------------------------
    # Public API
    # -------------------------
    def resolve(self, order_ref):
        tried = []
        cand = self._find_order(order_ref, tried)
        if not cand:
            # Never strip -PICK or fall back to another order. Not found = not found.
            return None, {
                "not_found": True,
                "reason": "Order not found or not matching searched reference",
                "tried": tried,
            }

        # GET order/{ref} already returns the full OrderDto: no second fetch by Id.
        refs = {
            "orderId": self._pick(cand, "Id", "id", "orderId"),
            "orderNumber": self._pick(cand, "OrderNumber", "orderNumber") or order_ref,
            "orderReference": self._pick(cand, "Reference", "reference", "orderReference") or order_ref,
            "clientReference": self._pick(cand, "ClientReference", "clientReference") or order_ref,
            "orderGuid": self._pick(cand, "EorderGUID", "EorderGuid", "eorderGuid", "orderGuid"),
            "webshopOrderId": self._pick(cand, "WebshopOrderId", "webshopOrderId", "InternalWebshopOrderId", "internalWebshopOrderId"),
        }

        valid_refs = [v for v in refs.values() if v]

        # ---------------------------
        # Shipments (first priority; disable for rest of run if all lookups return 404)
        # ---------------------------
        ship_status = ship_tt = ship_date = ship_msg = None
        ship_raw_status = None
        ship_src = None

        if "shipments" not in self._disabled_endpoints:
            ship_attempts = 0
            ship_404s = 0
            for p, lbl in self._iter_lookup_params(refs, "shipments"):
                scS, ships = self._get("shipments", p)
                ship_attempts += 1
                if scS == 404:
                    ship_404s += 1
                    continue
                for sh in self._as_list(ships):
                    if isinstance(sh, dict) and any(self._pick(sh, f) for f in self._MATCH_FIELDS):
                        if not any(self._score(vr, sh)[0] == 100 for vr in valid_refs):
                            continue
                    # Capture the raw status description exactly as Monta returns it
                    raw_desc = self._pick(sh, "DeliveryStatusDescription", "ShipmentStatus", "Status", "CurrentStatus")
                    st = (
                        raw_desc
                        or ("Shipped" if (isinstance(sh, dict) and (sh.get("IsShipped") or sh.get("ShippedDate"))) else None)
                        or str((sh or {}).get("ShipmentStatus") or "")
                    )
                    if st:
                        ship_status = st
                        ship_raw_status = raw_desc or st
                        ship_tt = ship_tt or self._pick(sh, "TrackAndTraceLink", "TrackAndTraceUrl", "TrackAndTrace", "TrackingUrl")
                        ship_date = ship_date or self._pick(sh, "DeliveryDate", "ShippedDate", "EstimatedDeliveryTo", "LatestDeliveryDate")
                        ship_msg = ship_msg or self._pick(sh, "BlockedMessage", "DeliveryMessage", "Message", "Reason")
                        ship_src = lbl
                        break
                if ship_status:
                    break
            if ship_attempts > 0 and ship_404s == ship_attempts:
                self._disabled_endpoints.add("shipments")

        # ---------------------------
        # Order events (second priority; disable for rest of run if all lookups return 404)
        # ---------------------------
        event_status = event_msg = event_tt = event_date = None
        event_raw_status = None
        event_src = None

        if not ship_status and "orderevents" not in self._disabled_endpoints:
            ev_attempts = 0
            ev_404s = 0
            for p, lbl in self._iter_lookup_params(refs, "orderevents"):
                scE, ev = self._get("orderevents", p)
                ev_attempts += 1
                if scE == 404:
                    ev_404s += 1
                    continue
                lst = self._as_list(ev)
                if not lst:
                    continue

                e = lst[0]
                if isinstance(e, dict) and any(self._pick(e, f) for f in self._MATCH_FIELDS):
                    if not any(self._score(vr, e)[0] == 100 for vr in valid_refs):
                        continue
                # Capture the raw status description exactly as Monta returns it
                raw_desc = self._pick(e, "DeliveryStatusDescription", "Status", "CurrentStatus", "ActionCode")
                event_status = (
                    raw_desc
                    or self._pick((e or {}).get("Order") or {}, "Status", "CurrentStatus")
                    or self._pick((e or {}).get("Shipment") or {}, "ShipmentStatus", "Status", "CurrentStatus")
                )
                event_raw_status = raw_desc or event_status
                event_msg = self._pick(e, "BlockedMessage", "DeliveryMessage", "Message", "Reason")
                event_tt = self._pick((e or {}).get("Shipment") or {}, "TrackAndTraceLink", "TrackAndTraceUrl", "TrackAndTrace", "TrackingUrl")
                event_date = self._pick((e or {}).get("Shipment") or {}, "DeliveryDate", "ShippedDate", "EstimatedDeliveryTo", "LatestDeliveryDate")
                event_src = lbl

                if event_status:
                    break
            if ev_attempts > 0 and ev_404s == ev_attempts:
                self._disabled_endpoints.add("orderevents")

        # ---------------------------
        # Header status (fallback + override)
        # ---------------------------
        header_flag = self._status_from_flags(cand)
        header_txt = self._status_from_text(cand)
        # Use Monta's raw text status as the primary display value;
        # only fall back to flag-derived status if no text description exists
        header_raw_status = self._pick(
            cand, "DeliveryStatusDescription", "deliveryStatusDescription",
            "Status", "status", "CurrentStatus", "currentStatus",
        )
        header_status = header_raw_status or header_flag or header_txt or "Received / Pending workflow"

        header_tt = self._pick(cand, "TrackAndTraceLink", "TrackAndTraceUrl", "TrackAndTrace", "TrackingUrl")
        header_date = self._pick(cand, "DeliveryDate", "ShippedDate", "EstimatedDeliveryTo", "LatestDeliveryDate")
        header_msg = self._pick(cand, "BlockedMessage", "DeliveryMessage", "Message", "Reason")

        src = ship_src or event_src or "orders"
        status_txt = ship_status or event_status or header_status
        tt = ship_tt or event_tt or header_tt
        dd = ship_date or event_date or header_date
        dm = ship_msg or event_msg or header_msg

        # Raw status = the exact status text from Monta's API (never BlockedMessage)
        clean_flag_status = (
            "Blocked" if self._is_blocked_header(cand)
            else ("Backorder" if self._is_backorder_header(cand)
                  else ("Shipped" if self._extract_order_shipped_dt(cand) else header_txt))
        )
        raw_status = ship_raw_status or event_raw_status or header_raw_status or clean_flag_status or "Received / Pending workflow"
        order_shipped_dt = self._extract_order_shipped_dt(cand)

        header_blocked = self._is_blocked_header(cand)
        header_backord = self._is_backorder_header(cand)

        # Final override priority: Blocked > Backorder
        if header_blocked:
            status_txt = "Blocked" + (f" — {header_msg}" if header_msg else "")
        elif header_backord:
            current_lower = (status_txt or "").lower()
            advanced_statuses = ["shipped", "picked", "picking", "ready to pick", "delivered", "in progress"]
            if not any(adv in current_lower for adv in advanced_statuses):
                status_txt = "Backorder"

        status_code = self._pick(cand, "StatusID", "DeliveryStatusId", "DeliveryStatusCode")
        stable_ref = (
            refs.get("orderNumber")
            or refs.get("webshopOrderId")
            or refs.get("orderGuid")
            or refs.get("clientReference")
            or refs.get("orderReference")
            or order_ref
        )

        meta = {
            "source": src,
            "status_code": status_code,
            "track_trace": tt,
            "delivery_date": dd,
            "delivery_message": dm,
            "monta_order_ref": stable_ref,
            "monta_raw_status": raw_status,
            "header_blocked": bool(header_blocked),
            "header_backorder": bool(header_backord),
            "shipped_dt": order_shipped_dt,
            "status_raw": json.dumps(
                {
                    "order": cand,
                    "used_source": src,
                    "ship_status": ship_status,
                    "event_status": event_status,
                    "header_blocked": header_blocked,
                    "header_backorder": header_backord,
                    "shipped_dt": order_shipped_dt,
                    "final_status": status_txt,
                    "raw_status": raw_status,
                },
                ensure_ascii=False,
            ),
        }
        return status_txt, meta
