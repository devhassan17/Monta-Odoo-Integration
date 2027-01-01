# -*- coding: utf-8 -*-
"""
Step 3 (Issue 4) Comprehensive Verification Suite
==================================================

Tests BOTH:
  1. Simulated local unit tests (run directly via `python3 -m unittest`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step3`)

Covers all Step 3 requirements (points 1–7) and all 7 review corrections:
  - Switch ON/OFF for normal orders, subscription renewals, and Monta/Stock deliveries
    (default=False, clear OFF help text)
  - Toggle ON->OFF and OFF->ON with already-open deliveries
  - Cancel flow: 204/404/already cancelled, refused, "Order is not yet verified" (code 42),
    and timeout/5xx — never raising in action_cancel()
  - Correction 1: REPEATABLE READ SerializationFailure ('could not serialize access due
    to concurrent update') & lock_timeout: no write on picking, open outbound_cancel
    record created, cron cancels in fresh cursor, lock_timeout reset after try
  - Correction 2: Waiting cancel never gives up (never becomes failed_permanent);
    alerts ONCE after 6 tries and keeps retrying every 60 minutes until accepted/refused/shipped
  - Correction 3: 404 after push timeout cancels in Odoo and re-checks after 5 min;
    if found active in Monta, DELETEs it and writes a log note
  - Correction 4: "Sent to Monta, not shipped after 2 days" list uses monta_last_push,
    excludes weekends (2 business days Mon–Fri), includes DONE deliveries without relying
    on monta_shipped_at, shows last 30 days, and uses baseline date only for daily alert
  - Correction 5: Refused/waiting cancel on a cancelled Sale Order posts clear note on
    the order, keeps delivery in picking status queue, and closes it when Monta ships
  - Correction 6: Daily alert sends NO new emails; creates ONE Odoo To-Do activity per
    internal user (never portal/customer), updates yesterday's open activity instead of
    creating a second one, and runs at most once per day
  - Point 5: Open deliveries stay in status queue even when monta_status_group is
    'delivered' or 'returned'; low-stock closing failure alerts at most once per day
"""
import contextlib
import copy
import importlib.util
import json
import os
import sys
import types
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

try:
    import odoo as _real_odoo  # noqa: F401
    HAS_ODOO = hasattr(_real_odoo, "release")
except ImportError:
    HAS_ODOO = False


# ==============================================================================
# Simulated Odoo Runtime (only used when running outside real Odoo)
# ==============================================================================
if not HAS_ODOO:
    import html as _html
    import importlib
    from tests import test_step2_no_double_renewals as _s2

    if not hasattr(sys.modules["odoo.tools"], "html_escape"):
        sys.modules["odoo.tools"].html_escape = _html.escape

    _SimRecordSet = _s2._SimRecordSet
    _SimDB = _s2._SimDB
    _SimCursor = _s2._SimCursor
    _SimRegistry = _s2._SimRegistry
    _SimPostcommit = _s2._SimPostcommit
    _SimCompany = _s2._SimCompany
    _SimPartner = _s2._SimPartner
    _SimUom = _s2._SimUom
    _SimProduct = _s2._SimProduct
    _SimLocation = _s2._SimLocation
    _SimPickingType = _s2._SimPickingType
    _SimWarehouse = _s2._SimWarehouse
    _SimICP = _s2._SimICP
    _SimSaleLog = _s2._SimSaleLog
    _SimOrderStatus = _s2._SimOrderStatus
    _SimSaleOrderLine = _s2._SimSaleOrderLine
    _SimAccountMoveLine = _s2._SimAccountMoveLine
    _SimStockMove = _s2._SimStockMove
    _SimAccountMove = _s2._SimAccountMove

    RealStockPicking = _s2.RealStockPicking
    RealRetry = _s2.RealRetry
    RealStatusSyncSO = _s2.RealStatusSyncSO
    RealStatusSyncPicking = _s2.RealStatusSyncPicking
    MontaStatusNormalizer = _s2.MontaStatusNormalizer
    RealConfig = importlib.import_module("monta_pkg.models.monta_config").MontaConfig
    RealSaleOrder = importlib.import_module("monta_pkg.models.sale_order").SaleOrder
    _odoo_fields = sys.modules["odoo.fields"]

    class _FakePgError(Exception):
        def __init__(self, message, pgcode=None):
            super().__init__(message)
            self.pgcode = pgcode

    class _Step3DB(_SimDB):
        def __init__(self):
            super().__init__()
            self.lock_mode_for_pid = {}  # pid -> "timeout" | "serialization"
            self.lock_timeout_history = []
            self.current_lock_timeout = "0"
            self.picking_writes = []  # (pid, dict_of_vals)
            self.resolver_handler = None
            self.on_hand_by_prod = {}  # product_id -> float

    class _Step3Cursor(_SimCursor):
        def _make_env(self, ctx=None):
            return _Step3Env(self._db, self._registry, cursor=self, context=ctx or {})

        def execute(self, sql, params=None):
            sql_low = " ".join(str(sql).lower().split())
            params = params or ()
            self._last_rows = []
            if sql_low.startswith("show lock_timeout"):
                self._last_rows = [(self._db.current_lock_timeout,)]
                return
            if sql_low.startswith("set local lock_timeout"):
                val = str(params[0]) if params else sql_low.split("=")[-1].strip().strip("'")
                self._db.current_lock_timeout = val
                self._db.lock_timeout_history.append(val)
                return
            if ("for no key update" in sql_low or "for update" in sql_low) and "stock_picking" in sql_low:
                pid = params[0]
                self._db.row_lock_calls.append(pid)
                mode = self._db.lock_mode_for_pid.get(pid)
                if mode == "serialization":
                    raise _FakePgError(
                        "could not serialize access due to concurrent update",
                        pgcode="40001",
                    )
                if mode == "timeout" or pid in self._db.locked_picking_ids:
                    raise _FakePgError(
                        f"canceling statement due to lock timeout on relation stock_picking (id={pid})",
                        pgcode="55P03",
                    )
                rec = self._state.get("stock.picking", {}).get(pid)
                if rec:
                    self._last_rows = [(
                        rec.get("state"),
                        rec.get("monta_pushed", False),
                        rec.get("monta_push_state", "none"),
                        rec.get("monta_cancel_state", "none"),
                        rec.get("monta_webshop_order_id", False),
                    )]
                return
            return super().execute(sql, params)

    class _Step3Registry(_SimRegistry):
        def cursor(self):
            self._db.new_cursor_count += 1
            return _Step3Cursor(self._db, self, is_fresh_cursor=True)

    class _Step3Partner(_SimPartner):
        def activity_schedule(self, act_type_xmlid, user_id=None, summary="", note="", date_deadline=None, **kw):
            self.ensure_one()
            return self.env["mail.activity"].sudo().create({
                "res_model": self._name,
                "res_id": self.id,
                "user_id": user_id,
                "summary": summary,
                "note": note,
                "date_deadline": date_deadline,
            })

    class _Step3Users(_SimRecordSet):
        _name = "res.users"
        _fields = {
            "name": True,
            "login": True,
            "email": True,
            "active": True,
            "share": True,
            "partner_id": True,
            "is_internal": True,
        }

        def _defaults(self):
            return {"active": True, "share": False, "is_internal": True}

        @property
        def partner_id(self):
            pid = self._raw().get("partner_id")
            return self.env["res.partner"].browse(pid) if pid else self.env["res.partner"].browse()

        def has_group(self, xmlid):
            if xmlid == "base.group_user":
                return (not bool(self._raw().get("share", False))) and bool(self._raw().get("is_internal", True))
            return False

    class _Step3MailActivity(_SimRecordSet):
        _name = "mail.activity"
        _fields = {
            "res_model": True,
            "res_id": True,
            "user_id": True,
            "summary": True,
            "note": True,
            "date_deadline": True,
        }

    class _Step3MailMail(_SimRecordSet):
        _name = "mail.mail"
        _fields = {
            "subject": True,
            "email_to": True,
            "body_html": True,
        }

    class _Step3ConfigBase(_SimRecordSet):
        _name = "monta.config"
        _fields = {
            "name": True,
            "enabled": True,
            "base_url": True,
            "username": True,
            "password": True,
            "timeout": True,
            "is_staging_mode": True,
            "allowed_base_urls": True,
            "allowed_company_ids": True,
            "enable_route_filter": True,
            "monta_route_ids": True,
            "route_filter_skip_subscriptions": True,
            "validate_only_on_monta_shipped": True,
            "use_fixed_renewal_order_id": True,
            "unshipped_alert_since": True,
            "unshipped_last_alert_date": True,
            "warehouse_tz": True,
            "bun_location_id": True,
            "bun_picking_type_id": True,
            "alert_user_ids": True,
            "alert_emails": True,
            "origin": True,
        }

        def _defaults(self):
            return {
                "name": "Monta Configuration",
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "u",
                "password": "p",
                "timeout": 20,
                "is_staging_mode": False,
                "allowed_base_urls": "",
                "allowed_company_ids": [],
                "enable_route_filter": False,
                "monta_route_ids": [],
                "route_filter_skip_subscriptions": True,
                "validate_only_on_monta_shipped": False,
                "use_fixed_renewal_order_id": True,
                "unshipped_alert_since": False,
                "unshipped_last_alert_date": False,
                "warehouse_tz": "Europe/Amsterdam",
                "bun_location_id": False,
                "bun_picking_type_id": False,
                "alert_user_ids": [],
                "alert_emails": "",
                "origin": "",
            }

        @property
        def allowed_company_ids(self):
            return self.env["res.company"].browse(self._raw().get("allowed_company_ids") or [])

        @property
        def bun_location_id(self):
            lid = self._raw().get("bun_location_id")
            return self.env["stock.location"].browse(lid) if lid else self.env["stock.location"].browse()

        @property
        def bun_picking_type_id(self):
            tid = self._raw().get("bun_picking_type_id")
            return self.env["stock.picking.type"].browse(tid) if tid else self.env["stock.picking.type"].browse()

        @property
        def alert_user_ids(self):
            return self.env["res.users"].browse(self._raw().get("alert_user_ids") or [])

        def get_singleton(self):
            rec = self.search([], limit=1)
            if not rec:
                rec = self.create({"name": "Monta Configuration"})
            return rec

        def get_for_company(self, company):
            cfg = self.get_singleton()
            if not cfg.enabled:
                return None
            if cfg.allowed_company_ids and company and company.id not in cfg.allowed_company_ids.ids:
                return None
            return cfg

    class _Step3Config(RealConfig, _Step3ConfigBase):
        _name = "monta.config"
        allowed_company_ids = _Step3ConfigBase.allowed_company_ids
        bun_location_id = _Step3ConfigBase.bun_location_id
        bun_picking_type_id = _Step3ConfigBase.bun_picking_type_id
        alert_user_ids = _Step3ConfigBase.alert_user_ids
        get_singleton = _Step3ConfigBase.get_singleton
        get_for_company = _Step3ConfigBase.get_for_company
        write = RealConfig.write
        _monta_internal_alert_users = RealConfig._monta_internal_alert_users
        notify_alert = RealConfig.notify_alert

    class _Step3Retry(_SimRecordSet):
        _name = "monta.confirmation.retry"
        _fields = {
            "picking_id": True,
            "sale_order_id": True,
            "operation_type": True,
            "monta_ref": True,
            "state": True,
            "attempt_count": True,
            "max_attempts": True,
            "first_failed_at": True,
            "last_attempt_at": True,
            "next_retry_at": True,
            "resolved_at": True,
            "last_error": True,
            "payload_json": True,
        }

        def _defaults(self):
            return {"state": "pending", "attempt_count": 1, "max_attempts": 6}

        @property
        def picking_id(self):
            pid = self._raw().get("picking_id")
            return self.env["stock.picking"].browse(pid) if pid else self.env["stock.picking"].browse()

        _compute_backoff_next_dt = RealRetry._compute_backoff_next_dt
        record_failure = RealRetry.record_failure
        mark_resolved = RealRetry.mark_resolved
        _execute_single_retry = RealRetry._execute_single_retry
        _monta_in_test_mode = RealRetry._monta_in_test_mode
        _monta_commit_cursor = RealRetry._monta_commit_cursor
        process_due_cancel_retries = RealRetry.process_due_cancel_retries
        process_due_retries = RealRetry.process_due_retries

    class _Step3OutboundSvc(_SimRecordSet):
        _name = "monta.outbound.import.service"

        def _parse_monta_dt_to_utc_naive(self, val, tz_name="Europe/Amsterdam"):
            if isinstance(val, datetime):
                return val
            if isinstance(val, str) and val:
                return datetime.fromisoformat(val.replace("Z", "+00:00")).replace(tzinfo=None)
            return None

        def extract_shipped_sku_quantities(self, client, order_payload):
            return {}

        def _get_on_hand_at_location(self, prod, loc):
            return float(self.env._db.on_hand_by_prod.get(prod.id, 100.0))

    class _Step3SaleOrderBase(_SimRecordSet):
        _name = "sale.order"
        _fields = {
            "name": True,
            "state": True,
            "partner_id": True,
            "company_id": True,
            "warehouse_id": True,
            "monta_bun_import": True,
            "monta_order_id": True,
            "monta_sync_state": True,
            "monta_status": True,
            "monta_status_group": True,
            "monta_last_status_check": True,
            "monta_not_found": True,
            "monta_last_not_found_log_at": True,
            "subscription_state": True,
            "is_subscription": True,
            "plan_id": True,
            "create_date": True,
        }

        def _defaults(self):
            return {
                "state": "sale",
                "monta_bun_import": False,
                "monta_order_id": False,
                "monta_sync_state": "draft",
                "monta_status": False,
                "monta_status_group": False,
                "monta_last_status_check": False,
                "monta_not_found": False,
                "monta_last_not_found_log_at": False,
                "subscription_state": False,
                "is_subscription": False,
                "plan_id": False,
            }

        @property
        def partner_id(self):
            pid = self._raw().get("partner_id")
            return self.env["res.partner"].browse(pid) if pid else self.env["res.partner"].browse()

        @property
        def company_id(self):
            cid = self._raw().get("company_id")
            return self.env["res.company"].browse(cid) if cid else self.env["res.company"].browse()

        @property
        def warehouse_id(self):
            wid = self._raw().get("warehouse_id")
            return self.env["stock.warehouse"].browse(wid) if wid else self.env["stock.warehouse"].browse()

        @property
        def picking_ids(self):
            return self.env["stock.picking"].search([("sale_id", "=", self.id)], order="id asc")

        @property
        def order_line(self):
            return self.env["sale.order.line"].search([("order_id", "=", self.id)], order="id asc")

        @property
        def invoice_ids(self):
            return self.env["account.move"].search([("sale_order_id", "=", self.id)], order="id asc")

        def _is_company_allowed(self):
            return bool(self.env["monta.config"].get_for_company(self.company_id))

        def _monta_request(self, method, path, payload=None, headers=None):
            self.env.registry.http_calls.append((method, path, copy.deepcopy(payload)))
            if self.env.registry.http_handler:
                return self.env.registry.http_handler(method, path, payload)
            return 200, {"OrderId": 9001}

        def _prepare_monta_lines_from_components(self, components):
            return [
                {"Sku": p.default_code or f"SKU-{p.id}", "OrderedQuantity": int(q), "Description": p.name}
                for p, q in components
                if int(q) > 0
            ]

        def _prepare_monta_order_payload(self):
            return {
                "WebshopOrderId": self.name,
                "Reference": self.name,
                "Lines": [],
                "Invoice": {"WebshopFactuurID": 1, "AmountInclTax": 10.0, "TotalTax": 1.0, "Currency": "EUR"},
            }

        def with_context(self, **kw):
            new_ctx = dict(self.env.context)
            new_ctx.update(kw)
            new_env = type(self.env)(self.env._db, self.env.registry, cursor=self.env.cr, context=new_ctx)
            return new_env[self._name].browse(self._ids)

        def action_cancel(self):
            # Mimic Odoo sale_stock._action_cancel(): cancel non-done pickings, then set state='cancel'
            for order in self:
                open_picks = order.picking_ids.filtered(lambda p: p.state != "done")
                if open_picks:
                    open_picks.action_cancel()
                order.write({"state": "cancel"})
            return True

    class _Step3SaleOrder(RealSaleOrder, _Step3SaleOrderBase):
        _name = "sale.order"
        partner_id = _Step3SaleOrderBase.partner_id
        company_id = _Step3SaleOrderBase.company_id
        warehouse_id = _Step3SaleOrderBase.warehouse_id
        picking_ids = _Step3SaleOrderBase.picking_ids
        order_line = _Step3SaleOrderBase.order_line
        invoice_ids = _Step3SaleOrderBase.invoice_ids
        _is_company_allowed = _Step3SaleOrderBase._is_company_allowed
        _monta_request = _Step3SaleOrderBase._monta_request
        _prepare_monta_lines_from_components = _Step3SaleOrderBase._prepare_monta_lines_from_components
        _prepare_monta_order_payload = _Step3SaleOrderBase._prepare_monta_order_payload
        action_cancel = RealSaleOrder.action_cancel
        _monta_delete = RealSaleOrder._monta_delete
        _monta_create_subscription_delivery = _s2.RealSubSync._monta_create_subscription_delivery
        _monta_check_existing_delivery_both_cursors = _s2.RealSubSync._monta_check_existing_delivery_both_cursors
        _monta_find_existing_period_delivery_in_env = _s2.RealSubSync._monta_find_existing_period_delivery_in_env
        _monta_in_test_mode = RealStatusSyncSO._monta_in_test_mode
        _monta_maybe_commit = RealStatusSyncSO._monta_maybe_commit
        _monta_backfill_status_groups = RealStatusSyncSO._monta_backfill_status_groups

    class _Step3StockPickingBase(_SimRecordSet):
        _name = "stock.picking"

        def with_context(self, **kw):
            new_ctx = dict(self.env.context)
            new_ctx.update(kw)
            new_env = type(self.env)(self.env._db, self.env.registry, cursor=self.env.cr, context=new_ctx)
            return new_env[self._name].browse(self._ids)

        def __or__(self, other):
            ids = list(self._ids)
            for rid in other._ids:
                if rid not in ids:
                    ids.append(rid)
            return self.browse(ids)

        def write(self, vals):
            for rid in self._ids:
                self.env._db.picking_writes.append((rid, dict(vals)))
            return super().write(vals)

        def activity_schedule(self, act_type_xmlid, user_id=None, summary="", note="", date_deadline=None, **kw):
            self.ensure_one()
            return self.env["mail.activity"].sudo().create({
                "res_model": self._name,
                "res_id": self.id,
                "user_id": user_id,
                "summary": summary,
                "note": note,
                "date_deadline": date_deadline,
            })

        def action_confirm(self):
            for p in self:
                if p.state == "draft":
                    p.write({"state": "confirmed"})
            return True

        def action_assign(self):
            for p in self:
                if p.state == "confirmed":
                    p.write({"state": "assigned"})
            return True

        def action_cancel(self):
            for p in self:
                p.write({"state": "cancel"})
            return True

        def button_validate(self):
            for p in self:
                p.write({"state": "done"})
                for m in p.move_ids:
                    m.write({"state": "done"})
            return True

    class _Step3StockPicking(RealStockPicking, _Step3StockPickingBase):
        _name = "stock.picking"
        _fields = {
            "name": True,
            "state": True,
            "picking_type_id": True,
            "picking_type_code": True,
            "partner_id": True,
            "origin": True,
            "sale_id": True,
            "location_id": True,
            "location_dest_id": True,
            "company_id": True,
            "move_type": True,
            "date_done": True,
            "monta_pushed": True,
            "monta_webshop_order_id": True,
            "monta_last_push": True,
            "monta_bun_import": True,
            "monta_status": True,
            "monta_status_group": True,
            "monta_status_code": True,
            "monta_track_trace": True,
            "monta_delivery_date": True,
            "monta_shipped_at": True,
            "monta_confirm_error": True,
            "monta_last_status_check": True,
            "monta_not_found": True,
            "monta_last_not_found_log_at": True,
            "monta_renewal_invoice_id": True,
            "monta_renewal_period_start": True,
            "monta_is_extra_delivery": True,
            "monta_push_state": True,
            "monta_push_queued_at": True,
            "monta_push_error": True,
            "monta_push_attempts": True,
            "monta_push_next_retry_at": True,
            "monta_push_last_error_kind": True,
            "monta_cancel_state": True,
            "monta_cancel_error": True,
            "monta_cancel_requested_at": True,
            "monta_last_stock_alert_date": True,
            "create_date": True,
        }

        def _defaults(self):
            return {
                "state": "draft",
                "picking_type_code": "outgoing",
                "monta_pushed": False,
                "monta_webshop_order_id": False,
                "monta_last_push": False,
                "monta_bun_import": False,
                "monta_status": False,
                "monta_status_group": False,
                "monta_status_code": False,
                "monta_track_trace": False,
                "monta_delivery_date": False,
                "monta_shipped_at": False,
                "monta_confirm_error": False,
                "monta_last_status_check": False,
                "monta_not_found": False,
                "monta_last_not_found_log_at": False,
                "monta_renewal_invoice_id": False,
                "monta_renewal_period_start": False,
                "monta_is_extra_delivery": False,
                "monta_push_state": "none",
                "monta_push_queued_at": False,
                "monta_push_error": False,
                "monta_push_attempts": 0,
                "monta_push_next_retry_at": False,
                "monta_push_last_error_kind": False,
                "monta_cancel_state": "none",
                "monta_cancel_error": False,
                "monta_cancel_requested_at": False,
                "monta_last_stock_alert_date": False,
            }

        @property
        def move_line_ids(self):
            return self.env["stock.move"].browse()

        def create(self, vals):
            if isinstance(vals, dict) and not vals.get("name"):
                vals = dict(vals)
                vals["name"] = f"WH/OUT/{self.env._db.next_ids.get('stock.picking', 0) + 1:05d}"
            return super().create(vals)

        # Bind all Step 3 + Step 2 + Step 1 StockPicking methods
        _monta_get_warehouse_tz = RealStockPicking._monta_get_warehouse_tz
        _monta_today_in_warehouse_tz = RealStockPicking._monta_today_in_warehouse_tz
        _monta_subtract_business_days = RealStockPicking._monta_subtract_business_days
        _monta_unshipped_2d_base_domain = RealStockPicking._monta_unshipped_2d_base_domain
        _monta_unshipped_2d_domain = RealStockPicking._monta_unshipped_2d_domain
        _monta_unshipped_2d_unchecked_domain = RealStockPicking._monta_unshipped_2d_unchecked_domain
        action_open_unshipped_2d_pickings = RealStockPicking.action_open_unshipped_2d_pickings
        _cron_monta_alert_unshipped_2d = RealStockPicking._cron_monta_alert_unshipped_2d
        _monta_log_not_sent_reason = RealStockPicking._monta_log_not_sent_reason
        _is_monta_push_eligible = RealStockPicking._is_monta_push_eligible
        _monta_is_first_delivery = RealStockPicking._monta_is_first_delivery
        _monta_extract_invoice_deferred_start_date = RealStockPicking._monta_extract_invoice_deferred_start_date
        _monta_is_first_posted_invoice = RealStockPicking._monta_is_first_posted_invoice
        _monta_is_base_webshop_id = RealStockPicking._monta_is_base_webshop_id
        _monta_is_renewal_picking = RealStockPicking._monta_is_renewal_picking
        _monta_resolve_picking_invoice = RealStockPicking._monta_resolve_picking_invoice
        _monta_next_extra_webshop_order_id = RealStockPicking._monta_next_extra_webshop_order_id
        _monta_find_blocking_other_picking = RealStockPicking._monta_find_blocking_other_picking
        _monta_record_push_error = RealStockPicking._monta_record_push_error
        _monta_record_push_pending = RealStockPicking._monta_record_push_pending
        _monta_classify_pending_error_kind = RealStockPicking._monta_classify_pending_error_kind
        _monta_make_webshop_order_id = RealStockPicking._monta_make_webshop_order_id
        _prepare_monta_lines = RealStockPicking._prepare_monta_lines
        _monta_prepare_payload = RealStockPicking._monta_prepare_payload
        _monta_delivery_label = RealStockPicking._monta_delivery_label
        _monta_format_qty = RealStockPicking._monta_format_qty
        _monta_move_has_valid_lots = RealStockPicking._monta_move_has_valid_lots
        _monta_find_missing_lot_moves = RealStockPicking._monta_find_missing_lot_moves
        _monta_format_waiting_lot_message = RealStockPicking._monta_format_waiting_lot_message
        _monta_post_lot_note_once = RealStockPicking._monta_post_lot_note_once
        _monta_mark_waiting_for_lot = RealStockPicking._monta_mark_waiting_for_lot
        _monta_clear_waiting_for_lot = RealStockPicking._monta_clear_waiting_for_lot
        _monta_backdate_done_picking = RealStockPicking._monta_backdate_done_picking
        _monta_record_lot_source_on_done = RealStockPicking._monta_record_lot_source_on_done
        _monta_handle_validation_not_done = RealStockPicking._monta_handle_validation_not_done
        _monta_apply_target_quantities_preserving_lots = RealStockPicking._monta_apply_target_quantities_preserving_lots
        _monta_get_cached_waiting_target_qty = RealStockPicking._monta_get_cached_waiting_target_qty
        _monta_auto_validate_immediately = RealStockPicking._monta_auto_validate_immediately
        _monta_convert_qty_between_uoms = RealStockPicking._monta_convert_qty_between_uoms
        _monta_validate_on_shipped_confirmation = RealStockPicking._monta_validate_on_shipped_confirmation
        _monta_in_test_mode = RealStockPicking._monta_in_test_mode
        _monta_acquire_picking_row_lock = RealStockPicking._monta_acquire_picking_row_lock
        _monta_acquire_picking_cancel_lock = RealStockPicking._monta_acquire_picking_cancel_lock
        _monta_has_open_cancel_retry = RealStockPicking._monta_has_open_cancel_retry
        _monta_try_advisory_xact_lock = RealStockPicking._monta_try_advisory_xact_lock
        _monta_is_transient_push_failure = RealStockPicking._monta_is_transient_push_failure
        _monta_verify_duplicate_exists = RealStockPicking._monta_verify_duplicate_exists
        _monta_finalize_sent_picking = RealStockPicking._monta_finalize_sent_picking
        _monta_queue_push_after_commit = RealStockPicking._monta_queue_push_after_commit
        _monta_dispatch_postcommit_ids = RealStockPicking._monta_dispatch_postcommit_ids
        _cron_monta_process_pending_pushes = RealStockPicking._cron_monta_process_pending_pushes
        _monta_queue_locked_push_retry = RealStockPicking._monta_queue_locked_push_retry
        _monta_execute_push_locked = RealStockPicking._monta_execute_push_locked
        action_push_to_monta = RealStockPicking.action_push_to_monta
        _monta_is_duplicate_exists_error = RealStockPicking._monta_is_duplicate_exists_error
        _monta_extract_monta_ref = RealStockPicking._monta_extract_monta_ref
        action_confirm = RealStockPicking.action_confirm
        _monta_classify_cancel_response = RealStockPicking._monta_classify_cancel_response
        _monta_post_internal_note = RealStockPicking._monta_post_internal_note
        _monta_had_timeout_push = RealStockPicking._monta_had_timeout_push
        _monta_queue_cancel_retry_without_picking_write = RealStockPicking._monta_queue_cancel_retry_without_picking_write
        _monta_send_cancel_request = RealStockPicking._monta_send_cancel_request
        _monta_apply_cancel_outcome = RealStockPicking._monta_apply_cancel_outcome
        _monta_execute_pending_cancel_retry = RealStockPicking._monta_execute_pending_cancel_retry
        _monta_execute_cancel_verify_after_timeout = RealStockPicking._monta_execute_cancel_verify_after_timeout
        _monta_handle_status_cancelled_in_monta = RealStockPicking._monta_handle_status_cancelled_in_monta
        _monta_handle_cancel_refused_already_shipped = RealStockPicking._monta_handle_cancel_refused_already_shipped
        _monta_needs_cancel_after_uncertain_push = RealStockPicking._monta_needs_cancel_after_uncertain_push
        action_cancel = RealStockPicking.action_cancel
        action_send_renewal_to_monta = RealStockPicking.action_send_renewal_to_monta
        _monta_is_base_picking_of_so = RealStatusSyncPicking._monta_is_base_picking_of_so
        _monta_candidate_reference = RealStatusSyncPicking._monta_candidate_reference
        _monta_base_picking_sync_domain = RealStatusSyncPicking._monta_base_picking_sync_domain
        _monta_select_pickings_for_status_sync = RealStatusSyncPicking._monta_select_pickings_for_status_sync
        _monta_stamp_picking_check_time = RealStatusSyncPicking._monta_stamp_picking_check_time
        _monta_sync_batch = RealStatusSyncPicking._monta_sync_batch

    class _Step3Env:
        def __init__(self, db=None, registry=None, cursor=None, context=None):
            self._db = db or _Step3DB()
            self.registry = registry or _Step3Registry(self._db)
            self.cr = cursor or _Step3Cursor(self._db, self.registry)
            self.context = dict(context or {})
            self._models = {
                "res.company": _SimCompany(self),
                "res.partner": _Step3Partner(self),
                "res.users": _Step3Users(self),
                "mail.activity": _Step3MailActivity(self),
                "mail.mail": _Step3MailMail(self),
                "uom.uom": _SimUom(self),
                "product.product": _SimProduct(self),
                "stock.location": _SimLocation(self),
                "stock.picking.type": _SimPickingType(self),
                "stock.warehouse": _SimWarehouse(self),
                "monta.config": _Step3Config(self),
                "ir.config_parameter": _SimICP(self),
                "monta.sale.log": _SimSaleLog(self),
                "monta.order.status": _SimOrderStatus(self),
                "monta.confirmation.retry": _Step3Retry(self),
                "monta.outbound.import.service": _Step3OutboundSvc(self),
                "sale.order": _Step3SaleOrder(self),
                "sale.order.line": _SimSaleOrderLine(self),
                "account.move": _SimAccountMove(self),
                "account.move.line": _SimAccountMoveLine(self),
                "stock.picking": _Step3StockPicking(self),
                "stock.move": _SimStockMove(self),
            }

        def __getitem__(self, name):
            return self._models[name]

        def __contains__(self, name):
            return name in self._models

        def ref(self, xmlid, raise_if_not_found=True):
            if xmlid == "stock.stock_location_customers":
                loc = self["stock.location"].search([("name", "=", "Customers")], limit=1)
                if loc:
                    return loc
            if raise_if_not_found:
                raise ValueError(xmlid)
            return None

        @property
        def company(self):
            return self["res.company"].search([], limit=1)

        def is_superuser(self):
            return True


# ==============================================================================
# 1. Local Simulated Unit Test Suite (runs outside Odoo)
# ==============================================================================
@unittest.skipIf(HAS_ODOO, "Simulated suite runs locally outside Odoo; real Odoo runs TestStep3DoneAndCancelOdoo.")
class TestStep3DoneAndCancelUnit(unittest.TestCase):
    def setUp(self):
        self.db = _Step3DB()
        self.registry = _Step3Registry(self.db)
        self.env = _Step3Env(self.db, self.registry)

        self.company = self.env["res.company"].create({"name": "Moyee Coffee"})
        self.loc_stock = self.env["stock.location"].create({"name": "WH/Stock"})
        self.loc_monta = self.env["stock.location"].create({"name": "Monta/Stock"})
        self.loc_cust = self.env["stock.location"].create({"name": "Customers"})
        self.ptype_out = self.env["stock.picking.type"].create({
            "name": "Delivery Orders",
            "code": "outgoing",
            "company_id": self.company.id,
            "default_location_src_id": self.loc_stock.id,
            "default_location_dest_id": self.loc_cust.id,
        })
        self.wh = self.env["stock.warehouse"].create({
            "name": "Main WH",
            "company_id": self.company.id,
            "out_type_id": self.ptype_out.id,
            "lot_stock_id": self.loc_stock.id,
        })
        self.uom = self.env["uom.uom"].create({"name": "Units"})
        self.product = self.env["product.product"].create({
            "name": "Moyee Espresso 1kg",
            "default_code": "MOY-ESP-1KG",
            "type": "product",
            "uom_id": self.uom.id,
        })
        self.partner = self.env["res.partner"].create({"name": "Customer One", "email": "cust@example.com"})

        # Internal users & a portal/customer user for alert tests
        self.p_int1 = self.env["res.partner"].create({"name": "Supply Chain Alice", "email": "alice@moyeecoffee.com"})
        self.p_int2 = self.env["res.partner"].create({"name": "Finance Bob", "email": "bob@moyeecoffee.com"})
        self.p_portal = self.env["res.partner"].create({"name": "Portal Customer", "email": "portal@customer.com"})
        self.u_int1 = self.env["res.users"].create({
            "name": "Alice", "login": "alice", "email": "alice@moyeecoffee.com",
            "share": False, "partner_id": self.p_int1.id,
        })
        self.u_int2 = self.env["res.users"].create({
            "name": "Bob", "login": "bob", "email": "bob@moyeecoffee.com",
            "share": False, "partner_id": self.p_int2.id,
        })
        self.u_portal = self.env["res.users"].create({
            "name": "Portal", "login": "portal", "email": "portal@customer.com",
            "share": True, "partner_id": self.p_portal.id,
        })

        self.cfg = self.env["monta.config"].create({
            "name": "Monta Configuration",
            "enabled": True,
            "validate_only_on_monta_shipped": False,
            "use_fixed_renewal_order_id": True,
            "bun_location_id": self.loc_monta.id,
            "alert_user_ids": [self.u_int1.id, self.u_int2.id, self.u_portal.id],
            "alert_emails": "ops@moyeecoffee.com",
        })
        self.env.cr.commit()

    def _new_env(self, ctx=None):
        return _Step3Env(self.db, self.registry, context=ctx)

    def _make_so_and_picking(self, name, is_sub=False, loc_id=None, origin=None, wid=None, pushed=False,
                             push_state="none", push_attempts=0, push_last_kind=False, push_error=False,
                             state="assigned", last_push=False, status_group=False, status=False,
                             last_status_check=False):
        env = self._new_env()
        so = env["sale.order"].create({
            "name": name,
            "partner_id": self.partner.id,
            "company_id": self.company.id,
            "warehouse_id": self.wh.id,
            "is_subscription": is_sub,
            "subscription_state": "3_progress" if is_sub else False,
        })
        env["sale.order.line"].create({
            "order_id": so.id,
            "product_id": self.product.id,
            "product_uom_qty": 1.0,
            "product_uom": self.uom.id,
        })
        p = env["stock.picking"].create({
            "picking_type_id": self.ptype_out.id,
            "picking_type_code": "outgoing",
            "partner_id": self.partner.id,
            "sale_id": so.id,
            "company_id": self.company.id,
            "location_id": loc_id or self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "origin": origin or name,
            "state": state,
            "monta_webshop_order_id": wid if wid is not None else name,
            "monta_pushed": pushed,
            "monta_push_state": push_state,
            "monta_push_attempts": push_attempts,
            "monta_push_last_error_kind": push_last_kind,
            "monta_push_error": push_error,
            "monta_last_push": last_push,
            "monta_status_group": status_group,
            "monta_status": status,
            "monta_last_status_check": last_status_check,
        })
        env["stock.move"].create({
            "name": self.product.name,
            "picking_id": p.id,
            "product_id": self.product.id,
            "product_uom_qty": 1.0,
            "product_uom": self.uom.id,
            "location_id": loc_id or self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": state,
        })
        env.cr.commit()
        return so.id, p.id

    # ------------------------------------------------------------------
    # Test 1: Switch default=False, help text (Correction 7), ON/OFF for
    #         normal orders, renewals, and Monta/Stock + toggle behavior
    # ------------------------------------------------------------------
    def test_01_switch_default_off_help_text_and_on_off_all_deliveries(self):
        # Verify real model field default & help text (Correction 7)
        with open(os.path.join(ROOT_DIR, "models", "monta_config.py"), encoding="utf-8") as fh:
            cfg_src = fh.read()
        self.assertIn("validate_only_on_monta_shipped = fields.Boolean(", cfg_src)
        idx = cfg_src.index("validate_only_on_monta_shipped = fields.Boolean(")
        block = cfg_src[idx:idx + 500]
        self.assertIn("default=False", block)
        self.assertIn("Deliveries are done when Monta has received the order, also when no parcel leaves.", block)

        self.registry.http_handler = lambda m, path, pl: (200, {"OrderId": 1001})

        # Switch OFF: normal, renewal, and Monta/Stock location deliveries ALL validate immediately
        env = self._new_env()
        env["monta.config"].get_singleton().write({"validate_only_on_monta_shipped": False})
        env.cr.commit()

        _, p_norm_id = self._make_so_and_picking("S3-OFF-NORM", loc_id=self.loc_stock.id, state="confirmed")
        _, p_ren_id = self._make_so_and_picking(
            "S3-OFF-REN", is_sub=True, loc_id=self.loc_monta.id,
            origin="S3-OFF-REN (Subscription Renewal - INV/1)",
            wid="S3-OFF-REN-20270115", state="confirmed",
        )
        env = self._new_env({"monta_create_delivery": True, "monta_push_now": True})
        env["stock.picking"].browse(p_norm_id).action_push_to_monta()
        env["stock.picking"].browse(p_ren_id).action_push_to_monta()
        env.cr.commit()

        chk = self._new_env()
        self.assertEqual(chk["stock.picking"].browse(p_norm_id).state, "done")
        self.assertEqual(chk["stock.picking"].browse(p_ren_id).state, "done")

        # Switch ON: normal, renewal, and Monta/Stock ALL stay open at push time
        chk["monta.config"].get_singleton().write({"validate_only_on_monta_shipped": True})
        chk.cr.commit()

        _, p_on_norm_id = self._make_so_and_picking("S3-ON-NORM", loc_id=self.loc_stock.id, state="confirmed")
        _, p_on_ren_id = self._make_so_and_picking(
            "S3-ON-REN", is_sub=True, loc_id=self.loc_monta.id,
            origin="S3-ON-REN (Subscription Renewal - INV/2)",
            wid="S3-ON-REN-20270215", state="confirmed",
        )
        env = self._new_env({"monta_create_delivery": True, "monta_push_now": True})
        env["stock.picking"].browse(p_on_norm_id).action_push_to_monta()
        env["stock.picking"].browse(p_on_ren_id).action_push_to_monta()
        env.cr.commit()

        chk = self._new_env()
        p_on_norm = chk["stock.picking"].browse(p_on_norm_id)
        p_on_ren = chk["stock.picking"].browse(p_on_ren_id)
        self.assertTrue(p_on_norm.monta_pushed)
        self.assertTrue(p_on_ren.monta_pushed)
        self.assertNotEqual(p_on_norm.state, "done")
        self.assertNotEqual(p_on_ren.state, "done")

        # Turn switch back OFF -> already-open delivery is NOT orphaned; closes when Monta confirms shipped
        chk["monta.config"].get_singleton().write({"validate_only_on_monta_shipped": False})
        chk.cr.commit()

        env = self._new_env()
        ok = env["stock.picking"].browse(p_on_ren_id)._monta_validate_on_shipped_confirmation(
            webshop_order_id="S3-ON-REN-20270215",
            meta={"shipped_dt": datetime(2027, 2, 16, 10, 0, 0)},
        )
        env.cr.commit()
        self.assertTrue(ok)
        self.assertEqual(self._new_env()["stock.picking"].browse(p_on_ren_id).state, "done")

    # ------------------------------------------------------------------
    # Test 2: Cancel accepted (204), not found (404), already cancelled
    # ------------------------------------------------------------------
    def test_02_cancel_accepted_204_404_and_already_cancelled(self):
        _, p204_id = self._make_so_and_picking("S3-C204", pushed=True, push_state="sent")
        _, p404_id = self._make_so_and_picking("S3-C404", pushed=True, push_state="sent")
        _, palr_id = self._make_so_and_picking("S3-CALR", pushed=True, push_state="sent")

        def handler(method, path, payload):
            if "S3-C204" in path:
                return 204, {}
            if "S3-C404" in path:
                return 404, {"Message": "Not found"}
            return 400, {"Message": "Order is already cancelled"}

        self.registry.http_handler = handler
        env = self._new_env()
        env["stock.picking"].browse([p204_id, p404_id, palr_id]).action_cancel()
        env.cr.commit()

        chk = self._new_env()
        for pid in (p204_id, p404_id, palr_id):
            p = chk["stock.picking"].browse(pid)
            self.assertEqual(p.state, "cancel")
            self.assertEqual(p.monta_cancel_state, "cancelled")
        # No 5-minute verify scheduled for regular 404 on already-pushed order
        verifies = chk["monta.confirmation.retry"].search([("operation_type", "=", "outbound_cancel_verify")])
        self.assertEqual(len(verifies), 0)

    # ------------------------------------------------------------------
    # Test 3: Cancel refused -> stays open, logs, alerts, NEVER raises
    # ------------------------------------------------------------------
    def test_03_cancel_refused_stays_open_alerts_and_never_raises(self):
        so_id, pid = self._make_so_and_picking("S3-REFUSED", pushed=True, push_state="sent")
        self.registry.http_handler = lambda m, path, pl: (400, {"Message": "Order is already being picked"})

        env = self._new_env()
        env["stock.picking"].browse(pid).action_cancel()
        env.cr.commit()

        chk = self._new_env()
        p = chk["stock.picking"].browse(pid)
        self.assertEqual(p.state, "assigned", "Refused cancel must NOT cancel in Odoo")
        self.assertEqual(p.monta_cancel_state, "refused")
        self.assertIn("already being picked", p.monta_cancel_error)
        # Activity created for internal users ONLY (never portal user)
        acts = chk["mail.activity"].search([("res_model", "=", "stock.picking"), ("res_id", "=", pid)])
        act_user_ids = {a.user_id for a in acts}
        self.assertEqual(act_user_ids, {self.u_int1.id, self.u_int2.id})
        self.assertNotIn(self.u_portal.id, act_user_ids)

    # ------------------------------------------------------------------
    # Test 4 (Correction 2 + Staging 1): Real Monta DELETE code 42
    #         ("OrderDeleteInvalidReasons") + any list of {Code, Message}
    #         & timeout waiting cancel NEVER gives up; alerts ONCE at 6
    # ------------------------------------------------------------------
    def test_04_correction2_waiting_cancel_code42_never_gives_up_alerts_once_at_6(self):
        # Verify classifier recognises real Monta DELETE key AND any future list key of {Code, Message}
        env_cls = self._new_env()["stock.picking"]
        k1, r1 = env_cls._monta_classify_cancel_response(
            400, {"OrderDeleteInvalidReasons": [{"Code": 42, "Message": "Order is not yet verified"}]}
        )
        self.assertEqual(k1, "not_yet_verified")
        self.assertIn("Order is not yet verified", r1)
        k2, r2 = env_cls._monta_classify_cancel_response(
            400, {"FutureUnknownReasonList": [{"Code": 42, "Message": "Pending verification"}]}
        )
        self.assertEqual(k2, "not_yet_verified")
        self.assertIn("Pending verification", r2)
        k3, _ = env_cls._monta_classify_cancel_response(
            400, {"OrderDeleteInvalidReasons": [{"Code": 99, "Message": "Order is already being picked"}]}
        )
        self.assertEqual(k3, "refused")

        _, pid = self._make_so_and_picking("S3-WAIT42", pushed=True, push_state="sent")

        # Real Monta staging response to DELETE:
        self.registry.http_handler = lambda m, path, pl: (
            400, {"OrderDeleteInvalidReasons": [{"Code": 42, "Message": "Order is not yet verified"}]}
        )

        env = self._new_env()
        env["stock.picking"].browse(pid).action_cancel()
        env.cr.commit()

        chk = self._new_env()
        p = chk["stock.picking"].browse(pid)
        self.assertEqual(p.state, "assigned")
        self.assertEqual(p.monta_cancel_state, "pending")
        retries = chk["monta.confirmation.retry"].search([
            ("picking_id", "=", pid), ("operation_type", "=", "outbound_cancel")
        ])
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries.state, "pending")
        self.assertEqual(retries.attempt_count, 1)

        # Simulate attempts 2..8 failing (mix of code 42 and timeout)
        alert_counts_by_attempt = {}
        for attempt in range(2, 9):
            if attempt % 2 == 0:
                self.registry.http_handler = lambda m, path, pl: (0, {"error": "Read timed out"})
            else:
                self.registry.http_handler = lambda m, path, pl: (400, {"Code": 42, "Message": "Order is not yet verified"})

            env = self._new_env()
            r = env["monta.confirmation.retry"].browse(retries.id)
            r.write({"next_retry_at": _odoo_fields.Datetime.now() - timedelta(minutes=1)})
            env.cr.commit()

            env = self._new_env()
            env["monta.confirmation.retry"].process_due_cancel_retries()
            env.cr.commit()

            chk = self._new_env()
            r = chk["monta.confirmation.retry"].browse(retries.id)
            self.assertEqual(r.attempt_count, attempt)
            self.assertEqual(r.state, "pending", f"outbound_cancel must NEVER become failed_permanent (attempt {attempt})")
            self.assertTrue(r.next_retry_at, f"next_retry_at must stay scheduled (attempt {attempt})")
            if attempt >= 6:
                # Every 60 minutes after attempt 6
                delta_mins = (r.next_retry_at - r.last_attempt_at).total_seconds() / 60.0
                self.assertAlmostEqual(delta_mins, 60.0, delta=1.0)
            mails = chk["mail.mail"].search([])
            alert_counts_by_attempt[attempt] = len(mails)

        # Alerted ONCE at attempt 6 (not before, not again on 7 or 8)
        self.assertEqual(alert_counts_by_attempt[5], 0)
        self.assertEqual(alert_counts_by_attempt[6], 1)
        self.assertEqual(alert_counts_by_attempt[7], 1)
        self.assertEqual(alert_counts_by_attempt[8], 1)

        # Attempt 9: Monta verifies and accepts 204 -> cancels in Odoo and resolves retry!
        self.registry.http_handler = lambda m, path, pl: (204, {})
        env = self._new_env()
        env["monta.confirmation.retry"].browse(retries.id).write({
            "next_retry_at": _odoo_fields.Datetime.now() - timedelta(minutes=1)
        })
        env.cr.commit()

        env = self._new_env()
        env["monta.confirmation.retry"].process_due_cancel_retries()
        env.cr.commit()

        chk = self._new_env()
        self.assertEqual(chk["stock.picking"].browse(pid).state, "cancel")
        self.assertEqual(chk["stock.picking"].browse(pid).monta_cancel_state, "cancelled")
        self.assertEqual(chk["monta.confirmation.retry"].browse(retries.id).state, "resolved")

    # ------------------------------------------------------------------
    # Test 5 (Correction 1): REPEATABLE READ SerializationFailure AND
    #         lock_timeout -> NO write on picking, open outbound_cancel,
    #         lock_timeout reset after try, cron cancels in fresh cursor
    # ------------------------------------------------------------------
    def test_05_correction1_serialization_failure_lock_timeout_and_timeout_reset(self):
        for mode in ("serialization", "timeout"):
            with self.subTest(lock_mode=mode):
                _, pid = self._make_so_and_picking(
                    f"S3-LOCK-{mode}", pushed=False, push_state="pending", state="assigned"
                )
                self.db.lock_mode_for_pid[pid] = mode
                self.db.picking_writes.clear()
                self.db.lock_timeout_history.clear()
                self.db.current_lock_timeout = "0"
                self.registry.http_calls.clear()

                env = self._new_env()
                env["stock.picking"].browse(pid).action_cancel()
                env.cr.commit()

                # 1. Zero writes on stock.picking during lock contention!
                writes_on_pid = [w for w in self.db.picking_writes if w[0] == pid]
                self.assertEqual(writes_on_pid, [], f"Must NOT write on picking during {mode}")
                # 2. Zero HTTP calls made while locked!
                self.assertEqual(len(self.registry.http_calls), 0)
                # 3. lock_timeout was set AND reset back to '0' afterwards!
                self.assertIn("5000ms", self.db.lock_timeout_history)
                self.assertEqual(self.db.current_lock_timeout, "0")
                # 4. Open outbound_cancel retry record created!
                chk = self._new_env()
                p = chk["stock.picking"].browse(pid)
                self.assertEqual(p.state, "assigned")
                retries = chk["monta.confirmation.retry"].search([
                    ("picking_id", "=", pid), ("operation_type", "=", "outbound_cancel"), ("state", "=", "pending")
                ])
                self.assertEqual(len(retries), 1)

                # 5. Release lock: even if push executes now, it sees open outbound_cancel and ABORTS!
                self.db.lock_mode_for_pid.pop(pid, None)
                env = self._new_env({"monta_create_delivery": True, "monta_push_now": True, "monta_finish_pending": True})
                pushed = env["stock.picking"].browse(pid)._monta_execute_push_locked()
                env.cr.commit()
                self.assertFalse(pushed, "Push MUST abort when open outbound_cancel retry exists")
                self.assertEqual([c for c in self.registry.http_calls if c[0] == "POST"], [])

                # 6. Recovery cron runs cancel retries FIRST in fresh cursor -> DELETEs and cancels in Odoo!
                self.registry.http_handler = lambda m, path, pl: (204, {})
                env = self._new_env()
                env["stock.picking"]._cron_monta_process_pending_pushes()
                env.cr.commit()

                chk = self._new_env()
                self.assertEqual(chk["stock.picking"].browse(pid).state, "cancel")
                self.assertEqual(chk["stock.picking"].browse(pid).monta_cancel_state, "cancelled")
                self.assertEqual(chk["monta.confirmation.retry"].browse(retries.id).state, "resolved")
                self.assertEqual([c[0] for c in self.registry.http_calls], ["DELETE"])

    # ------------------------------------------------------------------
    # Test 6 (Correction 3): 404 after push timeout cancels in Odoo, then
    #         re-checks once after 5 minutes; if found active -> DELETE + note
    # ------------------------------------------------------------------
    def test_06_correction3_404_after_push_timeout_rechecks_in_5min_and_deletes(self):
        # Case A: Late order appears in Monta after timeout + 404
        so_id, pid = self._make_so_and_picking(
            "S3-T404-FOUND", pushed=False, push_state="pending",
            push_attempts=1, push_last_kind="post_timeout",
            push_error="Transient error during POST /order (Read timed out)",
        )
        self.registry.http_calls.clear()
        self.registry.http_handler = lambda m, path, pl: (404, {"Message": "Not found"})

        env = self._new_env()
        env["stock.picking"].browse(pid).action_cancel()
        env.cr.commit()

        chk = self._new_env()
        p = chk["stock.picking"].browse(pid)
        self.assertEqual(p.state, "cancel", "Must cancel immediately in Odoo on 404")
        self.assertEqual(p.monta_push_state, "none")
        verifies = chk["monta.confirmation.retry"].search([
            ("picking_id", "=", pid), ("operation_type", "=", "outbound_cancel_verify"), ("state", "=", "pending")
        ])
        self.assertEqual(len(verifies), 1)
        delta_mins = (verifies.next_retry_at - verifies.first_failed_at).total_seconds() / 60.0
        self.assertAlmostEqual(delta_mins, 5.0, delta=0.5)

        # 5 minutes later: GET finds active order -> DELETEs it + logs note!
        self.registry.http_calls.clear()

        def late_found_handler(method, path, payload):
            if method == "GET":
                return 200, {"Order": {"WebshopOrderId": "S3-T404-FOUND", "DeliveryStatusDescription": "Processing"}}
            if method == "DELETE":
                return 204, {}
            return 500, {}

        self.registry.http_handler = late_found_handler
        env = self._new_env()
        env["monta.confirmation.retry"].browse(verifies.id).write({
            "next_retry_at": _odoo_fields.Datetime.now() - timedelta(minutes=1)
        })
        env.cr.commit()

        env = self._new_env()
        env["monta.confirmation.retry"].process_due_cancel_retries()
        env.cr.commit()

        self.assertEqual([c[0] for c in self.registry.http_calls], ["GET", "DELETE"])
        chk = self._new_env()
        self.assertEqual(chk["monta.confirmation.retry"].browse(verifies.id).state, "resolved")
        notes = " ".join(chk["stock.picking"].browse(pid)._raw().get("_messages") or [])
        self.assertIn("cancelled in Monta automatically", notes)

        # Case B: 5 minutes later GET still returns 404 -> resolves cleanly with note
        _, pid_b = self._make_so_and_picking(
            "S3-T404-GONE", pushed=False, push_state="pending",
            push_attempts=1, push_last_kind="post_timeout",
        )
        self.registry.http_handler = lambda m, path, pl: (404, {})
        env = self._new_env()
        env["stock.picking"].browse(pid_b).action_cancel()
        env.cr.commit()
        vb = self._new_env()["monta.confirmation.retry"].search([
            ("picking_id", "=", pid_b), ("operation_type", "=", "outbound_cancel_verify")
        ])
        self.assertEqual(len(vb), 1)
        self.registry.http_calls.clear()
        env = self._new_env()
        env["monta.confirmation.retry"].browse(vb.id).write({"next_retry_at": _odoo_fields.Datetime.now() - timedelta(minutes=1)})
        env.cr.commit()
        env = self._new_env()
        env["monta.confirmation.retry"].process_due_cancel_retries()
        env.cr.commit()
        self.assertEqual([c[0] for c in self.registry.http_calls], ["GET"])
        self.assertEqual(self._new_env()["monta.confirmation.retry"].browse(vb.id).state, "resolved")

        # Case C (Staging 3): outbound_cancel_verify note dedup — writes note ONLY first time and when reason changes!
        _, pid_c = self._make_so_and_picking(
            "S3-T404-DEDUP", pushed=False, push_state="pending",
            push_attempts=1, push_last_kind="post_timeout",
        )
        self.registry.http_handler = lambda m, path, pl: (404, {})
        env = self._new_env()
        env["stock.picking"].browse(pid_c).action_cancel()
        env.cr.commit()
        vc = self._new_env()["monta.confirmation.retry"].search([
            ("picking_id", "=", pid_c), ("operation_type", "=", "outbound_cancel_verify")
        ])
        self.assertEqual(len(vc), 1)
        notes_before = len(self._new_env()["stock.picking"].browse(pid_c)._raw().get("_messages") or [])

        # Try 1: GET finds active order, DELETE returns real code 42 -> writes 1 note
        self.registry.http_handler = lambda m, path, pl: (
            (200, {"Order": {"WebshopOrderId": "S3-T404-DEDUP", "DeliveryStatusDescription": "Processing"}})
            if m == "GET"
            else (400, {"OrderDeleteInvalidReasons": [{"Code": 42, "Message": "Order is not yet verified"}]})
        )
        env = self._new_env()
        env["monta.confirmation.retry"].browse(vc.id).write({"next_retry_at": _odoo_fields.Datetime.now() - timedelta(minutes=1)})
        env.cr.commit()
        env = self._new_env()
        env["monta.confirmation.retry"].process_due_cancel_retries()
        env.cr.commit()
        notes_after_t1 = len(self._new_env()["stock.picking"].browse(pid_c)._raw().get("_messages") or [])
        self.assertEqual(notes_after_t1, notes_before + 1, "First verify retry must write 1 note")

        # Try 2: SAME code 42 reason -> must NOT write a second note!
        env = self._new_env()
        env["monta.confirmation.retry"].browse(vc.id).write({"next_retry_at": _odoo_fields.Datetime.now() - timedelta(minutes=1)})
        env.cr.commit()
        env = self._new_env()
        env["monta.confirmation.retry"].process_due_cancel_retries()
        env.cr.commit()
        notes_after_t2 = len(self._new_env()["stock.picking"].browse(pid_c)._raw().get("_messages") or [])
        self.assertEqual(notes_after_t2, notes_after_t1, "Repeated identical reason must NOT spam notes")

        # Try 3: DIFFERENT reason (503) -> writes 1 new note!
        self.registry.http_handler = lambda m, path, pl: (
            (200, {"Order": {"WebshopOrderId": "S3-T404-DEDUP", "DeliveryStatusDescription": "Processing"}})
            if m == "GET"
            else (503, {"Message": "Service Unavailable"})
        )
        env = self._new_env()
        env["monta.confirmation.retry"].browse(vc.id).write({"next_retry_at": _odoo_fields.Datetime.now() - timedelta(minutes=1)})
        env.cr.commit()
        env = self._new_env()
        env["monta.confirmation.retry"].process_due_cancel_retries()
        env.cr.commit()
        notes_after_t3 = len(self._new_env()["stock.picking"].browse(pid_c)._raw().get("_messages") or [])
        self.assertEqual(notes_after_t3, notes_after_t2 + 1, "Changed reason must write 1 new note")

    # ------------------------------------------------------------------
    # Test 7: Pre-commit cancel (route filter) makes 0 HTTP calls;
    #         pending delivery cancelled before cron sends never ships
    # ------------------------------------------------------------------
    def test_07_precommit_cancel_zero_http_and_pending_cancel_stops_push(self):
        _, pid = self._make_so_and_picking("S3-PRECOM", state="confirmed", wid=False)
        self.registry.http_calls.clear()
        self.registry.http_handler = lambda m, path, pl: (200, {"OrderId": 55})

        env = self._new_env({"monta_create_delivery": True})
        p = env["stock.picking"].browse(pid)
        res = p.action_push_to_monta()
        self.assertEqual(res, "queued")
        # Cancel in same transaction before commit (like route filter!)
        p.action_cancel()
        env.cr.commit()

        self.assertEqual(len(self.registry.http_calls), 0, "Pre-commit cancel must make 0 HTTP calls")
        chk = self._new_env()
        self.assertEqual(chk["stock.picking"].browse(pid).state, "cancel")
        self.assertEqual(chk["stock.picking"].browse(pid).monta_push_state, "none")

    # ------------------------------------------------------------------
    # Test 8 (Correction 4): List shows DONE + OPEN deliveries pushed
    #         >=2 business days ago (weekends excluded), last 30 days;
    #         baseline applies to daily alert ONLY
    # ------------------------------------------------------------------
    def test_08_correction4_unshipped_2bd_list_includes_done_weekends_and_baseline(self):
        # Reference time: Monday 2027-01-11 10:00 UTC (11:00 Amsterdam)
        # 2 business days before Mon 11:00 CET = Thu 2027-01-07 11:00 CET (10:00 UTC)
        now_mon = datetime(2027, 1, 11, 10, 0, 0)
        # Baseline set to 2027-01-05 00:00 UTC
        env = self._new_env()
        env["monta.config"].get_singleton().write({
            "unshipped_alert_since": datetime(2027, 1, 5, 0, 0, 0),
        })
        env.cr.commit()

        checked_at = datetime(2027, 1, 10, 12, 0, 0)
        # 1. Checked DONE delivery pushed Wed Jan 6 (>2 bd, after baseline) -> in LIST & ALERT
        _, p_done_id = self._make_so_and_picking(
            "S3-L-DONE", pushed=True, state="done",
            last_push=datetime(2027, 1, 6, 9, 0, 0), status_group="processing",
            last_status_check=checked_at,
        )
        # 2. Checked OPEN delivery pushed Thu Jan 7 09:00 UTC (>2 bd, after baseline) -> in LIST & ALERT
        _, p_open_id = self._make_so_and_picking(
            "S3-L-OPEN", pushed=True, state="assigned",
            last_push=datetime(2027, 1, 7, 9, 0, 0), status_group=False,
            last_status_check=checked_at,
        )
        # 3. Checked DONE delivery pushed Jan 2 (within 30d, BEFORE baseline Jan 5) -> in LIST, NOT in ALERT!
        _, p_prebase_id = self._make_so_and_picking(
            "S3-L-PREBASE", pushed=True, state="done",
            last_push=datetime(2027, 1, 2, 9, 0, 0), status_group="processing",
            last_status_check=checked_at,
        )
        # 3b. NEVER CHECKED delivery (monta_last_status_check=False, after baseline) -> NOT in checked list, IN unchecked filter!
        _, p_unchecked_id = self._make_so_and_picking(
            "S3-L-UNCHECKED", pushed=True, state="done",
            last_push=datetime(2027, 1, 6, 10, 0, 0), status_group=False,
            last_status_check=False,
        )
        # 3c. NEVER CHECKED delivery BEFORE baseline -> in 30d unchecked filter, NOT in alert unchecked count!
        _, p_unchecked_prebase_id = self._make_so_and_picking(
            "S3-L-UNCHECKED-OLD", pushed=True, state="done",
            last_push=datetime(2027, 1, 3, 10, 0, 0), status_group=False,
            last_status_check=False,
        )
        # 4. Delivery pushed Friday Jan 8 15:00 UTC (only 0.x business days by Mon 10:00!) -> NOT in LIST
        _, p_fri_id = self._make_so_and_picking(
            "S3-L-FRI", pushed=True, state="assigned",
            last_push=datetime(2027, 1, 8, 15, 0, 0), status_group="processing",
            last_status_check=checked_at,
        )
        # 5. Delivery pushed Thu Jan 7 14:00 UTC (<2 bd at Mon 10:00 UTC) -> NOT in LIST
        _, p_thu_pm_id = self._make_so_and_picking(
            "S3-L-THUPM", pushed=True, state="assigned",
            last_push=datetime(2027, 1, 7, 14, 0, 0), status_group="processing",
            last_status_check=checked_at,
        )
        # 6. Shipped DONE delivery (in_transit) -> NOT in LIST
        _, p_ship_id = self._make_so_and_picking(
            "S3-L-SHIP", pushed=True, state="done",
            last_push=datetime(2027, 1, 6, 9, 0, 0), status_group="in_transit",
            last_status_check=checked_at,
        )
        # 7. Old delivery (>30 days ago) -> NOT in LIST
        _, p_old_id = self._make_so_and_picking(
            "S3-L-OLD", pushed=True, state="done",
            last_push=datetime(2026, 12, 1, 9, 0, 0), status_group="processing",
            last_status_check=checked_at,
        )
        # 8. Cancelled delivery -> NOT in LIST
        _, p_canc_id = self._make_so_and_picking(
            "S3-L-CANC", pushed=True, state="cancel",
            last_push=datetime(2027, 1, 6, 9, 0, 0), status_group="processing",
            last_status_check=checked_at,
        )

        chk = self._new_env()
        list_ids = set(chk["stock.picking"].search(
            chk["stock.picking"]._monta_unshipped_2d_domain(now=now_mon, use_alert_baseline=False)
        ).ids)
        alert_ids = set(chk["stock.picking"].search(
            chk["stock.picking"]._monta_unshipped_2d_domain(now=now_mon, use_alert_baseline=True)
        ).ids)
        unchecked_list_ids = set(chk["stock.picking"].search(
            chk["stock.picking"]._monta_unshipped_2d_unchecked_domain(now=now_mon, use_alert_baseline=False)
        ).ids)
        unchecked_alert_ids = set(chk["stock.picking"].search(
            chk["stock.picking"]._monta_unshipped_2d_unchecked_domain(now=now_mon, use_alert_baseline=True)
        ).ids)

        # Checked list includes DONE + OPEN + pre-baseline (within 30d), excludes never-checked & Fri/ThuPM/shipped/old/cancelled
        self.assertEqual(list_ids, {p_done_id, p_open_id, p_prebase_id})
        # Checked alert excludes pre-baseline & never-checked!
        self.assertEqual(alert_ids, {p_done_id, p_open_id})
        # Separate "Status Never Checked" filter shows unchecked deliveries (30d for list, post-baseline for alert)
        self.assertEqual(unchecked_list_ids, {p_unchecked_id, p_unchecked_prebase_id})
        self.assertEqual(unchecked_alert_ids, {p_unchecked_id})
        # Default action sets search_default_status_checked=1
        act = chk["stock.picking"].action_open_unshipped_2d_pickings()
        self.assertEqual(act["context"].get("search_default_status_checked"), 1)

        # Verify Sunday clamping: on Sunday Jan 10 16:00 UTC, Friday Jan 8 15:00 & Thu Jan 7 14:00 are NOT flagged
        now_sun = datetime(2027, 1, 10, 16, 0, 0)
        sun_ids = set(chk["stock.picking"].search(
            chk["stock.picking"]._monta_unshipped_2d_domain(now=now_sun, use_alert_baseline=False)
        ).ids)
        self.assertNotIn(p_fri_id, sun_ids)
        self.assertNotIn(p_thu_pm_id, sun_ids)
        self.assertIn(p_done_id, sun_ids)

        # By Tuesday Jan 12 16:00 UTC, Friday Jan 8 15:00 HAS reached 2 business days -> flagged!
        now_tue = datetime(2027, 1, 12, 16, 0, 0)
        tue_ids = set(chk["stock.picking"].search(
            chk["stock.picking"]._monta_unshipped_2d_domain(now=now_tue, use_alert_baseline=False)
        ).ids)
        self.assertIn(p_fri_id, tue_ids)

    # ------------------------------------------------------------------
    # Test 9 (Correction 5): Refused & waiting cancel on cancelled SO ->
    #         order note, no duplicate DELETE, stays in picking status queue
    #         and closes when Monta ships it
    # ------------------------------------------------------------------
    def test_09_correction5_refused_and_waiting_cancel_on_cancelled_so(self):
        # Part A: Refused cancel on cancelled SO
        so_id, pid = self._make_so_and_picking("S3-SO-REF", pushed=True, push_state="sent")
        self.registry.http_calls.clear()
        self.registry.http_handler = lambda m, path, pl: (400, {"Message": "Parcel already packed"})

        env = self._new_env()
        env["sale.order"].browse(so_id).action_cancel()
        env.cr.commit()

        # Exactly ONE DELETE call (no duplicate from sale.order.action_cancel!)
        del_calls = [c for c in self.registry.http_calls if c[0] == "DELETE"]
        self.assertEqual(len(del_calls), 1)

        chk = self._new_env()
        so = chk["sale.order"].browse(so_id)
        p = chk["stock.picking"].browse(pid)
        self.assertEqual(so.state, "cancel")
        self.assertEqual(p.state, "assigned")
        self.assertEqual(p.monta_cancel_state, "refused")
        # Staging 3: EXACTLY ONE note on the cancelled order (NOT 2!)
        so_msgs = so._raw().get("_messages") or []
        self.assertEqual(len(so_msgs), 1, f"Expected 1 note on cancelled order, got {len(so_msgs)}: {so_msgs}")
        self.assertIn(f"Order is cancelled, but delivery {p.name} still goes out", so_msgs[0])

        # Delivery MUST stay in picking status queue!
        selected = chk["stock.picking"]._monta_select_pickings_for_status_sync(batch_limit=200)
        self.assertIn(pid, selected.ids)

        # When Monta reports shipped, delivery closes to 'done'
        ok = p._monta_validate_on_shipped_confirmation(
            webshop_order_id="S3-SO-REF",
            meta={"shipped_dt": datetime(2027, 1, 12, 12, 0, 0)},
        )
        chk.cr.commit()
        self.assertTrue(ok)
        self.assertEqual(self._new_env()["stock.picking"].browse(pid).state, "done")

        # Part B: Waiting cancel on cancelled SO -> EXACTLY ONE note on order saying "waits for cancel in Monta"
        so2_id, p2_id = self._make_so_and_picking("S3-SO-WAIT", pushed=True, push_state="sent")
        self.registry.http_handler = lambda m, path, pl: (
            400, {"OrderDeleteInvalidReasons": [{"Code": 42, "Message": "Order is not yet verified"}]}
        )
        env = self._new_env()
        env["sale.order"].browse(so2_id).action_cancel()
        env.cr.commit()

        chk = self._new_env()
        so2 = chk["sale.order"].browse(so2_id)
        p2 = chk["stock.picking"].browse(p2_id)
        self.assertEqual(so2.state, "cancel")
        self.assertEqual(p2.monta_cancel_state, "pending")
        so2_msgs = so2._raw().get("_messages") or []
        self.assertEqual(len(so2_msgs), 1, f"Expected 1 note on cancelled order, got {len(so2_msgs)}: {so2_msgs}")
        self.assertIn(f"Order is cancelled, but delivery {p2.name} waits for cancel in Monta", so2_msgs[0])

    # ------------------------------------------------------------------
    # Test 10 (Point 5): Open delivered/returned stay in status queue;
    #         low-stock closing failure alerts ONCE per day
    # ------------------------------------------------------------------
    def test_10_open_delivered_returned_stay_in_queue_and_low_stock_alert_once_per_day(self):
        _, p_open_deliv = self._make_so_and_picking("S3-Q-OD", pushed=True, state="assigned", status_group="delivered")
        _, p_open_ret = self._make_so_and_picking("S3-Q-OR", pushed=True, state="assigned", status_group="returned")
        _, p_done_deliv = self._make_so_and_picking("S3-Q-DD", pushed=True, state="done", status_group="delivered")

        chk = self._new_env()
        sel_ids = set(chk["stock.picking"]._monta_select_pickings_for_status_sync(batch_limit=200).ids)
        self.assertIn(p_open_deliv, sel_ids, "Open delivered picking must stay in status queue")
        self.assertIn(p_open_ret, sel_ids, "Open returned picking must stay in status queue")
        self.assertNotIn(p_done_deliv, sel_ids, "Closed delivered picking must leave status queue")

        # Low stock on Day 1: 3 failed attempts -> ONLY 1 alert on Day 1
        self.db.on_hand_by_prod[self.product.id] = 0.0
        day1 = datetime(2027, 1, 15, 9, 0, 0)
        day2 = datetime(2027, 1, 16, 9, 0, 0)

        with patch.object(_odoo_fields.Datetime, "now", return_value=day1):
            for _ in range(3):
                env = self._new_env()
                ok = env["stock.picking"].browse(p_open_deliv)._monta_validate_on_shipped_confirmation(
                    webshop_order_id="S3-Q-OD", meta={"shipped_dt": day1}
                )
                env.cr.commit()
                self.assertFalse(ok)

        self.assertEqual(len(self._new_env()["mail.mail"].search([])), 1, "Must alert only ONCE on Day 1")

        # Day 2 (still low stock): 2 failed attempts -> 1 more alert on Day 2 (total 2)
        with patch.object(_odoo_fields.Datetime, "now", return_value=day2):
            for _ in range(2):
                env = self._new_env()
                env["stock.picking"].browse(p_open_deliv)._monta_validate_on_shipped_confirmation(
                    webshop_order_id="S3-Q-OD", meta={"shipped_dt": day1}
                )
                env.cr.commit()

        self.assertEqual(len(self._new_env()["mail.mail"].search([])), 2, "Must alert once more on Day 2")

        # Replenish stock -> closes and clears monta_last_stock_alert_date
        self.db.on_hand_by_prod[self.product.id] = 10.0
        env = self._new_env()
        ok = env["stock.picking"].browse(p_open_deliv)._monta_validate_on_shipped_confirmation(
            webshop_order_id="S3-Q-OD", meta={"shipped_dt": day1}
        )
        env.cr.commit()
        self.assertTrue(ok)
        p_final = self._new_env()["stock.picking"].browse(p_open_deliv)
        self.assertEqual(p_final.state, "done")
        self.assertFalse(p_final.monta_last_stock_alert_date)

    # ------------------------------------------------------------------
    # Test 11 (Correction 6): Daily alert sends NO new emails, creates ONE
    #         activity per internal user (never portal), updates open
    #         yesterday activity instead of creating a second one, and
    #         dedupes same day
    # ------------------------------------------------------------------
    def test_11_correction6_daily_alert_internal_activity_only_updates_and_dedupes(self):
        # Historical deliveries from 10 days ago (1 checked, 1 never checked) -> before baseline
        day0 = datetime(2027, 1, 10, 8, 0, 0)
        self._make_so_and_picking(
            "S3-HIST-CHK", pushed=True, state="done",
            last_push=datetime(2027, 1, 1, 9, 0, 0),
            last_status_check=datetime(2027, 1, 5, 9, 0, 0),
        )
        self._make_so_and_picking(
            "S3-HIST-UNCHK", pushed=True, state="done",
            last_push=datetime(2027, 1, 2, 9, 0, 0),
            last_status_check=False,
        )

        # Very first run initializes baseline -> 0 alerts, 0 emails (no flood!)
        env = self._new_env()
        c0 = env["stock.picking"]._cron_monta_alert_unshipped_2d(now=day0)
        env.cr.commit()
        self.assertEqual(c0, 0)
        self.assertEqual(len(self._new_env()["mail.activity"].search([])), 0)
        self.assertEqual(len(self._new_env()["mail.mail"].search([])), 0)

        # Two checked unshipped deliveries + ONE never-checked delivery pushed on Mon Jan 11 (after baseline)
        checked_at = datetime(2027, 1, 13, 12, 0, 0)
        self._make_so_and_picking(
            "S3-D1-A", pushed=True, state="assigned",
            last_push=datetime(2027, 1, 11, 9, 0, 0), last_status_check=checked_at,
        )
        self._make_so_and_picking(
            "S3-D1-B", pushed=True, state="done",
            last_push=datetime(2027, 1, 11, 9, 30, 0), last_status_check=checked_at,
        )
        self._make_so_and_picking(
            "S3-D1-UNCHK", pushed=True, state="done",
            last_push=datetime(2027, 1, 11, 9, 45, 0), last_status_check=False,
        )

        # Run on Thu Jan 14 (Day 1 alert): counts ONLY 2 checked + 1 line for 1 post-baseline never-checked!
        day1 = datetime(2027, 1, 14, 8, 0, 0)
        env = self._new_env()
        c1 = env["stock.picking"]._cron_monta_alert_unshipped_2d(now=day1)
        env.cr.commit()
        self.assertEqual(c1, 2)

        chk = self._new_env()
        self.assertEqual(len(chk["mail.mail"].search([])), 0, "Daily alert must NOT send any new email")
        acts_d1 = chk["mail.activity"].search([])
        self.assertEqual(len(acts_d1), 2)
        self.assertEqual({a.user_id for a in acts_d1}, {self.u_int1.id, self.u_int2.id})
        self.assertNotIn(self.u_portal.id, {a.user_id for a in acts_d1})
        self.assertIn("<strong>2</strong>", acts_d1[0].note)
        self.assertIn(
            "1 deliveries sent more than 2 working days ago were never checked.",
            acts_d1[0].note,
        )

        # Run a second time on SAME day (Thu Jan 14 afternoon) -> skipped!
        env = self._new_env()
        c1_dup = env["stock.picking"]._cron_monta_alert_unshipped_2d(now=datetime(2027, 1, 14, 15, 0, 0))
        env.cr.commit()
        self.assertEqual(c1_dup, 0)
        self.assertEqual(len(self._new_env()["mail.activity"].search([])), 2)

        # Add a 3rd checked unshipped delivery pushed Tue Jan 12, then run on Fri Jan 15 (Day 2)
        # while yesterday's activities are STILL OPEN -> UPDATES them, does NOT create a 2nd one!
        self._make_so_and_picking(
            "S3-D2-C", pushed=True, state="assigned",
            last_push=datetime(2027, 1, 12, 9, 0, 0), last_status_check=checked_at,
        )
        day2 = datetime(2027, 1, 15, 8, 0, 0)
        env = self._new_env()
        c2 = env["stock.picking"]._cron_monta_alert_unshipped_2d(now=day2)
        env.cr.commit()
        self.assertEqual(c2, 3)

        chk = self._new_env()
        self.assertEqual(len(chk["mail.mail"].search([])), 0, "Daily alert must still send 0 emails on Day 2")
        acts_d2 = chk["mail.activity"].search([])
        self.assertEqual(len(acts_d2), 2, "Must UPDATE yesterday's open activity, not create a second one")
        for a in acts_d2:
            self.assertIn("<strong>3</strong>", a.note)
            self.assertEqual(a.date_deadline, date(2027, 1, 15))

    # ------------------------------------------------------------------
    # Test 12 (Staging 4): Save per cancel in cron (commit after each
    #          cancel so a crash on #2 preserves #1 and #3 still runs),
    #          and NEVER commits in test mode
    # ------------------------------------------------------------------
    def test_12_staging4_commit_per_cancel_in_cron_and_no_commit_in_tests(self):
        _, p1 = self._make_so_and_picking("S3-CMT-1", pushed=True, push_state="sent")
        _, p2 = self._make_so_and_picking("S3-CMT-2", pushed=True, push_state="sent")
        _, p3 = self._make_so_and_picking("S3-CMT-3", pushed=True, push_state="sent")

        due_time = _odoo_fields.Datetime.now() - timedelta(minutes=1)
        env = self._new_env()
        for pid, wid in ((p1, "S3-CMT-1"), (p2, "S3-CMT-2"), (p3, "S3-CMT-3")):
            env["monta.confirmation.retry"].create({
                "picking_id": pid,
                "operation_type": "outbound_cancel",
                "monta_ref": wid,
                "state": "pending",
                "next_retry_at": due_time,
            })
        env.cr.commit()

        # Part A: In test mode (_monta_in_test_mode() == True) -> 0 commits!
        self.registry.http_handler = lambda m, path, pl: (
            400, {"OrderDeleteInvalidReasons": [{"Code": 42, "Message": "Order is not yet verified"}]}
        )
        commit_calls = []
        env = self._new_env()
        retry_model = env["monta.confirmation.retry"]
        with patch.object(_Step3Retry, "_monta_commit_cursor", side_effect=lambda *a, **kw: commit_calls.append(1)):
            retry_model.process_due_cancel_retries(allow_commit=True)
        self.assertEqual(len(commit_calls), 0, "Must NEVER commit while in test mode")

        # Reset next_retry_at to due again for Part B
        env = self._new_env()
        for r in env["monta.confirmation.retry"].search([("operation_type", "=", "outbound_cancel")]):
            r.write({"next_retry_at": due_time})
        env.cr.commit()

        # Part B: Outside test mode (cron) -> commits after EACH cancel; crash on #2 preserves #1 and #3 succeeds!
        self.registry.http_handler = lambda m, path, pl: (204, {})
        orig_exec = _Step3Retry._execute_single_retry

        def crash_on_second(rec_self):
            if rec_self.monta_ref == "S3-CMT-2":
                raise RuntimeError("Simulated crash on cancel #2")
            return orig_exec(rec_self)

        real_commits = []
        env = self._new_env()
        orig_commit = env.cr.commit

        def tracked_commit(self_retry):
            real_commits.append(1)
            orig_commit()

        with patch.object(_Step3Retry, "_monta_in_test_mode", return_value=False), \
             patch.object(_Step3Retry, "_execute_single_retry", crash_on_second), \
             patch.object(_Step3Retry, "_monta_commit_cursor", tracked_commit):
            env["monta.confirmation.retry"].process_due_cancel_retries(allow_commit=True)

        # Committed after #1 and after #3 (2 commits); #1 and #3 persisted as cancelled, #2 rolled back & stays open!
        self.assertEqual(len(real_commits), 2)
        chk = self._new_env()
        self.assertEqual(chk["stock.picking"].browse(p1).state, "cancel")
        self.assertEqual(chk["stock.picking"].browse(p2).state, "assigned")
        self.assertEqual(chk["stock.picking"].browse(p3).state, "cancel")


# ==============================================================================
# 2. Real Odoo 18 TransactionCase Suite (runs inside `odoo-bin --test-enable`)
# ==============================================================================
if HAS_ODOO:
    from odoo import Command, fields as odoo_fields
    from odoo.tests import TransactionCase, tagged
    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step3")
    class TestStep3DoneAndCancelOdoo(TransactionCase):
        """Real Odoo 18 integration tests for Step 3 (matching TestStep2NoDoubleRenewalsOdoo setup)."""

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.stock_loc = self.warehouse.lot_stock_id
            self.customer_loc = self.env.ref("stock.stock_location_customers")
            self.partner = self.env["res.partner"].sudo().create({
                "name": "QA Step3 Customer",
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.env.ref("base.nl").id,
                "email": "qa.step3@example.com",
            })
            self.internal_user = self.env["res.users"].sudo().create({
                "name": "QA Step3 Internal User",
                "login": "qa_step3_internal_user",
                "email": "qa.step3.internal@moyeecoffee.com",
                "groups_id": [Command.set([self.env.ref("base.group_user").id])],
            })
            self.portal_user = self.env["res.users"].sudo().create({
                "name": "QA Step3 Portal User",
                "login": "qa_step3_portal_user",
                "email": "qa.step3.portal@customer.com",
                "groups_id": [Command.set([self.env.ref("base.group_portal").id])],
            })

            self.cfg = self.env["monta.config"].sudo().get_singleton()
            self.cfg.write({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "qa_user",
                "password": "qa_password",
                "is_staging_mode": False,
                "use_fixed_renewal_order_id": True,
                "enable_route_filter": False,
                "validate_only_on_monta_shipped": True,
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.clear()],
                "alert_user_ids": [Command.set([self.internal_user.id, self.portal_user.id])],
                "alert_emails": "ops.qa@moyeecoffee.com",
                "unshipped_alert_since": False,
                "unshipped_last_alert_date": False,
            })

            vals_prod = {"name": "QA Step3 Coffee", "default_code": "QA-STEP3-COF", "list_price": 15.0}
            if "is_storable" in self.env["product.product"]._fields:
                vals_prod.update({"type": "consu", "is_storable": True})
            else:
                vals_prod["type"] = "product"
            self.product = self.env["product.product"].sudo().create(vals_prod)
            # Put sufficient stock in warehouse stock_loc for validation tests
            self.env["stock.quant"].sudo()._update_available_quantity(self.product, self.stock_loc, 50.0)

            self.registry.enter_test_mode(self.env.cr)
            self.addCleanup(self.registry.leave_test_mode)

            self.client_calls = []
            self.mock_handler = None

            def fake_client_request(client_self, order, method, path, payload=None, headers=None):
                self.client_calls.append((method, path, copy.deepcopy(payload)))
                if self.mock_handler:
                    return self.mock_handler(method, path, payload)
                return 200, {"OrderId": 33333, "WebshopOrderId": (payload or {}).get("WebshopOrderId")}

            p = patch.object(MontaClient, "request", autospec=True, side_effect=fake_client_request)
            p.start()
            self.addCleanup(p.stop)

        def _run_postcommit(self):
            self.env.flush_all()
            self.env.cr.postcommit.run()
            self.env.invalidate_all()

        def _make_so_and_picking(self, name, is_sub=False, origin=None, wid=None):
            so = self.env["sale.order"].sudo().create({
                "name": name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({"product_id": self.product.id, "product_uom_qty": 1.0})],
            })
            so.sudo().with_context(monta_skip_push=True).write({"state": "sale"})
            if is_sub and "subscription_state" in so._fields:
                so.sudo().with_context(monta_skip_push=True).write({"subscription_state": "3_progress"})
            group = self.env["procurement.group"].sudo().create({"name": name, "sale_id": so.id})
            p = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "group_id": group.id,
                "origin": origin or name,
                "monta_webshop_order_id": wid or name,
                "move_ids": [Command.create({
                    "name": self.product.name,
                    "product_id": self.product.id,
                    "product_uom_qty": 1.0,
                    "product_uom": self.product.uom_id.id,
                    "location_id": self.stock_loc.id,
                    "location_dest_id": self.customer_loc.id,
                    "group_id": group.id,
                })],
            })
            p.with_context(monta_skip_push=True).action_confirm()
            return so, p.with_context(monta_skip_push=False)

        def test_real_01_switch_off_validates_renewal_and_on_defers(self):
            # Switch OFF validates even subscription renewals at push time
            self.cfg.write({"validate_only_on_monta_shipped": False})
            _, p_off = self._make_so_and_picking(
                "QA-S3-OFF", is_sub=True,
                origin="QA-S3-OFF (Subscription Renewal - INV/1)",
                wid="QA-S3-OFF-20270115",
            )
            p_off.action_send_renewal_to_monta()
            self._run_postcommit()
            self.assertTrue(p_off.monta_pushed)
            self.assertEqual(p_off.state, "done")

            # Switch ON keeps delivery open
            self.cfg.write({"validate_only_on_monta_shipped": True})
            _, p_on = self._make_so_and_picking(
                "QA-S3-ON", is_sub=True,
                origin="QA-S3-ON (Subscription Renewal - INV/2)",
                wid="QA-S3-ON-20270215",
            )
            p_on.action_send_renewal_to_monta()
            self._run_postcommit()
            self.assertTrue(p_on.monta_pushed)
            self.assertNotEqual(p_on.state, "done")

        def test_real_02_code42_waiting_cancel_and_refused_on_cancelled_so(self):
            # Real Monta staging DELETE response: OrderDeleteInvalidReasons + Code 42 -> waits & retries; then 204 cancels
            so1, p1 = self._make_so_and_picking("QA-S3-C42")
            p1.sudo().write({"monta_pushed": True, "monta_push_state": "sent"})
            self.mock_handler = lambda m, path, pl: (
                400, {"OrderDeleteInvalidReasons": [{"Code": 42, "Message": "Order is not yet verified"}]}
            )
            p1.action_cancel()
            self.assertNotEqual(p1.state, "cancel")
            self.assertEqual(p1.monta_cancel_state, "pending")

            retry = self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", p1.id), ("operation_type", "=", "outbound_cancel")
            ], limit=1)
            self.assertTrue(retry)
            retry.write({"next_retry_at": odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.mock_handler = lambda m, path, pl: (204, {})
            self.env["monta.confirmation.retry"].sudo().process_due_cancel_retries()
            self.assertEqual(p1.state, "cancel")
            self.assertEqual(retry.state, "resolved")

            # Correction 5 + Staging 3 & 5: Refused cancel on cancelled SO (disable_cancel_warning=True) ->
            # stays open, ONE note on SO, in status queue
            so2, p2 = self._make_so_and_picking("QA-S3-SOREF")
            p2.sudo().write({"monta_pushed": True, "monta_push_state": "sent"})
            self.mock_handler = lambda m, path, pl: (
                400, {"OrderDeleteInvalidReasons": [{"Code": 99, "Message": "Already packed"}]}
            )
            msgs_before = len(so2.message_ids)
            so2.with_context(disable_cancel_warning=True).action_cancel()
            self.assertEqual(so2.state, "cancel")
            self.assertNotEqual(p2.state, "cancel")
            self.assertEqual(p2.monta_cancel_state, "refused")
            new_monta_msgs = so2.message_ids[:len(so2.message_ids) - msgs_before].filtered(
                lambda m: "Monta Integration:" in (m.body or "")
            )
            self.assertEqual(len(new_monta_msgs), 1, "Refused cancel on cancelled SO must post exactly 1 note on SO")
            self.assertIn(
                p2.id,
                self.env["stock.picking"]._monta_select_pickings_for_status_sync(batch_limit=500).ids,
            )

        def test_real_03_correction1_serialization_error_and_lock_timeout_reset(self):
            _, p = self._make_so_and_picking("QA-S3-LOCK")
            p.sudo().write({"monta_pushed": False, "monta_push_state": "pending"})

            # Check real lock_timeout reset via SHOW lock_timeout after normal lock acquire
            self.env.cr.execute("SHOW lock_timeout")
            before_timeout = self.env.cr.fetchone()[0]
            acq, *_ = p._monta_acquire_picking_cancel_lock(lock_timeout_ms=5000)
            self.assertTrue(acq)
            self.env.cr.execute("SHOW lock_timeout")
            after_timeout = self.env.cr.fetchone()[0]
            self.assertEqual(before_timeout, after_timeout, "lock_timeout must be reset after try")

            # Simulate REPEATABLE READ concurrent update error -> creates outbound_cancel without writing on picking
            with patch.object(
                type(p),
                "_monta_acquire_picking_cancel_lock",
                return_value=(False, None, None, None, None, None, "concurrent_update"),
            ):
                p.action_cancel()
            self.assertNotEqual(p.state, "cancel")
            self.assertEqual(p.monta_cancel_state, "none", "Must not write on picking during lock contention")
            retry = self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", p.id), ("operation_type", "=", "outbound_cancel"), ("state", "=", "pending")
            ], limit=1)
            self.assertTrue(retry)

        def test_real_04_correction3_404_after_timeout_5min_recheck_deletes(self):
            _, p = self._make_so_and_picking("QA-S3-T404")
            p.sudo().write({
                "monta_pushed": False,
                "monta_push_state": "pending",
                "monta_push_attempts": 1,
                "monta_push_last_error_kind": "post_timeout",
            })
            self.mock_handler = lambda m, path, pl: (404, {})
            p.action_cancel()
            self.assertEqual(p.state, "cancel")
            verify = self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", p.id), ("operation_type", "=", "outbound_cancel_verify"), ("state", "=", "pending")
            ], limit=1)
            self.assertTrue(verify)

            self.client_calls.clear()
            self.mock_handler = lambda m, path, pl: (
                (200, {"Order": {"WebshopOrderId": "QA-S3-T404", "DeliveryStatusDescription": "Processing"}})
                if m == "GET" else (204, {})
            )
            verify.write({"next_retry_at": odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.env["monta.confirmation.retry"].sudo().process_due_cancel_retries()
            self.assertEqual([c[0] for c in self.client_calls], ["GET", "DELETE"])
            self.assertEqual(verify.state, "resolved")

        def test_real_05_correction4_and_6_list_done_and_daily_activity_updates(self):
            now_d1 = datetime(2027, 1, 14, 8, 0, 0)
            now_d2 = datetime(2027, 1, 15, 8, 0, 0)
            self.cfg.write({"unshipped_alert_since": datetime(2027, 1, 10, 0, 0, 0)})

            _, p_done = self._make_so_and_picking("QA-S3-DONE2D")
            p_done.sudo().write({
                "monta_pushed": True,
                "monta_last_push": datetime(2027, 1, 11, 9, 0, 0),
                "monta_status_group": "processing",
                "monta_last_status_check": datetime(2027, 1, 13, 12, 0, 0),
            })
            p_done._monta_auto_validate_immediately()
            self.assertEqual(p_done.state, "done")

            _, p_unchecked = self._make_so_and_picking("QA-S3-UNCHK2D")
            p_unchecked.sudo().write({
                "monta_pushed": True,
                "monta_last_push": datetime(2027, 1, 11, 9, 30, 0),
                "monta_last_status_check": False,
            })

            # Checked list includes checked DONE delivery and excludes never-checked delivery
            dom = self.env["stock.picking"]._monta_unshipped_2d_domain(now=now_d1, use_alert_baseline=False)
            checked_ids = self.env["stock.picking"].sudo().search(dom).ids
            self.assertIn(p_done.id, checked_ids)
            self.assertNotIn(p_unchecked.id, checked_ids)
            unchk_dom = self.env["stock.picking"]._monta_unshipped_2d_unchecked_domain(now=now_d1, use_alert_baseline=False)
            self.assertIn(p_unchecked.id, self.env["stock.picking"].sudo().search(unchk_dom).ids)

            mail_before = self.env["mail.mail"].sudo().search_count([])
            c1 = self.env["stock.picking"]._cron_monta_alert_unshipped_2d(now=now_d1)
            self.assertGreaterEqual(c1, 1)
            self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mail_before, "No new emails allowed")

            Activity = self.env["mail.activity"].sudo()
            int_acts = Activity.search([
                ("res_model", "=", "res.partner"),
                ("res_id", "=", self.internal_user.partner_id.id),
                ("user_id", "=", self.internal_user.id),
                ("summary", "=", "Monta: Sent deliveries not shipped after 2 business days"),
            ])
            portal_acts = Activity.search([
                ("user_id", "=", self.portal_user.id),
                ("summary", "=", "Monta: Sent deliveries not shipped after 2 business days"),
            ])
            self.assertEqual(len(int_acts), 1)
            self.assertEqual(len(portal_acts), 0)

            # Day 2 updates the open activity rather than creating a second one
            self.env["stock.picking"]._cron_monta_alert_unshipped_2d(now=now_d2)
            int_acts_d2 = Activity.search([
                ("res_model", "=", "res.partner"),
                ("res_id", "=", self.internal_user.partner_id.id),
                ("user_id", "=", self.internal_user.id),
                ("summary", "=", "Monta: Sent deliveries not shipped after 2 business days"),
            ])
            self.assertEqual(len(int_acts_d2), 1)
            self.assertEqual(int_acts_d2.date_deadline, date(2027, 1, 15))


if __name__ == "__main__":
    unittest.main(verbosity=2)
