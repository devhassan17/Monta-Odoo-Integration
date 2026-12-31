# -*- coding: utf-8 -*-
import logging
import re
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import pytz

from odoo import Command, api, fields, models, tools, _
from odoo.exceptions import AccessError, UserError

from .monta_client import MontaClient

_logger = logging.getLogger(__name__)


class MontaColliFetchError(RuntimeError):
    """Raised when GET /order/{id}/colli (or fallback /order/{id}) fails with a non-2xx/non-404 status."""

    def __init__(self, message, status_code=0, rate_limited=False):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.rate_limited = bool(rate_limited or self.status_code == 429)

# 2026-12-01 00:00:00 Europe/Amsterdam (CET = UTC+1) == 2026-11-30 23:00:00 UTC
_DEFAULT_BUN_START = "2026-11-30 23:00:00"
_ORDER_PAGE_SIZE = 30
_MAX_ORDER_PAGES_PER_RUN = 20
_MAX_NEW_ORDERS_PER_RUN = 100
_DRY_RUN_MAX_PAGES = 3
_RETRY_AFTER_DEFAULT = 30
_RETRY_AFTER_MAX = 60
_FAILURE_ATTENTION_DAYS = 14
_FAILURE_BACKOFF_MINUTES = (30, 60, 120, 240, 480, 1440)

_PII_KEYS_LOWER = {
    "consumerdetails",
    "deliveryaddress",
    "invoiceaddress",
    "consumer",
    "customer",
    "firstname",
    "middlename",
    "lastname",
    "name",
    "company",
    "companyname",
    "street",
    "housenumber",
    "housenumberaddition",
    "postalcode",
    "zipcode",
    "zip",
    "city",
    "state",
    "country",
    "phonenumber",
    "phone",
    "mobile",
    "emailaddress",
    "email",
    "note",
    "comment",
    "customercomment",
    "deliverynote",
    "address",
    "addressline1",
    "addressline2",
}


class MontaOutboundImportFailure(models.Model):
    _name = "monta.outbound.import.failure"
    _description = "Failed or Problematic Monta BUN / Portal Outbound Imports"
    _order = "state asc, last_attempt_at desc, id desc"
    _rec_name = "webshop_order_id"

    webshop_order_id = fields.Char(
        string="Monta Order Number",
        required=True,
        index=True,
    )
    is_bun = fields.Boolean(string="Is Bundles (BUN)", default=True)
    monta_eorder_guid = fields.Char(string="Monta Eorder GUID", index=True)
    shipped_at = fields.Datetime(string="Shipped Date")

    failure_kind = fields.Selection(
        selection=[
            ("not_created", "Not Created (Retry)"),
            ("created_with_problem", "Created With Problem"),
        ],
        string="Kind",
        required=True,
        default="not_created",
        index=True,
    )
    state = fields.Selection(
        selection=[
            ("pending", "Pending Retry"),
            ("needs_attention", "Needs Attention"),
            ("resolved", "Resolved"),
        ],
        string="Status",
        required=True,
        default="pending",
        index=True,
    )

    sale_order_id = fields.Many2one(
        "sale.order",
        string="Sales Order",
        ondelete="set null",
        index=True,
    )
    picking_id = fields.Many2one(
        "stock.picking",
        string="Delivery",
        ondelete="set null",
        index=True,
    )

    attempt_count = fields.Integer(string="Attempts", default=1)
    first_failed_at = fields.Datetime(
        string="First Failed At",
        default=fields.Datetime.now,
        required=True,
    )
    last_attempt_at = fields.Datetime(
        string="Last Attempt At",
        default=fields.Datetime.now,
    )
    next_retry_at = fields.Datetime(string="Next Retry At", index=True)
    resolved_at = fields.Datetime(string="Resolved At")
    last_error = fields.Text(string="Error")
    alert_sent_14d = fields.Boolean(string="14-Day Alert Sent", default=False)

    @api.model
    def _compute_next_retry_dt(self, attempts):
        idx = max(0, min(int(attempts or 1) - 1, len(_FAILURE_BACKOFF_MINUTES) - 1))
        return fields.Datetime.now() + timedelta(minutes=_FAILURE_BACKOFF_MINUTES[idx])

    @api.model
    def record_not_created(self, webshop_order_id, error_message, is_bun=True, eorder_guid=False, shipped_at=False):
        """
        Record or update a failed BUN/Portal import where NOTHING was created yet.
        Retries with exponential back-off; after 14 days moves to 'needs_attention'
        (never deleted) and sends ONE internal alert.
        """
        wid = str(webshop_order_id or "").strip()
        if not wid:
            return self.browse()

        now = fields.Datetime.now()
        existing = self.sudo().search([
            ("webshop_order_id", "=", wid),
            ("state", "!=", "resolved"),
        ], limit=1)

        if existing:
            # Never downgrade a created_with_problem row into not_created
            if existing.failure_kind == "created_with_problem":
                existing.sudo().write({
                    "last_attempt_at": now,
                    "last_error": error_message or existing.last_error,
                    "state": "needs_attention",
                    "next_retry_at": False,
                })
                return existing

            new_attempts = int(existing.attempt_count or 0) + 1
            first_at = existing.first_failed_at or now
            past_14d = (now - first_at) >= timedelta(days=_FAILURE_ATTENTION_DAYS)
            vals = {
                "attempt_count": new_attempts,
                "last_attempt_at": now,
                "last_error": error_message,
                "monta_eorder_guid": eorder_guid or existing.monta_eorder_guid,
                "shipped_at": shipped_at or existing.shipped_at,
                "state": "needs_attention" if past_14d else "pending",
                "next_retry_at": False if past_14d else self._compute_next_retry_dt(new_attempts),
            }
            existing.sudo().write(vals)
            if past_14d and not existing.alert_sent_14d:
                existing.sudo().write({"alert_sent_14d": True})
                cfg = self.env["monta.config"].sudo().get_singleton()
                if cfg:
                    cfg.notify_alert(
                        subject=f"Monta BUN/Portal Import Still Failing After {_FAILURE_ATTENTION_DAYS} Days: {wid}",
                        body_text=(
                            f"Monta order {wid} has failed to import for more than {_FAILURE_ATTENTION_DAYS} days "
                            f"({new_attempts} attempts). It remains in 'Failed BUN / Portal Imports' with status "
                            f"'Needs Attention' for manual review and retry.\nLast error: {error_message}"
                        ),
                    )
            return existing

        return self.sudo().create({
            "webshop_order_id": wid,
            "is_bun": bool(is_bun),
            "monta_eorder_guid": eorder_guid or False,
            "shipped_at": shipped_at or False,
            "failure_kind": "not_created",
            "state": "pending",
            "attempt_count": 1,
            "first_failed_at": now,
            "last_attempt_at": now,
            "next_retry_at": self._compute_next_retry_dt(1),
            "last_error": error_message,
        })

    @api.model
    def record_created_with_problem(
        self,
        webshop_order_id,
        error_message,
        is_bun=True,
        eorder_guid=False,
        shipped_at=False,
        sale_order=None,
        picking=None,
    ):
        """
        Record a BUN/Portal import where the Odoo order/delivery WAS created,
        but stayed open with a problem (unknown SKU, low stock, waiting for lot).
        NEVER retried to create a second order; shown immediately as 'Needs Attention'
        with links to the created Sales Order / Delivery.
        """
        wid = str(webshop_order_id or "").strip()
        if not wid:
            return self.browse()

        now = fields.Datetime.now()
        existing = self.sudo().search([
            ("webshop_order_id", "=", wid),
            ("state", "!=", "resolved"),
        ], limit=1)

        vals = {
            "is_bun": bool(is_bun),
            "monta_eorder_guid": eorder_guid or (existing.monta_eorder_guid if existing else False),
            "shipped_at": shipped_at or (existing.shipped_at if existing else False),
            "failure_kind": "created_with_problem",
            "state": "needs_attention",
            "sale_order_id": sale_order.id if sale_order else (existing.sale_order_id.id if existing else False),
            "picking_id": picking.id if picking else (existing.picking_id.id if existing else False),
            "last_attempt_at": now,
            "next_retry_at": False,
            "last_error": error_message,
        }
        if existing:
            existing.sudo().write(vals)
            return existing

        vals.update({
            "webshop_order_id": wid,
            "attempt_count": 1,
            "first_failed_at": now,
        })
        return self.sudo().create(vals)

    @api.model
    def mark_resolved(self, webshop_order_id, sale_order=None, picking=None):
        wid = str(webshop_order_id or "").strip()
        if not wid:
            return
        recs = self.sudo().search([
            ("webshop_order_id", "=", wid),
            ("state", "!=", "resolved"),
        ])
        if recs:
            vals = {
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
            }
            if sale_order:
                vals["sale_order_id"] = sale_order.id
            if picking:
                vals["picking_id"] = picking.id
            recs.sudo().write(vals)

    def action_retry_now(self):
        """Manual UI retry button on Failed BUN / Portal Imports."""
        svc = self.env["monta.outbound.import.service"].sudo()
        retried = 0
        resolved = 0
        skipped_created = 0
        for rec in self:
            if rec.state == "resolved":
                continue
            if rec.failure_kind == "created_with_problem":
                if rec.picking_id and rec.picking_id.state == "done":
                    rec.sudo().write({
                        "state": "resolved",
                        "resolved_at": fields.Datetime.now(),
                        "next_retry_at": False,
                    })
                    resolved += 1
                else:
                    skipped_created += 1
                continue
            retried += 1
            if svc.retry_failed_order(rec):
                resolved += 1
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("BUN / Portal Import Retry"),
                "message": _(
                    "Retried: %(retried)d | Resolved: %(resolved)d | Already created (fix linked order/delivery): %(skipped)d",
                    retried=retried,
                    resolved=resolved,
                    skipped=skipped_created,
                ),
                "type": "warning" if skipped_created else "success",
                "sticky": bool(skipped_created),
            },
        }


class MontaOutboundImportService(models.AbstractModel):
    _name = "monta.outbound.import.service"
    _description = "Import Monta-originated shipped outbound orders (BUN & Portal) into Odoo"

    # ------------------------------------------------------------------
    # Test mode, commit, sleep & PII sanitization helpers
    # ------------------------------------------------------------------
    @api.model
    def _monta_in_test_mode(self):
        return (
            bool(getattr(threading.current_thread(), "testing", False))
            or bool(self.env.registry.in_test_mode())
            or bool(tools.config.get("test_enable"))
            or bool(self.env.context.get("monta_no_commit"))
        )

    @api.model
    def _monta_commit_cursor(self):
        self.env.cr.commit()

    @api.model
    def _sleep(self, seconds):
        """Only place that sleeps on HTTP 429; tests mock this method."""
        if seconds and seconds > 0:
            time.sleep(seconds)

    @api.model
    def _retry_after_seconds(self, headers):
        raw = None
        if isinstance(headers, dict):
            raw = headers.get("Retry-After") or headers.get("retry-after")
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
            seconds = _RETRY_AFTER_DEFAULT
        return max(1.0, min(float(_RETRY_AFTER_MAX), float(seconds)))

    @api.model
    def _sanitize_order_payload_for_log(self, data, max_orders=3):
        """
        Strip all customer personal data (names, addresses, emails, phones, notes)
        before saving any Monta outbound payload into monta.sale.log.
        """
        def _clean(obj, depth=0):
            if depth > 6:
                return "..."
            if isinstance(obj, dict):
                out = {}
                for k, v in obj.items():
                    kl = str(k or "").strip().lower()
                    if kl in _PII_KEYS_LOWER:
                        continue
                    if kl in ("orders", "items") and isinstance(v, list):
                        out[f"{k}_count"] = len(v)
                        out[k] = [_clean(item, depth + 1) for item in v[:max_orders]]
                    else:
                        out[k] = _clean(v, depth + 1)
                return out
            if isinstance(obj, list):
                return [_clean(item, depth + 1) for item in obj[:max_orders]]
            return obj

        return _clean(data, depth=0)

    @api.model
    def _request_get_with_429_retry(self, cfg, client, path, wait_on_rate_limit=False):
        """
        Execute GET via MontaClient with HTTP 429 handling:
          - Always writes shared rate_limit_until on monta.config so other jobs respect it.
          - When wait_on_rate_limit=True: waits Retry-After (30s default, max 60s) and retries once.
          - Returns (status_code, body, rate_limited_bool).
        """
        st, body = client.request(None, "GET", path)
        if st == 429:
            wait_s = self._retry_after_seconds(getattr(client, "last_response_headers", None))
            if cfg and callable(getattr(cfg, "set_rate_limit_until", None)):
                cfg.set_rate_limit_until(seconds=wait_s)
            if wait_on_rate_limit:
                _logger.warning("[Monta Outbound] HTTP 429 on GET /%s; waiting %.0fs and retrying once.", path, wait_s)
                self._sleep(wait_s)
                st, body = client.request(None, "GET", path)
                if st == 429:
                    wait_s2 = self._retry_after_seconds(getattr(client, "last_response_headers", None))
                    if cfg and callable(getattr(cfg, "set_rate_limit_until", None)):
                        cfg.set_rate_limit_until(seconds=wait_s2)
                    return st, body, True
                return st, body, False
            return st, body, True
        return st, body, False

    @api.model
    def _try_lock_webshop_order_id(self, webshop_id):
        """Acquire a transaction-scoped advisory lock per Monta order number."""
        wid = str(webshop_id or "").strip().lower()
        if not wid:
            return True
        Picking = self.env["stock.picking"]
        if callable(getattr(Picking, "_monta_try_advisory_xact_lock", None)):
            return bool(Picking._monta_try_advisory_xact_lock("monta_bun_import", wid))
        return True

    # ------------------------------------------------------------------
    # Datetime helpers
    # ------------------------------------------------------------------
    @api.model
    def _parse_monta_dt_to_utc_naive(self, raw_val, warehouse_tz_name="Europe/Amsterdam"):
        """
        Parse an ISO-8601 datetime string returned by Monta into a naive UTC
        datetime suitable for Odoo Datetime fields.
        Monta timestamps without an offset are interpreted in warehouse_tz.
        """
        if not raw_val:
            return None
        s = str(raw_val).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except Exception:
            s_clean = s.split(".")[0].replace("T", " ")
            try:
                dt = datetime.strptime(s_clean[:19], "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None

        if dt.tzinfo is None:
            try:
                wh_tz = pytz.timezone(warehouse_tz_name or "Europe/Amsterdam")
                dt = wh_tz.localize(dt)
            except Exception:
                dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(timezone.utc).replace(tzinfo=None)

    @api.model
    def _to_monta_iso_param(self, utc_naive_dt, warehouse_tz_name="Europe/Amsterdam"):
        """Format an Odoo naive UTC datetime as ISO-8601 in Monta's warehouse timezone."""
        if not utc_naive_dt:
            utc_naive_dt = fields.Datetime.from_string(_DEFAULT_BUN_START)
        aware_utc = utc_naive_dt.replace(tzinfo=timezone.utc)
        try:
            wh_tz = pytz.timezone(warehouse_tz_name or "Europe/Amsterdam")
            local_dt = aware_utc.astimezone(wh_tz)
        except Exception:
            local_dt = aware_utc
        return local_dt.strftime("%Y-%m-%dT%H:%M:%S")

    # ------------------------------------------------------------------
    # Validation of required settings
    # ------------------------------------------------------------------
    @api.model
    def _validate_settings(self, cfg, for_dry_run=False):
        """
        Verify required settings are populated on monta.config.
        Returns (is_valid, missing_field_labels).
        """
        missing = []
        if not cfg.bun_company_id:
            missing.append("BUN Target Company")
        if not cfg.bun_location_id:
            missing.append("BUN / Monta Source Stock Location (e.g. Monta/Stock)")

        if cfg.bun_import_enable or for_dry_run:
            if not cfg.bun_partner_id:
                missing.append("Bundles Partner")
            if cfg.bun_booking_mode == "sale_order_per_bun":
                if not cfg.bun_pricelist_id:
                    missing.append("Bundles Pricelist")
                if not cfg.bun_payment_term_id:
                    missing.append("Bundles Payment Term")
                if not cfg.bun_transport_product_id:
                    missing.append("Bundles Transport Product (VERVOER)")
                if not cfg.bun_coffee_tax_id:
                    missing.append("Bundles Coffee Tax")
                if not cfg.bun_transport_tax_id:
                    missing.append("Bundles Transport Tax")

        return (len(missing) == 0), missing

    # ------------------------------------------------------------------
    # Monta API fetching (reuses MontaClient)
    # ------------------------------------------------------------------
    @api.model
    def _unwrap_order_list(self, body):
        """Normalize /order/updated_since OrdersDto or /order array into list of Order dicts."""
        orders = []
        if isinstance(body, dict):
            raw_list = body.get("Orders") or body.get("orders") or body.get("Items") or []
            if not raw_list and body.get("Order"):
                raw_list = [body]
        elif isinstance(body, list):
            raw_list = body
        else:
            raw_list = []

        for item in raw_list:
            if not isinstance(item, dict):
                continue
            ord_dict = item.get("Order") if isinstance(item.get("Order"), dict) else item
            if isinstance(ord_dict, dict) and ord_dict.get("WebshopOrderId"):
                orders.append(ord_dict)
        return orders

    @api.model
    def _fetch_updated_since_orders(
        self, cfg, client, since_dt, start_dt, wait_on_rate_limit=False, log_first_raw=True, allow_commit=False
    ):
        """
        Fetch GET /order/updated_since/{updatedSince}?status=NonDeleted&shippedStatusOnly=true.
        Returns (orders_list, ok_bool, rate_limited_bool, error_or_None).
        """
        Log = self.env["monta.sale.log"].sudo()
        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        query_since = max(start_dt, since_dt - timedelta(hours=2)) if cfg.bun_last_sync else start_dt
        since_iso = self._to_monta_iso_param(query_since, tz_name)

        upd_path = f"order/updated_since/{quote(since_iso)}?status=NonDeleted&shippedStatusOnly=true"
        st_upd, body_upd, rate_limited = self._request_get_with_429_retry(
            cfg, client, upd_path, wait_on_rate_limit=wait_on_rate_limit
        )

        if log_first_raw and not cfg.bun_first_raw_logged:
            sanitized_preview = self._sanitize_order_payload_for_log(body_upd, max_orders=3)
            Log.log_event(
                name="Monta Outbound Import - First Raw API Response (/order/updated_since)",
                payload={"status": st_upd, "path": upd_path, "body_preview": sanitized_preview},
                level="info" if 200 <= st_upd < 300 else "error",
                category="bun_import",
            )
            cfg._monta_write_config_safe({"bun_first_raw_logged": True}, allow_commit=allow_commit)

        if rate_limited:
            return [], False, True, f"GET /{upd_path} rate limited (HTTP 429)"
        if 200 <= st_upd < 300:
            return self._unwrap_order_list(body_upd), True, False, None
        if st_upd == 404:
            return [], True, False, None
        return [], False, False, f"GET /{upd_path} failed with HTTP {st_upd}"

    @api.model
    def _fetch_order_page(self, cfg, client, created_since_dt, page, wait_on_rate_limit=False):
        """
        Fetch one page of GET /order?created_since=...&page=<page>&page_size=30.
        Returns (orders_list, ok_bool, rate_limited_bool, error_or_None).
        """
        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        created_iso = self._to_monta_iso_param(created_since_dt, tz_name)
        list_path = (
            f"order?created_since={quote(created_iso)}"
            f"&page={int(page)}&page_size={_ORDER_PAGE_SIZE}"
        )
        st_page, body_page, rate_limited = self._request_get_with_429_retry(
            cfg, client, list_path, wait_on_rate_limit=wait_on_rate_limit
        )
        if rate_limited:
            return [], False, True, f"GET /{list_path} rate limited (HTTP 429)"
        if not (200 <= st_page < 300):
            return [], False, False, f"GET /{list_path} failed with HTTP {st_page}"
        return self._unwrap_order_list(body_page), True, False, None

    @api.model
    def _fetch_shipped_orders_since(self, cfg, client, since_dt, start_dt, max_pages=None, wait_on_rate_limit=False):
        """
        Helper retained for callers that want a bounded fetch with completeness info.
        Returns (orders_list, is_complete_bool).
        """
        page_cap = int(max_pages or _MAX_ORDER_PAGES_PER_RUN)
        by_webshop_id = {}
        is_complete = True

        upd_orders, ok_upd, _rl, _err = self._fetch_updated_since_orders(
            cfg, client, since_dt, start_dt, wait_on_rate_limit=wait_on_rate_limit
        )
        if not ok_upd:
            is_complete = False
        for ord_obj in upd_orders:
            wid = str(ord_obj.get("WebshopOrderId") or "").strip()
            if wid:
                by_webshop_id[wid] = ord_obj

        query_since = max(start_dt, since_dt - timedelta(hours=2)) if cfg.bun_last_sync else start_dt
        created_lookback = min(query_since, since_dt - timedelta(days=14))
        min_created = start_dt - timedelta(days=14)
        if created_lookback < min_created:
            created_lookback = min_created

        page = 0
        while page < page_cap:
            rows, ok_page, _rl_p, _err_p = self._fetch_order_page(
                cfg, client, created_lookback, page, wait_on_rate_limit=wait_on_rate_limit
            )
            if not ok_page:
                is_complete = False
                break
            if not rows:
                break
            for ord_obj in rows:
                wid = str(ord_obj.get("WebshopOrderId") or "").strip()
                if wid and wid not in by_webshop_id:
                    by_webshop_id[wid] = ord_obj
            if len(rows) < _ORDER_PAGE_SIZE:
                break
            page += 1
        else:
            # Hit page_cap while the last page was still full -> more pages exist
            is_complete = False

        return list(by_webshop_id.values()), is_complete

    @api.model
    def extract_shipped_sku_quantities(self, client, order_dict, cfg=None, wait_on_rate_limit=False):
        """
        Determine exact shipped quantities per SKU for a shipped Monta Order:
          1. Query GET /order/{webshoporderid}/colli (ShippedOrder schema) and sum
             ShippedProduct[].{Sku, Quantity} from ShippedBoxesOnPallets + ShippedBoxesNotOnPallets
             (or ShippedPallets[*].ShippedBoxes fallback).
          2. Fallback to Order.Lines[].{Sku, OrderedQuantity} ONLY when /colli answers
             2xx without products, or 404.
          3. For every other answer (429, 5xx, 401, 403, timeout/status 0, etc.),
             raise MontaColliFetchError so short shipments never book ordered quantities.
        Returns dict ``{sku: float_qty}``.
        """
        wid = str(order_dict.get("WebshopOrderId") or "").strip()
        if cfg is None:
            cfg = self.env["monta.config"].sudo().get_singleton()
        sku_qty = defaultdict(float)

        if wid:
            st_colli, body_colli, rl_colli = self._request_get_with_429_retry(
                cfg, client, f"order/{quote(wid, safe='')}/colli", wait_on_rate_limit=wait_on_rate_limit
            )
            if rl_colli or st_colli == 429:
                raise MontaColliFetchError(
                    f"GET /order/{wid}/colli rate limited (HTTP 429)",
                    status_code=429,
                    rate_limited=True,
                )
            if not (200 <= st_colli < 300) and st_colli != 404:
                raise MontaColliFetchError(
                    f"GET /order/{wid}/colli failed with HTTP {st_colli}",
                    status_code=st_colli,
                    rate_limited=False,
                )
            if 200 <= st_colli < 300 and isinstance(body_colli, dict):
                boxes = []
                on_pallets = body_colli.get("ShippedBoxesOnPallets") or []
                not_on_pallets = body_colli.get("ShippedBoxesNotOnPallets") or []
                if on_pallets or not_on_pallets:
                    boxes.extend(on_pallets)
                    boxes.extend(not_on_pallets)
                elif isinstance(body_colli.get("ShippedPallets"), dict):
                    for pal in body_colli["ShippedPallets"].values():
                        if isinstance(pal, dict):
                            boxes.extend(pal.get("ShippedBoxes") or [])

                for box in boxes:
                    if not isinstance(box, dict):
                        continue
                    for prod in (box.get("ShippedProduct") or []):
                        if not isinstance(prod, dict):
                            continue
                        sku = str(prod.get("Sku") or prod.get("sku") or "").strip()
                        try:
                            q = float(prod.get("Quantity") or 0.0)
                        except (TypeError, ValueError):
                            q = 0.0
                        if sku and q > 0:
                            sku_qty[sku] += q

        if sku_qty:
            return dict(sku_qty)

        # Fallback: Order.Lines (only reached when /colli returned 2xx without products, or 404)
        lines = order_dict.get("Lines")
        if lines is None and wid:
            st_full, body_full, rl_full = self._request_get_with_429_retry(
                cfg, client, f"order/{quote(wid, safe='')}", wait_on_rate_limit=wait_on_rate_limit
            )
            if rl_full or st_full == 429:
                raise MontaColliFetchError(
                    f"GET /order/{wid} rate limited (HTTP 429)",
                    status_code=429,
                    rate_limited=True,
                )
            if not (200 <= st_full < 300) and st_full != 404:
                raise MontaColliFetchError(
                    f"GET /order/{wid} failed with HTTP {st_full}",
                    status_code=st_full,
                    rate_limited=False,
                )
            if 200 <= st_full < 300 and isinstance(body_full, dict):
                full_ord = body_full.get("Order") if isinstance(body_full.get("Order"), dict) else body_full
                lines = full_ord.get("Lines") or []

        for line in (lines or []):
            if not isinstance(line, dict):
                continue
            if line.get("IsFlyer") or line.get("Backorder"):
                continue
            sku = str(line.get("Sku") or line.get("sku") or "").strip()
            try:
                q = float(line.get("OrderedQuantity") or line.get("Quantity") or 0.0)
            except (TypeError, ValueError):
                q = 0.0
            if sku and q > 0:
                sku_qty[sku] += q

        return dict(sku_qty)

    # ------------------------------------------------------------------
    # Odoo origin / duplicate detection
    # ------------------------------------------------------------------
    @api.model
    def _is_odoo_originated_order(self, webshop_id, company):
        """
        Return True if ``webshop_id`` originated from an Odoo Sale Order or Odoo-pushed
        Stock Picking (excluding Monta-imported records).
        """
        clean_id = re.sub(r"^Test\s+", "", webshop_id or "", flags=re.IGNORECASE).strip()
        base_id = re.sub(r"-(?:PICK\d+|\d{8}|EXTRA\d+)$", "", clean_id, flags=re.IGNORECASE).strip()

        SaleOrder = self.env["sale.order"].sudo()
        Picking = self.env["stock.picking"].sudo()

        so_match = SaleOrder.search([
            ("monta_bun_import", "=", False),
            "|",
            ("name", "in", [webshop_id, clean_id, base_id]),
            ("monta_order_id", "in", [webshop_id, clean_id]),
        ], limit=1)
        if so_match:
            return True

        pick_match = Picking.search([
            ("monta_bun_import", "=", False),
            "|",
            ("monta_webshop_order_id", "in", [webshop_id, clean_id]),
            ("name", "in", [webshop_id, clean_id]),
        ], limit=1)
        return bool(pick_match)

    @api.model
    def _is_already_imported(self, cfg, webshop_id, eorder_guid, is_bun=True):
        """
        Strict idempotency guard across both SaleOrder and StockPicking.
        A cancelled import STAYS 'already imported' unless a Monta Admin
        explicitly allowed re-import (monta_allow_reimport=True).
        """
        SaleOrder = self.env["sale.order"].sudo()
        Picking = self.env["stock.picking"].sudo()
        company = cfg.bun_company_id

        blocking_tail = ["|", ("state", "!=", "cancel"), ("monta_allow_reimport", "=", False)]

        if is_bun and cfg.bun_partner_id:
            so_domain = [
                ("company_id", "=", company.id),
                ("client_order_ref", "=", webshop_id),
                ("partner_id", "=", cfg.bun_partner_id.id),
            ] + blocking_tail
            if SaleOrder.search(so_domain, limit=1):
                return True

        if eorder_guid:
            if SaleOrder.search([("monta_eorder_guid", "=", eorder_guid)] + blocking_tail, limit=1):
                return True
            if Picking.search([("monta_eorder_guid", "=", eorder_guid)] + blocking_tail, limit=1):
                return True

        if Picking.search([
            ("monta_bun_import", "=", True),
            ("monta_webshop_order_id", "=", webshop_id),
        ] + blocking_tail, limit=1):
            return True

        return False

    @api.model
    def _reset_allow_reimport_flags(self, cfg, webshop_id, eorder_guid=False):
        """Reset monta_allow_reimport back to False on cancelled records after a successful import."""
        SaleOrder = self.env["sale.order"].sudo()
        Picking = self.env["stock.picking"].sudo()

        so_domain = [
            ("state", "=", "cancel"),
            ("monta_allow_reimport", "=", True),
            ("monta_bun_import", "=", True),
        ]
        if eorder_guid:
            so_domain += ["|", ("client_order_ref", "=", webshop_id), ("monta_eorder_guid", "=", eorder_guid)]
        else:
            so_domain += [("client_order_ref", "=", webshop_id)]
        old_sos = SaleOrder.search(so_domain)
        if old_sos:
            old_sos.with_context(skip_monta_write_hook=True).write({"monta_allow_reimport": False})

        pk_domain = [
            ("state", "=", "cancel"),
            ("monta_allow_reimport", "=", True),
            ("monta_bun_import", "=", True),
        ]
        if eorder_guid:
            pk_domain += ["|", ("monta_webshop_order_id", "=", webshop_id), ("monta_eorder_guid", "=", eorder_guid)]
        else:
            pk_domain += [("monta_webshop_order_id", "=", webshop_id)]
        old_pks = Picking.search(pk_domain)
        if old_pks:
            old_pks.write({"monta_allow_reimport": False})

    # ------------------------------------------------------------------
    # Stock check, validation & backdating on Location 224
    # ------------------------------------------------------------------
    @api.model
    def _get_on_hand_at_location(self, product, location):
        quants = self.env["stock.quant"].sudo().search([
            ("product_id", "=", product.id),
            ("location_id", "child_of", location.id),
        ])
        return sum(q.quantity for q in quants)

    @api.model
    def _resolve_outgoing_picking_type(self, cfg, company):
        if cfg.bun_picking_type_id:
            return cfg.bun_picking_type_id
        if cfg.bun_warehouse_id and cfg.bun_warehouse_id.out_type_id:
            return cfg.bun_warehouse_id.out_type_id
        wh = self.env["stock.warehouse"].sudo().search([("company_id", "=", company.id)], limit=1)
        if wh and wh.out_type_id:
            return wh.out_type_id
        return self.env["stock.picking.type"].sudo().search([
            ("code", "=", "outgoing"),
            ("company_id", "=", company.id),
        ], limit=1)

    @api.model
    def _validate_and_backdate_picking(
        self,
        cfg,
        picking,
        src_location,
        shipped_dt,
        webshop_id,
        has_unknown_sku=False,
        auto_validate=True,
        sale_order=None,
    ):
        """
        Force source location (Monta/Stock 224), check stock availability without
        allowing negative auto-adjustments, validate if eligible, and stamp date_done
        & move dates to Monta's shipped_dt.
        Returns ``(validated_bool, error_or_None)``.
        """
        Log = self.env["monta.sale.log"].sudo()

        picking.sudo().write({
            "location_id": src_location.id,
            "scheduled_date": shipped_dt,
            "monta_bun_import": True,
            "monta_webshop_order_id": webshop_id,
            "monta_status": "Shipped",
            "monta_shipped_at": shipped_dt,
            "monta_delivery_date": shipped_dt.date(),
        })
        active_moves = picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if active_moves:
            active_moves.sudo().write({
                "location_id": src_location.id,
                "date": shipped_dt,
            })
        if picking.move_line_ids:
            picking.move_line_ids.sudo().write({"location_id": src_location.id})

        if picking.state == "draft":
            picking.sudo().action_confirm()

        if has_unknown_sku:
            reason = f"Order {webshop_id}: delivery {picking.name} left open due to unmapped/ambiguous SKU(s)."
            return False, reason

        if not auto_validate:
            picking.sudo().action_assign()
            return False, None

        # Explicit stock check on location 224 (never drive stock negative silently)
        shortages = []
        required_by_product = defaultdict(float)
        for move in active_moves:
            required_by_product[move.product_id] += move.product_uom_qty

        for prod, req_qty in required_by_product.items():
            on_hand = self._get_on_hand_at_location(prod, src_location)
            if on_hand + 1e-6 < req_qty:
                shortages.append(
                    f"{prod.display_name} (SKU {prod.default_code or prod.monta_sku or prod.id}): "
                    f"need {req_qty}, on-hand in {src_location.display_name} is {on_hand}"
                )

        if shortages:
            err_msg = (
                f"Insufficient stock in {src_location.display_name} for {webshop_id} "
                f"(picking {picking.name} left open): " + "; ".join(shortages)
            )
            Log.log_event(
                name=f"Insufficient Stock [{webshop_id}] - {picking.name}",
                payload={
                    "webshop_order_id": webshop_id,
                    "picking": picking.name,
                    "location": src_location.display_name,
                    "shortages": shortages,
                },
                level="error",
                sale_order=sale_order,
                picking=picking,
                category="bun_import",
            )
            cfg.notify_alert(f"Insufficient Stock for {webshop_id}", err_msg, target_record=picking)
            return False, err_msg

        # Never turn off product tracking: check if tracked moves have lots (or Odoo auto-reserves them).
        move_target_qty = {m.id: float(m.product_uom_qty or 0.0) for m in active_moves}
        missing_lots = picking._monta_find_missing_lot_moves(active_moves, move_target_qty)
        if missing_lots:
            try:
                picking.sudo().action_assign()
            except Exception:
                pass
            missing_lots = picking._monta_find_missing_lot_moves(active_moves, move_target_qty)

        if missing_lots:
            picking._monta_mark_waiting_for_lot(
                missing_lots,
                prefix="Shipped by Monta.",
                operation_type="shipment_confirm",
                monta_ref=webshop_id,
                retry_payload={
                    "bun_import": True,
                    "shipped_dt": fields.Datetime.to_string(shipped_dt),
                    "waiting_for_lot": True,
                },
                target_qty_map=move_target_qty,
            )
            return False, None

        picking._monta_apply_target_quantities_preserving_lots(active_moves, move_target_qty)

        res = picking.sudo().with_context(
            skip_backorder=True,
            picking_label_report=False,
            monta_skip_push=True,
            monta_automated_close=True,
        ).button_validate()

        if picking.state != "done":
            picking._monta_handle_validation_not_done(
                res,
                operation_type="shipment_confirm",
                monta_ref=webshop_id,
                retry_payload={
                    "bun_import": True,
                    "shipped_dt": fields.Datetime.to_string(shipped_dt),
                    "waiting_for_lot": True,
                },
            )
            return False, None

        picking._monta_backdate_done_picking(shipped_dt)
        picking._monta_record_lot_source_on_done()
        picking._monta_clear_waiting_for_lot()

        return True, None

    # ------------------------------------------------------------------
    # Booking Mode A: One Sale Order per BUN order (Ticket #7414)
    # ------------------------------------------------------------------
    @api.model
    def _import_bun_as_sale_order(self, cfg, order_dict, sku_qty_map, shipped_dt):
        """
        Create and confirm one Sale Order for a shipped BUN order, force coffee &
        transport taxes, keep invoice pending ('to invoice'), and validate the
        delivery from Monta/Stock (224) dated to shipped_dt.
        """
        Product = self.env["product.product"].sudo()
        SaleOrder = self.env["sale.order"].sudo().with_company(cfg.bun_company_id)
        SaleLine = self.env["sale.order.line"].sudo().with_company(cfg.bun_company_id)

        wid = str(order_dict.get("WebshopOrderId") or "").strip()
        guid = str(order_dict.get("MontaEorderGuid") or "").strip() or False
        eorder_id = int(order_dict.get("MontaEorderId") or 0)
        company = cfg.bun_company_id

        so_vals = {
            "company_id": company.id,
            "partner_id": cfg.bun_partner_id.id,
            "pricelist_id": cfg.bun_pricelist_id.id,
            "payment_term_id": cfg.bun_payment_term_id.id,
            "client_order_ref": wid,
            "date_order": shipped_dt,
            "origin": f"Monta {wid}",
            "monta_bun_import": True,
            "monta_eorder_guid": guid,
            "monta_order_id": wid,
            "monta_sync_state": "sent",
            "monta_status": "Shipped",
        }
        if cfg.bun_warehouse_id:
            so_vals["warehouse_id"] = cfg.bun_warehouse_id.id

        so = SaleOrder.with_context(skip_monta_write_hook=True).create(so_vals)

        has_unknown_sku = False
        for sku, shipped_qty in sku_qty_map.items():
            prod, err = Product.resolve_monta_primary_product(
                sku=sku,
                company=company,
                pricelist=cfg.bun_pricelist_id,
                allow_pricelist_fallback=True,
                log_errors=True,
                notify=True,
                context_ref=f"BUN Order {wid}",
                sale_order=so,
            )
            if not prod:
                has_unknown_sku = True
                continue

            line_vals = {
                "order_id": so.id,
                "product_id": prod.id,
                "product_uom_qty": shipped_qty,
                "tax_id": [Command.set([cfg.bun_coffee_tax_id.id])],
            }
            if prod.uom_id:
                line_vals["product_uom"] = prod.uom_id.id
            SaleLine.with_context(skip_monta_write_hook=True).create(line_vals)

        # Extra line: 1 x VERVOER (Transportation costs) with forced transport tax
        vervoer = cfg.bun_transport_product_id
        vervoer_vals = {
            "order_id": so.id,
            "product_id": vervoer.id,
            "product_uom_qty": 1.0,
            "tax_id": [Command.set([cfg.bun_transport_tax_id.id])],
            "sequence": 900,
        }
        if vervoer.uom_id:
            vervoer_vals["product_uom"] = vervoer.uom_id.id
        SaleLine.with_context(skip_monta_write_hook=True).create(vervoer_vals)

        # Confirm SO (picking push-back is blocked by monta_bun_import=True)
        so.with_context(skip_monta_write_hook=True, monta_skip_push=True).action_confirm()
        so.with_context(skip_monta_write_hook=True).write({"date_order": shipped_dt})

        pickings = so.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state != "cancel"
        )
        if not pickings and not has_unknown_sku:
            return so, True, None

        any_error = None
        for picking in pickings:
            pick_update = {
                "origin": f"BUN {wid}",
                "monta_bun_import": True,
                "monta_eorder_guid": guid,
                "monta_eorder_id": eorder_id,
                "monta_webshop_order_id": wid,
            }
            if cfg.bun_picking_type_id and picking.picking_type_id.id != cfg.bun_picking_type_id.id:
                pick_update["picking_type_id"] = cfg.bun_picking_type_id.id
            picking.sudo().write(pick_update)

            _ok, err = self._validate_and_backdate_picking(
                cfg=cfg,
                picking=picking,
                src_location=cfg.bun_location_id,
                shipped_dt=shipped_dt,
                webshop_id=wid,
                has_unknown_sku=has_unknown_sku,
                auto_validate=cfg.bun_auto_validate_delivery,
                sale_order=so,
            )
            if err:
                any_error = err

        if has_unknown_sku and not any_error:
            any_error = f"Order {wid} had unmapped/ambiguous SKU(s); delivery left open."

        return so, (any_error is None), any_error

    # ------------------------------------------------------------------
    # Booking Mode B & Portal Orders: Standalone Picking (+ optional Monthly SO link)
    # ------------------------------------------------------------------
    @api.model
    def _resolve_portal_partner(self, cfg, order_dict, company):
        consumer = order_dict.get("ConsumerDetails") or {}
        addr = consumer.get("DeliveryAddress") or consumer.get("InvoiceAddress") or {}
        email = (addr.get("EmailAddress") or "").strip()
        Partner = self.env["res.partner"].sudo()
        if email and email.lower() != "test@example.com":
            found = Partner.search([
                ("email", "=ilike", email),
                ("company_id", "in", [company.id, False]),
            ], limit=1)
            if found:
                return found
        if cfg.portal_default_partner_id:
            return cfg.portal_default_partner_id
        return cfg.bun_partner_id or company.partner_id

    @api.model
    def _import_as_standalone_picking(self, cfg, order_dict, sku_qty_map, shipped_dt, is_bun=False):
        """
        Create an outgoing stock.picking out of Monta/Stock (224) for a Monta-originated
        shipment (either a Monta Portal order, or a BUN order in picking_to_monthly_so mode).
        Optionally links BUN moves to cfg.bun_monthly_sale_order_id without creating
        a second delivery.
        """
        Product = self.env["product.product"].sudo()
        Picking = self.env["stock.picking"].sudo()
        SaleLine = self.env["sale.order.line"].sudo()

        company = cfg.bun_company_id
        wid = str(order_dict.get("WebshopOrderId") or "").strip()
        guid = str(order_dict.get("MontaEorderGuid") or "").strip() or False
        eorder_id = int(order_dict.get("MontaEorderId") or 0)

        partner = cfg.bun_partner_id if is_bun else self._resolve_portal_partner(cfg, order_dict, company)
        picking_type = self._resolve_outgoing_picking_type(cfg, company)
        src_loc = cfg.bun_location_id
        dest_loc = (
            (picking_type.default_location_dest_id if picking_type else False)
            or self.env.ref("stock.stock_location_customers", raise_if_not_found=False)
        )

        monthly_so = (
            cfg.bun_monthly_sale_order_id
            if (is_bun and cfg.bun_booking_mode == "picking_to_monthly_so" and cfg.bun_monthly_sale_order_id)
            else self.env["sale.order"]
        )

        has_unknown_sku = False
        move_commands = []
        for sku, shipped_qty in sku_qty_map.items():
            prod, _err = Product.resolve_monta_primary_product(
                sku=sku,
                company=company,
                pricelist=cfg.bun_pricelist_id if is_bun else None,
                allow_pricelist_fallback=is_bun,
                log_errors=True,
                notify=True,
                context_ref=f"{'BUN' if is_bun else 'Monta Portal'} Order {wid}",
                sale_order=monthly_so or None,
            )
            if not prod:
                has_unknown_sku = True
                continue

            sale_line_id = False
            if monthly_so:
                existing_line = monthly_so.order_line.filtered(
                    lambda l: l.product_id.id == prod.id and not l.display_type
                )[:1]
                if existing_line:
                    existing_line.with_context(
                        skip_monta_write_hook=True, monta_skip_stock_rule=True
                    ).write({"product_uom_qty": existing_line.product_uom_qty + shipped_qty})
                    sale_line_id = existing_line.id
                else:
                    sl_vals = {
                        "order_id": monthly_so.id,
                        "product_id": prod.id,
                        "product_uom_qty": shipped_qty,
                    }
                    if cfg.bun_coffee_tax_id:
                        sl_vals["tax_id"] = [Command.set([cfg.bun_coffee_tax_id.id])]
                    new_sl = SaleLine.with_context(
                        skip_monta_write_hook=True, monta_skip_stock_rule=True
                    ).create(sl_vals)
                    sale_line_id = new_sl.id

            move_commands.append(Command.create({
                "name": prod.display_name,
                "product_id": prod.id,
                "product_uom_qty": shipped_qty,
                "product_uom": prod.uom_id.id,
                "location_id": src_loc.id,
                "location_dest_id": dest_loc.id,
                "company_id": company.id,
                "date": shipped_dt,
                "sale_line_id": sale_line_id,
            }))

        if monthly_so and is_bun and cfg.bun_transport_product_id:
            vervoer = cfg.bun_transport_product_id
            v_line = monthly_so.order_line.filtered(lambda l: l.product_id.id == vervoer.id)[:1]
            if v_line:
                v_line.with_context(skip_monta_write_hook=True, monta_skip_stock_rule=True).write({
                    "product_uom_qty": v_line.product_uom_qty + 1.0
                })
            else:
                v_vals = {
                    "order_id": monthly_so.id,
                    "product_id": vervoer.id,
                    "product_uom_qty": 1.0,
                    "sequence": 900,
                }
                if cfg.bun_transport_tax_id:
                    v_vals["tax_id"] = [Command.set([cfg.bun_transport_tax_id.id])]
                SaleLine.with_context(skip_monta_write_hook=True, monta_skip_stock_rule=True).create(v_vals)

        if not move_commands:
            err = f"Order {wid}: zero mapped stock moves created (all SKUs unmapped)."
            return self.env["stock.picking"], False, err

        origin_label = f"BUN {wid}" if is_bun else f"Monta Portal {wid}"
        picking = Picking.with_context(monta_skip_push=True).create({
            "picking_type_id": picking_type.id,
            "partner_id": partner.id if partner else False,
            "origin": origin_label,
            "sale_id": monthly_so.id if monthly_so else False,
            "location_id": src_loc.id,
            "location_dest_id": dest_loc.id,
            "company_id": company.id,
            "scheduled_date": shipped_dt,
            "move_type": "direct",
            "monta_bun_import": True,
            "monta_eorder_guid": guid,
            "monta_eorder_id": eorder_id,
            "monta_webshop_order_id": wid,
            "move_ids": move_commands,
        })

        auto_val = cfg.bun_auto_validate_delivery if is_bun else cfg.portal_auto_validate_delivery
        _ok, err = self._validate_and_backdate_picking(
            cfg=cfg,
            picking=picking,
            src_location=src_loc,
            shipped_dt=shipped_dt,
            webshop_id=wid,
            has_unknown_sku=has_unknown_sku,
            auto_validate=auto_val,
            sale_order=monthly_so or None,
        )
        return picking, (err is None), err

    # ------------------------------------------------------------------
    # Single-order atomic import (advisory lock + re-check + failure tracking)
    # ------------------------------------------------------------------
    @api.model
    def _import_single_order_locked(
        self,
        cfg,
        client,
        ord_dict,
        shipped_dt,
        is_bun,
        wait_on_rate_limit=False,
    ):
        """
        Import a single shipped Monta order inside a savepoint under a per-order
        advisory lock, re-checking _is_already_imported AFTER acquiring the lock.
        Returns dict:
          {
            "outcome": "created" | "skipped_existing" | "skipped_locked" | "error",
            "sale_order": sale.order,
            "picking": stock.picking,
            "had_problem": bool,
            "error": str or None,
          }
        """
        Log = self.env["monta.sale.log"].sudo()
        Failure = self.env["monta.outbound.import.failure"].sudo()

        wid = str(ord_dict.get("WebshopOrderId") or "").strip()
        guid = str(ord_dict.get("MontaEorderGuid") or "").strip() or False

        if not self._try_lock_webshop_order_id(wid):
            _logger.info("[Monta Outbound] Order %s skipped: concurrent import holds lock.", wid)
            return {"outcome": "skipped_locked", "sale_order": self.env["sale.order"], "picking": self.env["stock.picking"], "had_problem": False, "error": None}

        # Re-check strictly AFTER acquiring the per-order lock
        if self._is_already_imported(cfg, wid, guid, is_bun=is_bun):
            Failure.mark_resolved(wid)
            return {"outcome": "skipped_existing", "sale_order": self.env["sale.order"], "picking": self.env["stock.picking"], "had_problem": False, "error": None}

        try:
            with self.env.cr.savepoint():
                sku_qty = self.extract_shipped_sku_quantities(
                    client, ord_dict, cfg=cfg, wait_on_rate_limit=wait_on_rate_limit
                )
                if not sku_qty:
                    err_msg = f"Order {wid}: empty shipped lines returned by Monta."
                    Log.log_event(
                        name=f"Monta Outbound Import [{wid}] - Empty Shipped Lines",
                        payload={
                            "webshop_order_id": wid,
                            "order": self._sanitize_order_payload_for_log(ord_dict, max_orders=1),
                        },
                        level="error",
                        category="bun_import",
                    )
                    Failure.record_not_created(
                        webshop_order_id=wid,
                        error_message=err_msg,
                        is_bun=is_bun,
                        eorder_guid=guid,
                        shipped_at=shipped_dt,
                    )
                    return {"outcome": "error", "sale_order": self.env["sale.order"], "picking": self.env["stock.picking"], "had_problem": True, "error": err_msg}

                if is_bun and cfg.bun_booking_mode == "sale_order_per_bun":
                    so, ok, err = self._import_bun_as_sale_order(cfg, ord_dict, sku_qty, shipped_dt)
                    picking = (
                        so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing" and p.state != "cancel")[:1]
                        if so
                        else self.env["stock.picking"]
                    )
                    created_any = bool(so)
                else:
                    picking, ok, err = self._import_as_standalone_picking(
                        cfg, ord_dict, sku_qty, shipped_dt, is_bun=is_bun
                    )
                    so = picking.sale_id if picking else self.env["sale.order"]
                    created_any = bool(picking)

                if not created_any:
                    Failure.record_not_created(
                        webshop_order_id=wid,
                        error_message=err or f"Order {wid}: nothing created.",
                        is_bun=is_bun,
                        eorder_guid=guid,
                        shipped_at=shipped_dt,
                    )
                    return {"outcome": "error", "sale_order": self.env["sale.order"], "picking": self.env["stock.picking"], "had_problem": True, "error": err}

                # Successful creation -> clear any monta_allow_reimport flag on old cancelled records
                self._reset_allow_reimport_flags(cfg, wid, eorder_guid=guid)

                waiting_for_lot = bool(picking and getattr(picking, "monta_waiting_for_lot", False))
                if not ok or err or waiting_for_lot:
                    prob_msg = err or (
                        picking.monta_waiting_lot_message
                        if waiting_for_lot and getattr(picking, "monta_waiting_lot_message", False)
                        else f"Order {wid} created but delivery {picking.name if picking else ''} needs attention."
                    )
                    Failure.record_created_with_problem(
                        webshop_order_id=wid,
                        error_message=prob_msg,
                        is_bun=is_bun,
                        eorder_guid=guid,
                        shipped_at=shipped_dt,
                        sale_order=so if so else None,
                        picking=picking if picking else None,
                    )
                else:
                    Failure.mark_resolved(wid, sale_order=so if so else None, picking=picking if picking else None)

                return {
                    "outcome": "created",
                    "sale_order": so,
                    "picking": picking,
                    "had_problem": bool(not ok or err),
                    "error": err,
                }
        except MontaColliFetchError as colli_exc:
            if colli_exc.rate_limited:
                _logger.warning("[Monta BUN Import] HTTP 429 on /colli for %s; stopping cleanly without failing order.", wid)
                return {
                    "outcome": "rate_limited",
                    "sale_order": self.env["sale.order"],
                    "picking": self.env["stock.picking"],
                    "had_problem": False,
                    "error": str(colli_exc),
                }
            err_txt = str(colli_exc)
            _logger.warning("[Monta BUN Import] /colli fetch failed for %s: %s", wid, err_txt)
            Log.log_event(
                name=f"Monta Outbound Import /colli Error [{wid}]",
                payload={"webshop_order_id": wid, "status_code": colli_exc.status_code, "error": err_txt},
                level="error",
                category="bun_import",
            )
            Failure.record_not_created(
                webshop_order_id=wid,
                error_message=err_txt,
                is_bun=is_bun,
                eorder_guid=guid,
                shipped_at=shipped_dt,
            )
            return {"outcome": "error", "sale_order": self.env["sale.order"], "picking": self.env["stock.picking"], "had_problem": True, "error": err_txt}
        except Exception as exc:
            _logger.exception("[Monta BUN Import] Failed importing %s", wid)
            err_txt = str(exc)
            Log.log_event(
                name=f"Monta Outbound Import Exception [{wid}]",
                payload={"webshop_order_id": wid, "error": err_txt},
                level="error",
                category="bun_import",
            )
            Failure.record_not_created(
                webshop_order_id=wid,
                error_message=err_txt,
                is_bun=is_bun,
                eorder_guid=guid,
                shipped_at=shipped_dt,
            )
            return {"outcome": "error", "sale_order": self.env["sale.order"], "picking": self.env["stock.picking"], "had_problem": True, "error": err_txt}

    # ------------------------------------------------------------------
    # Retry failed 'not_created' orders & re-import cancelled orders
    # ------------------------------------------------------------------
    @api.model
    def retry_failed_order(self, failure_rec, wait_on_rate_limit=False):
        """
        Retry one 'not_created' monta.outbound.import.failure directly via GET /order/<wid>.
        Always calls _is_already_imported first. Never duplicates 'created_with_problem'.
        Returns True if resolved/imported, False otherwise.
        """
        if not failure_rec or failure_rec.state == "resolved":
            return True
        if failure_rec.failure_kind == "created_with_problem":
            if failure_rec.picking_id and failure_rec.picking_id.state == "done":
                failure_rec.sudo().write({
                    "state": "resolved",
                    "resolved_at": fields.Datetime.now(),
                    "next_retry_at": False,
                })
                return True
            return False

        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled:
            return False
        ok_settings, _missing = self._validate_settings(cfg)
        if not ok_settings:
            return False

        wid = (failure_rec.webshop_order_id or "").strip()
        if not wid:
            return False

        # ALWAYS call _is_already_imported before every retry
        if self._is_already_imported(cfg, wid, failure_rec.monta_eorder_guid, is_bun=failure_rec.is_bun):
            failure_rec.sudo().write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
            })
            return True

        client = MontaClient(self.env, company=cfg.bun_company_id)
        st, body, rate_limited = self._request_get_with_429_retry(
            cfg, client, f"order/{quote(wid, safe='')}", wait_on_rate_limit=wait_on_rate_limit
        )
        if rate_limited:
            return False
        if not (200 <= st < 300) or not isinstance(body, dict):
            self.env["monta.outbound.import.failure"].sudo().record_not_created(
                webshop_order_id=wid,
                error_message=f"Retry GET /order/{wid} returned HTTP {st}",
                is_bun=failure_rec.is_bun,
                eorder_guid=failure_rec.monta_eorder_guid,
                shipped_at=failure_rec.shipped_at,
            )
            return False

        ord_dict = body.get("Order") if isinstance(body.get("Order"), dict) else body
        if ord_dict.get("Deleted"):
            failure_rec.sudo().write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
                "last_error": "Order deleted in Monta.",
            })
            return True

        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        start_dt = cfg.bun_start_date or fields.Datetime.from_string(_DEFAULT_BUN_START)
        shipped_raw = ord_dict.get("Shipped") or ord_dict.get("ShippedDate")
        shipped_dt = self._parse_monta_dt_to_utc_naive(shipped_raw, tz_name) or failure_rec.shipped_at
        if not shipped_dt or shipped_dt < start_dt:
            failure_rec.sudo().write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
                "last_error": "Order not shipped or before BUN start date.",
            })
            return True

        res = self._import_single_order_locked(
            cfg=cfg,
            client=client,
            ord_dict=ord_dict,
            shipped_dt=shipped_dt,
            is_bun=failure_rec.is_bun,
            wait_on_rate_limit=wait_on_rate_limit,
        )
        return res["outcome"] in ("created", "skipped_existing")

    @api.model
    def reimport_cancelled_order(self, source_record):
        """
        Monta Admins only: re-import a cancelled BUN/Portal order or delivery.
        Allowed ONLY when the order AND ALL its deliveries are cancelled.
        If any delivery is done (or open), raises a clear UserError.
        After successful import, resets monta_allow_reimport back to False.
        """
        if not (self.env.is_superuser() or self.env.user.has_group("base.group_system")):
            raise AccessError(_("Only Monta Administrators can re-import a cancelled BUN/Portal order."))

        if not source_record or len(source_record) != 1:
            raise UserError(_("Please select a single cancelled BUN/Portal order or delivery."))

        cfg = self.env["monta.config"].sudo().get_singleton()
        ok_settings, missing = self._validate_settings(cfg, for_dry_run=True)
        if not ok_settings:
            raise UserError(_("Missing Monta BUN settings: %s") % ", ".join(missing))

        if not getattr(source_record, "monta_bun_import", False):
            raise UserError(_("Only Monta-imported (BUN/Portal) orders can be re-imported here."))

        SaleOrder = self.env["sale.order"].sudo()
        Picking = self.env["stock.picking"].sudo()

        if source_record._name == "sale.order":
            so = source_record
            if so.state != "cancel":
                raise UserError(_("Order %s is not cancelled. Only cancelled orders can be imported again.") % so.name)
            wid = (so.client_order_ref or so.monta_order_id or "").strip()
            guid = (so.monta_eorder_guid or "").strip() or False
            related_pickings = so.picking_ids
            related_sos = so
        elif source_record._name == "stock.picking":
            pk = source_record
            if pk.state != "cancel":
                raise UserError(_("Delivery %s is not cancelled. Only cancelled deliveries can be imported again.") % pk.name)
            wid = (pk.monta_webshop_order_id or "").strip()
            guid = (pk.monta_eorder_guid or "").strip() or False
            so = pk.sale_id if (pk.sale_id and pk.sale_id.monta_bun_import) else SaleOrder.browse()
            related_sos = so
            related_pickings = (so.picking_ids | pk) if so else pk
        else:
            raise UserError(_("Unsupported record type for BUN re-import."))

        if not wid:
            raise UserError(_("No Monta order number found on this record."))

        # Gather ALL SOs & pickings matching this webshop_order_id / eorder_guid
        all_sos = related_sos | SaleOrder.search([
            ("monta_bun_import", "=", True),
            "|",
            ("client_order_ref", "=", wid),
            ("monta_order_id", "=", wid),
        ])
        if guid:
            all_sos |= SaleOrder.search([("monta_bun_import", "=", True), ("monta_eorder_guid", "=", guid)])

        all_picks = related_pickings | all_sos.mapped("picking_ids") | Picking.search([
            ("monta_bun_import", "=", True),
            ("monta_webshop_order_id", "=", wid),
        ])
        if guid:
            all_picks |= Picking.search([("monta_bun_import", "=", True), ("monta_eorder_guid", "=", guid)])

        # Strictly require order AND all its deliveries to be cancelled
        non_cancel_sos = all_sos.filtered(lambda o: o.state != "cancel")
        if non_cancel_sos:
            raise UserError(
                _("Cannot import %(wid)s again: order %(order)s is still %(state)s. Cancel it first.",
                  wid=wid, order=non_cancel_sos[0].name, state=non_cancel_sos[0].state)
            )
        non_cancel_picks = all_picks.filtered(lambda p: p.state != "cancel")
        if non_cancel_picks:
            done_picks = non_cancel_picks.filtered(lambda p: p.state == "done")
            bad = done_picks[0] if done_picks else non_cancel_picks[0]
            raise UserError(
                _("Cannot import %(wid)s again: delivery %(pick)s is %(state)s. The order and all its deliveries must be cancelled first.",
                  wid=wid, pick=bad.name, state=bad.state)
            )

        # Fetch order from Monta BEFORE unlocking
        client = MontaClient(self.env, company=cfg.bun_company_id)
        st, body, rate_limited = self._request_get_with_429_retry(
            cfg, client, f"order/{quote(wid, safe='')}", wait_on_rate_limit=False
        )
        if rate_limited:
            raise UserError(_("Monta returned HTTP 429 (rate limited). Please try again in a minute."))
        if not (200 <= st < 300) or not isinstance(body, dict):
            raise UserError(_("Could not fetch order %(wid)s from Monta (HTTP %(st)s).", wid=wid, st=st))

        ord_dict = body.get("Order") if isinstance(body.get("Order"), dict) else body
        if not ord_dict.get("WebshopOrderId"):
            ord_dict = dict(ord_dict, WebshopOrderId=wid)

        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        shipped_raw = ord_dict.get("Shipped") or ord_dict.get("ShippedDate")
        shipped_dt = self._parse_monta_dt_to_utc_naive(shipped_raw, tz_name)
        if not shipped_dt:
            raise UserError(_("Order %s is not marked as Shipped in Monta.") % wid)

        bun_prefix = (cfg.bun_prefix or "BUN").strip()
        is_bun = wid.upper().startswith(bun_prefix.upper())

        # Temporarily unlock cancelled records, import, and ALWAYS reset monta_allow_reimport back to False
        all_sos.with_context(skip_monta_write_hook=True).write({"monta_allow_reimport": True})
        all_picks.write({"monta_allow_reimport": True})
        try:
            res = self._import_single_order_locked(
                cfg=cfg,
                client=client,
                ord_dict=ord_dict,
                shipped_dt=shipped_dt,
                is_bun=is_bun,
                wait_on_rate_limit=False,
            )
        finally:
            all_sos.with_context(skip_monta_write_hook=True).write({"monta_allow_reimport": False})
            all_picks.write({"monta_allow_reimport": False})

        if res["outcome"] != "created":
            raise UserError(
                _("Re-import of %(wid)s did not create a new order: %(err)s",
                  wid=wid, err=res.get("error") or res["outcome"])
            )

        actor = self.env.user.name or self.env.user.login
        new_rec = res["sale_order"] or res["picking"]
        if hasattr(source_record, "message_post"):
            source_record.sudo().message_post(
                body=f"Monta BUN/Portal re-import triggered by {actor}. New record: {new_rec.name}.",
                subtype_xmlid="mail.mt_note",
            )
        return {
            "type": "ir.actions.act_window",
            "res_model": new_rec._name,
            "res_id": new_rec.id,
            "view_mode": "form",
            "target": "current",
        }

    # ------------------------------------------------------------------
    # C8: Dry Run (read-only preview, works even while bun_import_enable is OFF)
    # ------------------------------------------------------------------
    @api.model
    def _estimate_order_total(self, cfg, company, mapped_items, is_bun=True):
        """
        Compute the exact total price (incl. taxes) Odoo would calculate for this order
        without creating any sale.order or sale.order.line.
        """
        total = 0.0
        currency = company.currency_id
        partner = cfg.bun_partner_id or company.partner_id
        pricelist = cfg.bun_pricelist_id if is_bun else False

        def _line_total(prod, qty, tax):
            unit_price = float(prod.with_company(company).lst_price or 0.0)
            if pricelist and hasattr(pricelist, "_get_product_price"):
                try:
                    unit_price = float(pricelist.with_company(company)._get_product_price(prod, qty, currency=currency))
                except TypeError:
                    try:
                        unit_price = float(pricelist.with_company(company)._get_product_price(prod, qty))
                    except Exception:
                        pass
                except Exception:
                    pass
            if tax:
                try:
                    tax_res = tax.with_company(company).compute_all(
                        unit_price,
                        currency=currency,
                        quantity=qty,
                        product=prod,
                        partner=partner,
                    )
                    return float(tax_res.get("total_included", unit_price * qty))
                except Exception:
                    pass
            return unit_price * qty

        for prod, qty in mapped_items:
            total += _line_total(prod, qty, cfg.bun_coffee_tax_id if is_bun else False)

        if is_bun and cfg.bun_booking_mode == "sale_order_per_bun" and cfg.bun_transport_product_id:
            total += _line_total(cfg.bun_transport_product_id, 1.0, cfg.bun_transport_tax_id)

        return currency.round(total) if currency else round(total, 2)

    @api.model
    def run_outbound_import_dry_run(self, max_pages=_DRY_RUN_MAX_PAGES):
        """
        Strictly read-only preview of what BUN/Portal import would create.
        - Works even while bun_import_enable is OFF.
        - Scans at most 3 pages (reports has_more=True if more pages exist).
        - Creates NO sale.order, stock.picking, res.partner, or failure row.
        - Never modifies bun_last_sync, bun_first_raw_logged, or bun_round_*.
        - Never commits.
        - Writes ONE monta.sale.log entry with counts ONLY (zero customer PII).
        Returns dict with counts + preview lines (no customer name or address).
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        Log = self.env["monta.sale.log"].sudo()
        Product = self.env["product.product"].sudo()

        if not cfg or not cfg.enabled:
            raise UserError(_("Monta Global Sync is disabled in Monta Configuration."))

        ok_settings, missing = self._validate_settings(cfg, for_dry_run=True)
        if not ok_settings:
            raise UserError(_("Missing required BUN settings for dry run: %s") % ", ".join(missing))

        company = cfg.bun_company_id
        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        start_dt = cfg.bun_start_date or fields.Datetime.from_string(_DEFAULT_BUN_START)
        since_dt = cfg.bun_last_sync or start_dt
        if since_dt < start_dt:
            since_dt = start_dt

        client = MontaClient(self.env, company=company)
        page_cap = max(1, min(int(max_pages or _DRY_RUN_MAX_PAGES), _DRY_RUN_MAX_PAGES))

        by_wid = {}
        upd_orders, ok_upd, _rl_u, err_u = self._fetch_updated_since_orders(
            cfg, client, since_dt, start_dt, wait_on_rate_limit=False, log_first_raw=False
        )
        if ok_upd:
            for o in upd_orders:
                wid = str(o.get("WebshopOrderId") or "").strip()
                if wid:
                    by_wid[wid] = o

        query_since = max(start_dt, since_dt - timedelta(hours=2)) if cfg.bun_last_sync else start_dt
        created_lookback = min(query_since, since_dt - timedelta(days=14))
        min_created = start_dt - timedelta(days=14)
        if created_lookback < min_created:
            created_lookback = min_created

        pages_scanned = 0
        has_more = False
        for page in range(page_cap):
            rows, ok_p, _rl_p, _err_p = self._fetch_order_page(
                cfg, client, created_lookback, page, wait_on_rate_limit=False
            )
            if not ok_p:
                has_more = True
                break
            pages_scanned += 1
            if not rows:
                break
            for o in rows:
                wid = str(o.get("WebshopOrderId") or "").strip()
                if wid and wid not in by_wid:
                    by_wid[wid] = o
            if len(rows) < _ORDER_PAGE_SIZE:
                break
            if page == page_cap - 1:
                has_more = True

        bun_prefix = (cfg.bun_prefix or "BUN").strip()
        preview_lines = []
        would_create = 0
        already_imported_count = 0
        unknown_sku_orders = 0

        for wid, ord_dict in by_wid.items():
            if ord_dict.get("Deleted"):
                continue
            shipped_raw = ord_dict.get("Shipped") or ord_dict.get("ShippedDate")
            shipped_dt = self._parse_monta_dt_to_utc_naive(shipped_raw, tz_name)
            if not shipped_dt or shipped_dt < start_dt:
                continue

            is_bun = wid.upper().startswith(bun_prefix.upper())
            if not is_bun:
                if not cfg.portal_import_enable:
                    continue
                if self._is_odoo_originated_order(wid, company):
                    continue

            guid = str(ord_dict.get("MontaEorderGuid") or "").strip() or False
            already = self._is_already_imported(cfg, wid, guid, is_bun=is_bun)
            try:
                sku_qty = self.extract_shipped_sku_quantities(client, ord_dict, cfg=cfg, wait_on_rate_limit=False)
            except MontaColliFetchError:
                if already:
                    already_imported_count += 1
                else:
                    would_create += 1
                preview_lines.append({
                    "webshop_order_id": wid,
                    "shipped_at": shipped_dt,
                    "products_summary": "Could not read the quantities",
                    "total_qty": 0.0,
                    "unknown_skus": False,
                    "already_imported": already,
                    "estimated_total": 0.0,
                })
                continue

            mapped_items = []
            prod_labels = []
            unknown_skus = []
            total_qty = 0.0
            for sku, qty in sorted(sku_qty.items()):
                total_qty += float(qty or 0.0)
                prod, _err = Product.resolve_monta_primary_product(
                    sku=sku,
                    company=company,
                    pricelist=cfg.bun_pricelist_id if is_bun else None,
                    allow_pricelist_fallback=is_bun,
                    log_errors=False,
                    notify=False,
                )
                if prod:
                    mapped_items.append((prod, qty))
                    prod_labels.append(f"{sku} ({prod.display_name}) × {qty:g}")
                else:
                    unknown_skus.append(sku)
                    prod_labels.append(f"{sku} [UNKNOWN] × {qty:g}")

            if is_bun and cfg.bun_booking_mode == "sale_order_per_bun" and cfg.bun_transport_product_id:
                prod_labels.append(f"{cfg.bun_transport_product_id.display_name} × 1")

            est_total = self._estimate_order_total(cfg, company, mapped_items, is_bun=is_bun)

            if already:
                already_imported_count += 1
            else:
                would_create += 1
            if unknown_skus:
                unknown_sku_orders += 1

            preview_lines.append({
                "webshop_order_id": wid,
                "shipped_at": shipped_dt,
                "products_summary": "; ".join(prod_labels) if prod_labels else "(no shipped lines)",
                "total_qty": total_qty,
                "unknown_skus": ", ".join(unknown_skus) if unknown_skus else False,
                "already_imported": already,
                "estimated_total": est_total,
            })

        counts = {
            "checked": len(preview_lines),
            "would_create": would_create,
            "already_imported": already_imported_count,
            "unknown_sku_orders": unknown_sku_orders,
            "pages_scanned": pages_scanned,
            "has_more": has_more,
        }
        Log.log_event(
            name=(
                f"Monta BUN Dry Run — checked={counts['checked']} would_create={counts['would_create']} "
                f"already_imported={counts['already_imported']} unknown_sku={counts['unknown_sku_orders']} "
                f"pages={counts['pages_scanned']} has_more={counts['has_more']}"
            ),
            payload=counts,
            level="info",
            category="bun_dry_run",
        )
        return {
            **counts,
            "currency_id": company.currency_id.id if company.currency_id else False,
            "lines": preview_lines,
        }

    @api.model
    def action_open_dry_run_wizard(self):
        result = self.run_outbound_import_dry_run()
        note = (
            f"Showing first {_DRY_RUN_MAX_PAGES} pages only. More orders are available in Monta."
            if result["has_more"]
            else f"All matching orders fitted within {result['pages_scanned']} page(s)."
        )
        wiz = self.env["monta.bun.dry.run.wizard"].sudo().create({
            "checked_count": result["checked"],
            "would_create_count": result["would_create"],
            "already_imported_count": result["already_imported"],
            "unknown_sku_count": result["unknown_sku_orders"],
            "pages_scanned": result["pages_scanned"],
            "has_more": result["has_more"],
            "note": note,
            "currency_id": result["currency_id"],
            "line_ids": [Command.create(line) for line in result["lines"]],
        })
        return {
            "type": "ir.actions.act_window",
            "name": _("BUN Import Dry Run (Read-Only)"),
            "res_model": "monta.bun.dry.run.wizard",
            "res_id": wiz.id,
            "view_mode": "form",
            "target": "new",
        }

    # ------------------------------------------------------------------
    # Public entry points (cron + manual button)
    # ------------------------------------------------------------------
    @api.model
    def _cron_run_outbound_import(self):
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled or (not cfg.bun_import_enable and not cfg.portal_import_enable):
            return {"fetched": 0, "created": 0, "skipped_existing": 0, "errors": 0}
        if callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta Outbound Cron] Skipping run: shared HTTP 429 cooldown is active.")
            return {"fetched": 0, "created": 0, "skipped_existing": 0, "errors": 0}
        try:
            return self.run_outbound_import(allow_commit=True, wait_on_rate_limit=True)
        except Exception:
            _logger.exception("[Monta Outbound Cron] Outbound/BUN import failed")
            return {"fetched": 0, "created": 0, "skipped_existing": 0, "errors": 1}

    @api.model
    def run_outbound_import(
        self,
        max_pages_per_run=None,
        max_orders_per_run=None,
        allow_commit=False,
        wait_on_rate_limit=False,
    ):
        """
        Pull shipped Monta-originated orders (BUN + optional Portal orders) and
        book them idempotently in Odoo without pushing back to Monta.

        Resumable round pagination:
          - Reads up to max_pages_per_run (default 20) pages per run and up to
            max_orders_per_run (default 100) new orders per run.
          - Saves round position (bun_round_started_at, bun_round_created_since,
            bun_round_next_page, bun_round_updated_since_done) with a 1-page overlap.
          - Advances bun_last_sync ONLY when the entire round finishes, setting it
            to the START time of the round, and clears the saved position.
          - Commits after each order's savepoint closes when allow_commit=True
            (never in tests).
        """
        Log = self.env["monta.sale.log"].sudo()
        Failure = self.env["monta.outbound.import.failure"].sudo()
        cfg = self.env["monta.config"].sudo().get_singleton()

        summary = {
            "fetched": 0,
            "created": 0,
            "skipped_existing": 0,
            "errors": 0,
            "round_complete": False,
        }

        if not cfg or not cfg.enabled or (not cfg.bun_import_enable and not cfg.portal_import_enable):
            return summary

        if allow_commit and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta Outbound] Skipping run: shared HTTP 429 cooldown is active.")
            return summary

        ok_settings, missing = self._validate_settings(cfg)
        if not ok_settings:
            msg = "Monta Outbound / BUN Import skipped — missing required settings: " + ", ".join(missing)
            Log.log_event(
                name="Monta BUN Import Skipped (Missing Settings)",
                payload={"missing_settings": missing, "message": msg},
                level="error",
                category="bun_import",
            )
            return summary

        can_commit = bool(allow_commit) and not self._monta_in_test_mode()
        page_limit = max(1, int(max_pages_per_run or _MAX_ORDER_PAGES_PER_RUN))
        order_limit = max(1, int(max_orders_per_run or _MAX_NEW_ORDERS_PER_RUN))

        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        start_dt = cfg.bun_start_date or fields.Datetime.from_string(_DEFAULT_BUN_START)
        since_dt = cfg.bun_last_sync or start_dt
        if since_dt < start_dt:
            since_dt = start_dt

        # Auto-resolve any 'created_with_problem' failures whose delivery is now done
        done_problem_recs = Failure.search([
            ("failure_kind", "=", "created_with_problem"),
            ("state", "!=", "resolved"),
            ("picking_id.state", "=", "done"),
        ])
        if done_problem_recs:
            done_problem_recs.sudo().write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
            })

        # Retry due 'not_created' failures first (independent of 14-day lookback)
        now = fields.Datetime.now()
        seen_wids = set()
        due_failures = Failure.search([
            ("failure_kind", "=", "not_created"),
            ("state", "=", "pending"),
            "|",
            ("next_retry_at", "=", False),
            ("next_retry_at", "<=", now),
        ], limit=20, order="next_retry_at asc, id asc")
        for f_rec in due_failures:
            if allow_commit and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
                break
            if f_rec.webshop_order_id:
                seen_wids.add(f_rec.webshop_order_id.strip())
            self.retry_failed_order(f_rec, wait_on_rate_limit=wait_on_rate_limit)
            if can_commit:
                self._monta_commit_cursor()

        # Track ALL open failures (pending or needs_attention) so the page scan skips them
        # and only retry_failed_order() retries them on schedule (never twice, never early).
        open_failure_wids = set(
            Failure.search([("state", "in", ("pending", "needs_attention"))]).mapped("webshop_order_id")
        )

        # Start or resume a pagination round (keeping bun_last_sync unchanged until round completes)
        if cfg.bun_round_started_at and cfg.bun_round_created_since:
            round_started_at = cfg.bun_round_started_at
            round_created_since = cfg.bun_round_created_since
            next_page = max(0, int(cfg.bun_round_next_page or 0))
            updated_since_done = bool(cfg.bun_round_updated_since_done)
        else:
            round_started_at = fields.Datetime.now()
            query_since = max(start_dt, since_dt - timedelta(hours=2)) if cfg.bun_last_sync else start_dt
            round_created_since = min(query_since, since_dt - timedelta(days=14))
            min_created = start_dt - timedelta(days=14)
            if round_created_since < min_created:
                round_created_since = min_created
            next_page = 0
            updated_since_done = False
            cfg._monta_write_config_safe({
                "bun_round_started_at": round_started_at,
                "bun_round_created_since": round_created_since,
                "bun_round_next_page": 0,
                "bun_round_updated_since_done": False,
            }, allow_commit=can_commit)

        client = MontaClient(self.env, company=cfg.bun_company_id)
        bun_prefix = (cfg.bun_prefix or "BUN").strip()
        new_orders_created_this_run = 0
        hit_order_limit = False
        fetch_failed = False

        def _process_order_candidate(ord_dict):
            nonlocal new_orders_created_this_run, hit_order_limit
            if ord_dict.get("Deleted"):
                return "ignored"
            wid = str(ord_dict.get("WebshopOrderId") or "").strip()
            if not wid or wid in seen_wids:
                return "ignored"
            seen_wids.add(wid)

            shipped_raw = ord_dict.get("Shipped") or ord_dict.get("ShippedDate")
            shipped_dt = self._parse_monta_dt_to_utc_naive(shipped_raw, tz_name)
            if not shipped_dt or shipped_dt < start_dt:
                return "ignored"

            is_bun = wid.upper().startswith(bun_prefix.upper())
            if is_bun and not cfg.bun_import_enable:
                return "ignored"
            if not is_bun:
                if not cfg.portal_import_enable:
                    return "ignored"
                if self._is_odoo_originated_order(wid, cfg.bun_company_id):
                    return "ignored"

            guid = str(ord_dict.get("MontaEorderGuid") or "").strip() or False

            if self._is_already_imported(cfg, wid, guid, is_bun=is_bun):
                summary["fetched"] += 1
                summary["skipped_existing"] += 1
                return "skipped"

            # Skip orders that already have an open failure row (only retry_failed_order tries them)
            if wid in open_failure_wids:
                return "skipped_failed"

            # Check per-run new-order cap BEFORE creating so we stay on the current page
            if new_orders_created_this_run >= order_limit:
                hit_order_limit = True
                return "order_limit"

            summary["fetched"] += 1

            res = self._import_single_order_locked(
                cfg=cfg,
                client=client,
                ord_dict=ord_dict,
                shipped_dt=shipped_dt,
                is_bun=is_bun,
                wait_on_rate_limit=wait_on_rate_limit,
            )
            # Commit strictly AFTER the order's savepoint has closed (never in tests)
            if can_commit:
                self._monta_commit_cursor()

            if res["outcome"] == "rate_limited":
                return "rate_limited"
            if res["outcome"] == "created":
                summary["created"] += 1
                new_orders_created_this_run += 1
                if res["had_problem"]:
                    summary["errors"] += 1
                    open_failure_wids.add(wid)
                return "created"
            if res["outcome"] == "skipped_existing":
                summary["skipped_existing"] += 1
                return "skipped"
            if res["outcome"] == "skipped_locked":
                return "skipped"
            summary["errors"] += 1
            open_failure_wids.add(wid)
            return "error"

        # Phase 1: /order/updated_since (kept on the OLD bun_last_sync until round finishes)
        if not updated_since_done:
            upd_orders, ok_upd, rl_upd, err_upd = self._fetch_updated_since_orders(
                cfg,
                client,
                since_dt,
                start_dt,
                wait_on_rate_limit=wait_on_rate_limit,
                allow_commit=can_commit,
            )
            if not ok_upd:
                fetch_failed = True
                if not rl_upd:
                    summary["errors"] += 1
                Log.log_event(
                    name="Monta BUN Import Incomplete Fetch (/order/updated_since)",
                    payload={"error": err_upd, "rate_limited": rl_upd, "since": str(since_dt)},
                    level="info" if rl_upd else "error",
                    category="bun_import",
                )
            else:
                for ord_dict in upd_orders:
                    if allow_commit and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
                        fetch_failed = True
                        break
                    outcome = _process_order_candidate(ord_dict)
                    if outcome == "rate_limited":
                        fetch_failed = True
                        break
                    if outcome == "order_limit":
                        break
                if not hit_order_limit and not fetch_failed:
                    updated_since_done = True
                    cfg._monta_write_config_safe({"bun_round_updated_since_done": True}, allow_commit=can_commit)

        # Phase 2: Paged GET /order?created_since=... starting at next_page
        round_complete = False
        if not fetch_failed and not hit_order_limit:
            pages_fetched = 0
            page = next_page
            while pages_fetched < page_limit:
                if allow_commit and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
                    fetch_failed = True
                    cfg._monta_write_config_safe(
                        {"bun_round_next_page": max(0, page - 1) if pages_fetched > 0 else next_page},
                        allow_commit=can_commit,
                    )
                    break

                rows, ok_page, rl_page, err_page = self._fetch_order_page(
                    cfg, client, round_created_since, page, wait_on_rate_limit=wait_on_rate_limit
                )
                if not ok_page:
                    fetch_failed = True
                    if not rl_page:
                        summary["errors"] += 1
                    save_page = max(0, page - 1) if pages_fetched > 0 else next_page
                    cfg._monta_write_config_safe({"bun_round_next_page": save_page}, allow_commit=can_commit)
                    Log.log_event(
                        name=f"Monta BUN Import Incomplete Fetch (page {page})",
                        payload={"error": err_page, "page": page, "saved_next_page": save_page, "rate_limited": rl_page},
                        level="info" if rl_page else "error",
                        category="bun_import",
                    )
                    break

                if not rows:
                    round_complete = True
                    break

                for ord_dict in rows:
                    if allow_commit and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
                        fetch_failed = True
                        cfg._monta_write_config_safe({"bun_round_next_page": page}, allow_commit=can_commit)
                        break
                    outcome = _process_order_candidate(ord_dict)
                    if outcome == "rate_limited":
                        fetch_failed = True
                        cfg._monta_write_config_safe({"bun_round_next_page": page}, allow_commit=can_commit)
                        break
                    if outcome == "order_limit":
                        # Stay on this exact page so unread orders on it are never skipped
                        cfg._monta_write_config_safe({"bun_round_next_page": page}, allow_commit=can_commit)
                        break

                if fetch_failed or hit_order_limit:
                    break

                pages_fetched += 1
                if len(rows) < _ORDER_PAGE_SIZE:
                    round_complete = True
                    break

                if pages_fetched >= page_limit:
                    # Keep 1-page overlap: next run starts on the last page we just read
                    cfg._monta_write_config_safe({"bun_round_next_page": page}, allow_commit=can_commit)
                    break

                page += 1

        # Move bun_last_sync ONLY when the entire round is complete (to the START time of the round)
        if round_complete and updated_since_done and not fetch_failed and not hit_order_limit:
            cfg._monta_write_config_safe({
                "bun_last_sync": round_started_at,
                "bun_round_started_at": False,
                "bun_round_created_since": False,
                "bun_round_next_page": 0,
                "bun_round_updated_since_done": False,
            }, allow_commit=can_commit)
            summary["round_complete"] = True

        Log.log_event(
            name=(
                f"Monta BUN/Outbound Sync Summary — "
                f"fetched={summary['fetched']} created={summary['created']} "
                f"skipped={summary['skipped_existing']} errors={summary['errors']} "
                f"complete={summary['round_complete']}"
            ),
            payload={
                **summary,
                "since": str(since_dt),
                "round_started_at": str(round_started_at),
                "next_page": int(cfg.bun_round_next_page or 0),
            },
            level="error" if summary["errors"] > 0 else "info",
            category="bun_import",
        )
        if can_commit:
            self._monta_commit_cursor()
        return summary
