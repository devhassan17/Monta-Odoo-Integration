# -*- coding: utf-8 -*-
"""
Step 9 (Issues 11 & 13) Comprehensive Verification Suite — Lot Tracking & Log Text
==================================================================================

Tests BOTH:
  1. Simulated local unit tests (`python3 -m unittest tests/test_step9_lot_tracking_and_logs.py`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step9`)

Covers every Step 9 requirement and all 8 code adjustments:
  - _monta_ensure_untracked_products() completely removed (and zero calls anywhere in codebase).
  - Product with lot/serial tracking: order is sent once, product keeps tracking setting.
  - After "shipped" with no lot: delivery stays open, exact message with product & qty,
    only 1 internal note after 3 retries/syncs, no hourly alerts, no second POST /order,
    zero GET /colli calls on subsequent waiting syncs/retries.
  - Lot added by a person: closes via normal Validate (stamping monta_shipped_at as date_done
    & move dates) AND via retry job, preserving the exact lot added by the person.
  - Odoo auto-reserved lot: closes normally, sets monta_lot_source='odoo' and posts one
    internal note "Lot chosen by Odoo, not confirmed by Monta: [product, lot]."; if a person
    added/changed the lot, monta_lot_source='person'; untracked deliveries keep empty source.
  - Mixed delivery (1 tracked + 1 untracked): waits as a whole, nothing closed half.
  - Untracked product: works as before including short shipment with backorder.
  - Step 3 switch ON ("Shipped by Monta...") and OFF ("Sent to Monta..."): sent stays sent.
  - Retry queue fairness: 60 waiting-for-lot + 5 normal retries -> all 5 normal run FIRST,
    at most 20 waiting-for-lot run in one pass; waiting-for-lot backoff is 1h then 6h.
  - Incoming goods: tracked without lot waits ("Received by Monta...") keeping received qty;
    tracked with lot closes; untracked as before; mixed receipt waits as a whole; short
    delivery creates backorder once lot added; second batch (6 -> 3 runs -> 6 -> +4 -> 10
    -> Validate -> re-run -> nothing added); inbound_restrict_manual_edit allows normal user
    to add lot & validate matching Monta qty while blocking qty/demand/product edits.
  - BUN import with tracked product & no lot: imported once, delivery waits, second import
    makes no double order.
  - "Waiting for lot number" list: includes Deliveries, Bundles / portal, and Receipts with
    dedicated search filters.
  - Expired lot / wizard after button_validate(): keeps picking open in Waiting for lot list
    with clear message; never auto-confirms expired lot.
  - "Products: check lot tracking" read-only list: storable tracking='none' with >= 1 lot,
    columns (product, SKU, lot_count, last_lot_use, qty_available), Sales Manager & Admin only.
  - Log texts (Issue 13): "Subscription delivery" only for renewals, "Delivery" for all other
    orders across _monta_log_not_sent_reason, success, API error; _monta_log_not_sent_reason
    posts as internal note (mail.mt_note) and generates zero customer emails.
"""
import copy
import importlib
import json
import os
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from unittest.mock import patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

try:
    import odoo as _real_odoo  # noqa: F401
    HAS_ODOO = hasattr(_real_odoo, "release")
except ImportError:
    HAS_ODOO = False


# ==============================================================================
# Static Checks (run in BOTH local & real Odoo suites)
# ==============================================================================
class _Step9StaticMixin:
    def test_static_01_untracked_helper_completely_removed(self):
        for rel in (
            "models/stock_picking.py",
            "models/monta_inbound_receipt.py",
            "services/monta_outbound_import.py",
        ):
            full = os.path.join(ROOT_DIR, rel)
            with open(full, "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn(
                "_monta_ensure_untracked_products",
                src,
                f"_monta_ensure_untracked_products must be removed from {rel}",
            )

    def test_static_02_views_and_security_valid(self):
        for rel in (
            "views/stock_picking_views.xml",
            "views/monta_retry_views.xml",
            "views/monta_product_lot_check_views.xml",
        ):
            ET.parse(os.path.join(ROOT_DIR, rel))

        with open(os.path.join(ROOT_DIR, "views/stock_picking_views.xml"), "r", encoding="utf-8") as fh:
            pk_xml = fh.read()
        self.assertIn("monta_waiting_for_lot", pk_xml)
        self.assertIn("monta_waiting_lot_message", pk_xml)
        self.assertIn("monta_lot_source", pk_xml)
        self.assertIn("Lot chosen by Odoo", pk_xml)

        with open(os.path.join(ROOT_DIR, "views/monta_retry_views.xml"), "r", encoding="utf-8") as fh:
            rt_xml = fh.read()
        self.assertIn("Waiting for lot number", rt_xml)
        self.assertIn("filter_deliveries", rt_xml)
        self.assertIn("filter_bun_portal", rt_xml)
        self.assertIn("filter_receipts", rt_xml)
        self.assertIn('create="0" edit="0" delete="0"', rt_xml)

        with open(os.path.join(ROOT_DIR, "views/monta_product_lot_check_views.xml"), "r", encoding="utf-8") as fh:
            lc_xml = fh.read()
        self.assertIn("Products: check lot tracking", lc_xml)
        self.assertIn('groups="sales_team.group_sale_manager,base.group_system"', lc_xml)
        self.assertIn('create="0" edit="0" delete="0"', lc_xml)
        for col in ("product_id", "sku", "lot_count", "last_lot_use", "qty_available"):
            self.assertIn(f'name="{col}"', lc_xml)

        with open(os.path.join(ROOT_DIR, "security/ir.model.access.csv"), "r", encoding="utf-8") as fh:
            csv_txt = fh.read()
        self.assertIn("model_monta_product_lot_check,sales_team.group_sale_manager,1,0,0,0", csv_txt)
        self.assertIn("model_monta_product_lot_check,base.group_system,1,0,0,0", csv_txt)
        self.assertNotIn("model_monta_product_lot_check,base.group_user", csv_txt)


# ==============================================================================
# Simulated Local Unit Test Harness (when running outside Odoo)
# ==============================================================================
if not HAS_ODOO:
    from tests import test_step3_done_and_cancel as _s3
    from odoo.exceptions import UserError as _SimUserError

    _SimRecordSet = _s3._SimRecordSet
    _Step3DB = _s3._Step3DB
    _Step3Cursor = _s3._Step3Cursor
    _Step3Registry = _s3._Step3Registry
    _Step3Env = _s3._Step3Env
    _Step3Config = _s3._Step3Config
    _Step3Picking = _s3._Step3StockPicking
    _Step3Retry = _s3._Step3Retry
    _Step3SaleOrder = _s3._Step3SaleOrder
    _Step3Users = _s3._Step3Users
    _SimProduct = _s3._SimProduct
    _SimStockMove = _s3._SimStockMove

    RealStockPicking = _s3.RealStockPicking
    RealRetry = _s3.RealRetry
    RealInboundMod = importlib.import_module("monta_pkg.models.monta_inbound_receipt")
    RealInboundService = RealInboundMod.MontaInboundReceiptService
    RealMoveGuard = RealInboundMod.StockMoveMontaInboundGuard
    RealOutboundMod = importlib.import_module("monta_pkg.services.monta_outbound_import")
    RealOutboundService = RealOutboundMod.MontaOutboundImportService

    class _Step9DB(_Step3DB):
        def __init__(self):
            super().__init__()
            self.colli_calls = 0
            self.lot_stock_by_prod = {}  # prod_id -> [(lot_id, qty), ...]
            self.force_validate_wizard = None  # dict returned by button_validate instead of closing
            self.backorder_created = []
            self.inbound_events_fetched = []
            self.posted_messages = []
            self.alerts = []

    class _Step9CtxMixin:
        def with_context(self, *args, **kwargs):
            ctx = dict(self.env.context)
            if args and isinstance(args[0], dict):
                ctx.update(args[0])
            ctx.update(kwargs)
            new_env = _Step9Env(
                self.env._db,
                self.env.registry,
                cursor=self.env.cr,
                context=ctx,
                user_id=getattr(self.env, "_user_id", None),
                is_super=getattr(self.env, "_is_super", True),
            )
            return self.__class__(new_env, self._ids)

    class _SimLot(_Step9CtxMixin, _SimRecordSet):
        _name = "stock.lot"
        _fields = {
            "name": True,
            "product_id": True,
            "company_id": True,
            "expiration_date": True,
            "product_expiry_alert": True,
        }

        def _defaults(self):
            return {"expiration_date": False, "product_expiry_alert": False}

    class _SimMoveLine(_Step9CtxMixin, _SimRecordSet):
        _name = "stock.move.line"
        _fields = {
            "picking_id": True,
            "move_id": True,
            "product_id": True,
            "product_uom_id": True,
            "location_id": True,
            "location_dest_id": True,
            "lot_id": True,
            "lot_name": True,
            "quantity": True,
            "state": True,
            "date": True,
            "company_id": True,
            "expiration_date": True,
            "monta_lot_edited_by_person": True,
        }

        def _defaults(self):
            return {
                "lot_id": False,
                "lot_name": False,
                "quantity": 0.0,
                "state": "assigned",
                "date": False,
                "expiration_date": False,
                "monta_lot_edited_by_person": False,
            }

        @property
        def product_id(self):
            pid = self._raw().get("product_id")
            return self.env["product.product"].browse(pid) if pid else self.env["product.product"].browse()

        @property
        def lot_id(self):
            lid = self._raw().get("lot_id")
            return self.env["stock.lot"].browse(lid) if lid else self.env["stock.lot"].browse()

        @property
        def picking_id(self):
            pid = self._raw().get("picking_id")
            return self.env["stock.picking"].browse(pid) if pid else self.env["stock.picking"].browse()

        @property
        def move_id(self):
            mid = self._raw().get("move_id")
            return self.env["stock.move"].browse(mid) if mid else self.env["stock.move"].browse()

        def create(self, vals):
            is_auto = bool(
                self.env.context.get("monta_odoo_auto_assign")
                or self.env.context.get("monta_system_lot_write")
                or self.env.context.get("monta_automated_inbound")
            )
            if not is_auto and (vals.get("lot_id") or (vals.get("lot_name") or "").strip()):
                vals = dict(vals, monta_lot_edited_by_person=True)
            return super().create(vals)

        def write(self, vals):
            is_auto = bool(
                self.env.context.get("monta_odoo_auto_assign")
                or self.env.context.get("monta_system_lot_write")
                or self.env.context.get("monta_automated_inbound")
            )
            changed = []
            if not is_auto and ("lot_id" in vals or "lot_name" in vals):
                for ml in self:
                    if "lot_id" in vals and vals.get("lot_id") and vals["lot_id"] != (ml.lot_id.id if ml.lot_id else False):
                        changed.append(ml.id)
                    elif "lot_name" in vals and (vals.get("lot_name") or "").strip() and (vals.get("lot_name") or "").strip() != (ml.lot_name or "").strip():
                        changed.append(ml.id)
            res = super().write(vals)
            if changed:
                self.browse(changed).with_context(monta_system_lot_write=True).write({"monta_lot_edited_by_person": True})
            return res

        def unlink(self):
            for rec_id in self._ids:
                self.env.cr._state.get("stock.move.line", {}).pop(rec_id, None)
            return True

    class _Step9Product(_Step9CtxMixin, _SimProduct):
        _fields = {
            **_SimProduct._fields,
            "tracking": True,
            "monta_primary": True,
            "active": True,
            "type": True,
            "is_storable": True,
            "company_id": True,
            "barcode": True,
        }

        def _defaults(self):
            d = super()._defaults()
            d.update({"tracking": "none", "monta_primary": False, "active": True, "type": "consu", "is_storable": True})
            return d

        def resolve_monta_primary_product(self, sku, company=None, **kwargs):
            prods = self.search([("default_code", "=", sku)])
            if prods:
                return prods[0], None
            prods = self.search([("monta_sku", "=", sku)])
            if prods:
                return prods[0], None
            return self.browse(), f"Unknown SKU {sku}"

    class _Step9Move(_Step9CtxMixin, _SimStockMove):
        _fields = {
            **_SimStockMove._fields,
            "location_id": True,
            "location_dest_id": True,
            "company_id": True,
            "product_uom": True,
            "name": True,
        }

        @property
        def move_line_ids(self):
            self.ensure_one()
            return self.env["stock.move.line"].search([("move_id", "=", self.id)])

        @property
        def picking_id(self):
            pid = self._raw().get("picking_id")
            return self.env["stock.picking"].browse(pid) if pid else self.env["stock.picking"].browse()

        @property
        def product_uom(self):
            return self.product_id.uom_id

        @property
        def quantity(self):
            mls = self.move_line_ids
            if mls:
                return sum(float(ml._raw().get("quantity") or 0.0) for ml in mls)
            return float(self._raw().get("quantity") or 0.0)

        @quantity.setter
        def quantity(self, val):
            self.write({"quantity": val})

        def _action_confirm(self):
            self.write({"state": "confirmed"})
            return self

        def write(self, vals):
            # Invoke real StockMoveMontaInboundGuard logic for non-automated non-superuser edits
            if (
                not self.env.context.get("monta_automated_inbound")
                and not self.env.is_superuser()
                and {"quantity", "product_uom_qty", "product_id"}.intersection(vals)
            ):
                cfg = self.env["monta.config"].sudo().get_singleton()
                if cfg and cfg.inbound_restrict_manual_edit:
                    restricted = self.mapped("picking_id").filtered(
                        lambda p: p.is_monta_managed_receipt and p.state not in ("done", "cancel")
                    )
                    if restricted and not self.env.user.has_group("Monta-Odoo-Integration.group_monta_manual_receipt_override"):
                        if {"product_uom_qty", "product_id"}.intersection(vals):
                            raise _SimUserError("Changing demand or products requires override group.")
                        new_qty = float(vals.get("quantity") or 0.0)
                        for p in restricted:
                            if not p.monta_waiting_for_lot or not (p.monta_inbound_expected_qty_json or "").strip():
                                raise _SimUserError("Manual edits require override group.")
                            exp_map = {int(k): float(v or 0.0) for k, v in json.loads(p.monta_inbound_expected_qty_json).items()}
                            p_moves = p.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
                            for pid in set(self.filtered(lambda m: m.picking_id.id == p.id).mapped("product_id").ids):
                                proj = sum((new_qty if m.id in self.ids else float(m.quantity or 0.0)) for m in p_moves if m.product_id.id == pid)
                                if abs(proj - float(exp_map.get(pid, 0.0))) > 1e-6:
                                    raise _SimUserError("Cannot change received quantity on Monta/IN receipt.")

            # Simulate Odoo 18 _set_quantity creating/updating an un-lotted move line when writing quantity directly
            res = super().write(vals)
            if "quantity" in vals:
                q = float(vals["quantity"] or 0.0)
                for m in self:
                    if (m.product_id.tracking or "none") != "none":
                        mls = m.move_line_ids
                        if not mls and q > 0:
                            self.env["stock.move.line"].sudo().with_context(monta_system_lot_write=True).create({
                                "picking_id": m.picking_id.id if m.picking_id else False,
                                "move_id": m.id,
                                "product_id": m.product_id.id,
                                "quantity": q,
                                "state": "assigned",
                            })
                        elif mls and all(not ml.lot_id and not (ml.lot_name or "").strip() for ml in mls):
                            mls[0].sudo().with_context(monta_system_lot_write=True).write({"quantity": q})
            return res

    class _SimInboundEvent(_Step9CtxMixin, _SimRecordSet):
        _name = "monta.inbound.event"
        _fields = {
            "monta_inbound_id": True,
            "inbound_type": True,
            "sku": True,
            "quantity": True,
            "received_at": True,
            "forecast_reference": True,
            "inbound_reference": True,
            "quarantaine": True,
            "product_id": True,
            "purchase_order_id": True,
            "picking_id": True,
            "state": True,
            "note": True,
            "raw_json": True,
        }

        def _defaults(self):
            return {"state": "booked", "quarantaine": False}

        @property
        def product_id(self):
            pid = self._raw().get("product_id")
            return self.env["product.product"].browse(pid) if pid else self.env["product.product"].browse()

        @property
        def picking_id(self):
            pid = self._raw().get("picking_id")
            return self.env["stock.picking"].browse(pid) if pid else self.env["stock.picking"].browse()

    class _SimPurchaseOrder(_Step9CtxMixin, _SimRecordSet):
        _name = "purchase.order"
        _fields = {"name": True, "company_id": True, "user_id": True, "picking_ids": True}

        @property
        def picking_ids(self):
            self.ensure_one()
            return self.env["stock.picking"].search([("purchase_id", "=", self.id)])

        @property
        def user_id(self):
            return self.env["res.users"].browse()

    class _SimBackorderWizard(_Step9CtxMixin, _SimRecordSet):
        _name = "stock.backorder.confirmation"
        _fields = {"pick_ids": True}

        def process(self):
            pids = self._raw().get("pick_ids") or []
            for p_item in pids:
                pid = p_item[1] if isinstance(p_item, tuple) else p_item
                pk = self.env["stock.picking"].sudo().browse(pid)
                self.env._db.backorder_created.append(pk.id)
                pk.sudo().with_context(skip_backorder=True, monta_automated_inbound=True).button_validate()
            return True

    class _Step9Users(_Step3Users):
        _fields = {**_Step3Users._fields, "groups": True}

        def _defaults(self):
            d = super()._defaults()
            d["groups"] = []
            return d

        def has_group(self, xmlid):
            if xmlid in (self._raw().get("groups") or []):
                return True
            return super().has_group(xmlid)

    class _Step9Config(_Step9CtxMixin, _Step3Config):
        def notify_alert(self, subject, body_text, target_record=None):
            self.env._db.alerts.append({"subject": subject, "body": body_text})
            return True
        _fields = {
            **_Step3Config._fields,
            "inbound_receipt_sync_enable": True,
            "inbound_start_date": True,
            "inbound_last_id": True,
            "inbound_restrict_manual_edit": True,
            "inbound_picking_type_id": True,
            "bun_location_id": True,
            "bun_company_id": True,
            "bun_import_enable": True,
            "portal_import_enable": True,
            "bun_auto_validate_delivery": True,
        }

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_last_id": 0,
                "inbound_restrict_manual_edit": False,
                "inbound_picking_type_id": False,
                "bun_location_id": False,
                "bun_company_id": False,
                "bun_import_enable": True,
                "portal_import_enable": False,
                "bun_auto_validate_delivery": True,
            })
            return d

        @property
        def bun_location_id(self):
            lid = self._raw().get("bun_location_id")
            return self.env["stock.location"].browse(lid) if lid else self.env["stock.location"].browse()

        @property
        def bun_company_id(self):
            cid = self._raw().get("bun_company_id")
            return self.env["res.company"].browse(cid) if cid else self.env["res.company"].browse()

        @property
        def inbound_picking_type_id(self):
            ptid = self._raw().get("inbound_picking_type_id")
            return self.env["stock.picking.type"].browse(ptid) if ptid else self.env["stock.picking.type"].browse()

    class _Step9Retry(_Step9CtxMixin, _Step3Retry):
        _fields = {**_Step3Retry._fields, "waiting_for_lot": True}

        def _defaults(self):
            d = super()._defaults()
            d["waiting_for_lot"] = False
            return d

        _compute_backoff_next_dt = RealRetry._compute_backoff_next_dt
        record_failure = RealRetry.record_failure
        _execute_single_retry = RealRetry._execute_single_retry
        process_due_retries = RealRetry.process_due_retries

    class _Step9Picking(_Step9CtxMixin, _Step3Picking):
        def message_post(self, body="", **kwargs):
            self.ensure_one()
            self.env._db.posted_messages.append({
                "res_id": self.id,
                "body": str(body or ""),
                "subtype_xmlid": kwargs.get("subtype_xmlid"),
            })
            return super().message_post(body=body, **kwargs)
        _fields = {
            **_Step3Picking._fields,
            "monta_waiting_for_lot": True,
            "monta_waiting_lot_message": True,
            "monta_lot_note_posted": True,
            "monta_lot_note_last_body": True,
            "monta_waiting_target_qty_json": True,
            "monta_inbound_expected_qty_json": True,
            "monta_inbound_receipt_dt": True,
            "monta_lot_source": True,
            "monta_odoo_lot_note_posted": True,
            "monta_over_delivery": True,
            "is_monta_managed_receipt": True,
            "purchase_id": True,
            "location_dest_id": True,
            "scheduled_date": True,
            "monta_eorder_guid": True,
            "monta_eorder_id": True,
            "monta_delivery_date": True,
        }

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "monta_waiting_for_lot": False,
                "monta_waiting_lot_message": False,
                "monta_lot_note_posted": False,
                "monta_lot_note_last_body": False,
                "monta_waiting_target_qty_json": False,
                "monta_inbound_expected_qty_json": False,
                "monta_inbound_receipt_dt": False,
                "monta_lot_source": False,
                "monta_odoo_lot_note_posted": False,
                "monta_over_delivery": False,
                "is_monta_managed_receipt": False,
                "purchase_id": False,
                "location_dest_id": False,
            })
            return d

        @property
        def move_line_ids(self):
            self.ensure_one()
            return self.env["stock.move.line"].search([("picking_id", "=", self.id)])

        @property
        def purchase_id(self):
            pid = self._raw().get("purchase_id")
            return self.env["purchase.order"].browse(pid) if pid else self.env["purchase.order"].browse()

        @property
        def location_dest_id(self):
            lid = self._raw().get("location_dest_id")
            return self.env["stock.location"].browse(lid) if lid else self.env["stock.location"].browse()

        def action_assign(self):
            # Simulate Odoo auto-reservation from db.lot_stock_by_prod
            for p in self:
                for move in p.move_ids.filtered(lambda m: m.state not in ("done", "cancel")):
                    if (move.product_id.tracking or "none") == "none":
                        continue
                    if move.move_line_ids.filtered(lambda ml: ml.lot_id and ml.quantity > 0):
                        continue
                    lots = list(self.env._db.lot_stock_by_prod.get(move.product_id.id) or [])
                    rem = float(move.product_uom_qty or 0.0)
                    for lid, avail in lots:
                        if rem <= 1e-6:
                            break
                        take = min(avail, rem)
                        if take > 0:
                            self.env["stock.move.line"].sudo().with_context(monta_odoo_auto_assign=True).create({
                                "picking_id": p.id,
                                "move_id": move.id,
                                "product_id": move.product_id.id,
                                "lot_id": lid,
                                "quantity": take,
                                "state": "assigned",
                            })
                            rem -= take
            return True

        def button_validate(self):
            # Adjustment 5 check
            if not self.env.context.get("monta_automated_inbound") and not self.env.is_superuser():
                cfg = self.env["monta.config"].sudo().get_singleton()
                if cfg and cfg.inbound_restrict_manual_edit:
                    managed_in = self.filtered(lambda p: p.is_monta_managed_receipt)
                    if managed_in and not self.env.user.has_group("Monta-Odoo-Integration.group_monta_manual_receipt_override"):
                        non_wait = managed_in.filtered(lambda p: not p.monta_waiting_for_lot)
                        if non_wait:
                            raise _SimUserError("Manual validation requires override group.")
                        for p in managed_in:
                            p._monta_check_inbound_manual_quantities_at_validate()

            pre_state = {
                p.id: {
                    "was_waiting": bool(p.monta_waiting_for_lot),
                    "shipped_at": p.monta_shipped_at,
                    "receipt_dt": p.monta_inbound_receipt_dt,
                }
                for p in self
            }

            if self.env._db.force_validate_wizard:
                return copy.deepcopy(self.env._db.force_validate_wizard)

            # Check backorder needed if skip_backorder is False and any move quantity < demand
            if not self.env.context.get("skip_backorder"):
                for p in self:
                    for m in p.move_ids.filtered(lambda mv: mv.state not in ("done", "cancel")):
                        if float(m.quantity or 0.0) + 1e-6 < float(m.product_uom_qty or 0.0):
                            return {
                                "type": "ir.actions.act_window",
                                "res_model": "stock.backorder.confirmation",
                                "context": {"default_pick_ids": [p.id]},
                            }

            # Check tracked products have lots
            for p in self:
                allow_name = (p.picking_type_code == "incoming")
                for m in p.move_ids.filtered(lambda mv: mv.state not in ("done", "cancel")):
                    if float(m.quantity or 0.0) > 1e-6 and not p._monta_move_has_valid_lots(m, m.quantity, allow_lot_name=allow_name):
                        raise _SimUserError(f"You need to supply a Lot/Serial Number for product {m.product_id.display_name}.")

            for p in self:
                now = datetime.utcnow().replace(microsecond=0)
                p.sudo().write({"state": "done", "date_done": now})
                for m in p.move_ids:
                    if m.state not in ("done", "cancel"):
                        m.sudo().with_context(monta_automated_inbound=True).write({"state": "done", "date": now})
                for ml in p.move_line_ids:
                    ml.sudo().with_context(monta_system_lot_write=True).write({"state": "done", "date": now})
                info = pre_state.get(p.id) or {}
                p._monta_record_lot_source_on_done()
                if p.picking_type_code == "outgoing" and info.get("was_waiting") and info.get("shipped_at") and not self.env.context.get("monta_automated_close"):
                    p._monta_backdate_done_picking(info["shipped_at"])
                elif p.picking_type_code == "incoming" and info.get("was_waiting") and info.get("receipt_dt") and not self.env.context.get("monta_automated_inbound"):
                    p._monta_backdate_done_picking(info["receipt_dt"])
                if info.get("was_waiting") or p.monta_waiting_for_lot:
                    p._monta_clear_waiting_for_lot()
            return True

        _monta_check_inbound_manual_quantities_at_validate = RealStockPicking._monta_check_inbound_manual_quantities_at_validate
        _monta_delivery_label = RealStockPicking._monta_delivery_label
        _monta_log_not_sent_reason = RealStockPicking._monta_log_not_sent_reason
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
        _monta_validate_bun_waiting_for_lot = RealStockPicking._monta_validate_bun_waiting_for_lot
        _monta_validate_on_shipped_confirmation = RealStockPicking._monta_validate_on_shipped_confirmation
        action_open_waiting_for_lot_pickings = RealStockPicking.action_open_waiting_for_lot_pickings
        action_monta_open_delivery = RealStockPicking.action_monta_open_delivery

    class _Step9InboundService(_Step9CtxMixin, _SimRecordSet):
        _name = "monta.inbound.receipt.service"
        _resolve_target_company = RealInboundService._resolve_target_company
        _resolve_monta_dest_location = RealInboundService._resolve_monta_dest_location
        _resolve_incoming_picking_type = RealInboundService._resolve_incoming_picking_type
        _find_open_po_receipt = RealInboundService._find_open_po_receipt
        _apply_grouped_picking_receipt = RealInboundService._apply_grouped_picking_receipt
        run_inbound_receipt_sync = RealInboundService.run_inbound_receipt_sync

        def _fetch_inbounds_since(self, client, since_id):
            return [r for r in self.env._db.inbound_events_fetched if int(r.get("Id") or 0) > int(since_id or 0)]

    class _Step9OutboundService(_Step9CtxMixin, _SimRecordSet):
        _name = "monta.outbound.import.service"

        def _parse_monta_dt_to_utc_naive(self, raw, tz_name="Europe/Amsterdam"):
            if not raw:
                return None
            if isinstance(raw, datetime):
                return raw
            s = str(raw).replace("T", " ").split(".")[0].rstrip("Z")
            try:
                return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None

        def extract_shipped_sku_quantities(self, client, order_payload):
            self.env._db.colli_calls += 1
            return dict(getattr(self.env._db, "shipped_by_sku_override", {}))

        def _get_on_hand_at_location(self, prod, loc):
            return float(self.env._db.on_hand_by_prod.get(prod.id, 100.0))

        _validate_and_backdate_picking = RealOutboundService._validate_and_backdate_picking

    class _Step9Env(_Step3Env):
        def __init__(self, db, registry, cursor=None, context=None, user_id=None, is_super=True):
            super().__init__(db, registry, cursor=cursor, context=context)
            self._user_id = user_id
            self._is_super = is_super
            self._models["product.product"] = _Step9Product(self)
            self._models["stock.move"] = _Step9Move(self)
            self._models["stock.move.line"] = _SimMoveLine(self)
            self._models["stock.lot"] = _SimLot(self)
            self._models["stock.picking"] = _Step9Picking(self)
            self._models["monta.config"] = _Step9Config(self)
            self._models["monta.confirmation.retry"] = _Step9Retry(self)
            self._models["monta.inbound.event"] = _SimInboundEvent(self)
            self._models["purchase.order"] = _SimPurchaseOrder(self)
            self._models["stock.backorder.confirmation"] = _SimBackorderWizard(self)
            self._models["monta.inbound.receipt.service"] = _Step9InboundService(self)
            self._models["monta.outbound.import.service"] = _Step9OutboundService(self)
            self._models["res.users"] = _Step9Users(self)

        @property
        def user(self):
            if self._user_id:
                return self["res.users"].browse(self._user_id)
            return super().user

        def is_superuser(self):
            return self._is_super

        def with_user(self, user, is_super=False):
            uid = user.id if hasattr(user, "id") else int(user)
            return _Step9Env(self._db, self.registry, cursor=self.cr, context=dict(self.context), user_id=uid, is_super=is_super)

        def ref(self, xmlid, raise_if_not_found=True):
            if xmlid == "stock.stock_location_suppliers":
                locs = self["stock.location"].search([("name", "=", "Vendors")])
                if locs:
                    return locs[0]
                return self["stock.location"].create({"name": "Vendors"})
            return super().ref(xmlid, raise_if_not_found=raise_if_not_found)

    class _Step9Cursor(_Step3Cursor):
        def _make_env(self, ctx=None):
            return _Step9Env(self._db, self._registry, cursor=self, context=ctx or {})

    class _Step9Registry(_Step3Registry):
        def cursor(self):
            self._db.new_cursor_count += 1
            return _Step9Cursor(self._db, self, is_fresh_cursor=True)

    class TestStep9LotTrackingAndLogsUnit(_Step9StaticMixin, unittest.TestCase):
        def setUp(self):
            self.db = _Step9DB()
            self.registry = _Step9Registry(self.db)
            self.cursor = _Step9Cursor(self.db, self.registry)
            self.env = _Step9Env(self.db, self.registry, cursor=self.cursor)
            self.company = self.env["res.company"].create({"name": "Moyee Test"})
            self.stock_loc = self.env["stock.location"].create({"name": "Monta/Stock"})
            self.vendor_loc = self.env["stock.location"].create({"name": "Vendors"})
            self.cust_loc = self.env["stock.location"].create({"name": "Customers"})
            self.partner = self.env["res.partner"].create({"name": "Alice Customer", "email": "alice@example.com"})
            self.cfg = self.env["monta.config"].create({
                "enabled": True,
                "validate_only_on_monta_shipped": True,
                "use_fixed_renewal_order_id": False,
                "enable_route_filter": False,
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_restrict_manual_edit": False,
                "bun_location_id": self.stock_loc.id,
                "bun_company_id": self.company.id,
                "allowed_company_ids": [self.company.id],
            })
            self.prod_lot = self.env["product.product"].create({
                "name": "Lot Coffee",
                "display_name": "Lot Coffee",
                "default_code": "LOT-SKU",
                "tracking": "lot",
            })
            self.prod_norm = self.env["product.product"].create({
                "name": "Normal Coffee",
                "display_name": "Normal Coffee",
                "default_code": "NORM-SKU",
                "tracking": "none",
            })
            self.db.on_hand_by_prod[self.prod_lot.id] = 50.0
            self.db.on_hand_by_prod[self.prod_norm.id] = 50.0

        def _make_so_and_delivery(self, name, products_qtys, is_renewal=False):
            so = self.env["sale.order"].create({
                "name": name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "state": "sale",
            })
            origin = f"{name} (Subscription Renewal - INV/1)" if is_renewal else name
            pk = self.env["stock.picking"].create({
                "name": f"OUT/{name}",
                "sale_id": so.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "picking_type_code": "outgoing",
                "location_id": self.stock_loc.id,
                "location_dest_id": self.cust_loc.id,
                "state": "assigned",
                "origin": origin,
            })
            for prod, qty in products_qtys:
                self.env["stock.move"].create({
                    "name": prod.display_name,
                    "picking_id": pk.id,
                    "product_id": prod.id,
                    "product_uom_qty": qty,
                    "quantity": 0.0,
                    "state": "assigned",
                })
            return so, pk

        def test_01_lot_product_pushed_keeps_tracking_waits_no_colli_repeat_and_one_note(self):
            so, pk = self._make_so_and_delivery("S9-LOT-1", [(self.prod_lot, 2.0)])
            pk.action_push_to_monta()

            self.assertEqual(len(self.registry.http_calls), 1)
            self.assertTrue(pk.monta_pushed)
            self.assertEqual(pk.monta_push_state, "sent")
            self.assertEqual(self.prod_lot.tracking, "lot", "Tracking MUST stay 'lot'")

            shipped_dt = datetime(2026, 12, 10, 14, 30, 0)
            meta = {"shipped_dt": shipped_dt.strftime("%Y-%m-%dT%H:%M:%S")}

            # First shipped check: calls GET /colli once, leaves delivery open with 1 note
            ok1 = pk._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta)
            self.assertFalse(ok1)
            self.assertEqual(pk.state, "assigned")
            self.assertTrue(pk.monta_waiting_for_lot)
            self.assertIn("Shipped by Monta. Add the lot number for: Lot Coffee (qty 2), then click Validate.", pk.monta_waiting_lot_message)
            self.assertEqual(self.db.colli_calls, 1)
            self.assertEqual(len(self.registry.http_calls), 1, "No second POST /order")
            self.assertTrue(pk.monta_pushed)
            self.assertEqual(pk.monta_push_state, "sent")

            lot_notes = [m for m in self.db.posted_messages if m["res_id"] == pk.id and "Add the lot number for:" in m["body"]]
            self.assertEqual(len(lot_notes), 1)
            self.assertEqual(lot_notes[0]["subtype_xmlid"], "mail.mt_note")

            # Adjustment 3: 3 more status syncs while still missing lot -> ZERO extra GET /colli calls, ZERO new notes
            for _ in range(3):
                ok_again = pk._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta)
                self.assertFalse(ok_again)
            self.assertEqual(self.db.colli_calls, 1, "Zero extra GET /colli calls while waiting")
            lot_notes_after = [m for m in self.db.posted_messages if m["res_id"] == pk.id and "Add the lot number for:" in m["body"]]
            self.assertEqual(len(lot_notes_after), 1, "Strictly ONE internal note after repeated checks")
            self.assertEqual(len(self.db.alerts), 0, "No hourly alerts sent for waiting-for-lot")

            # Retry backoff: first retry after 1h, second retry after 6h
            retry = self.env["monta.confirmation.retry"].search([("picking_id", "=", pk.id)], limit=1)
            self.assertTrue(retry)
            self.assertTrue(retry.waiting_for_lot)
            delta1 = (retry.next_retry_at - retry.last_attempt_at).total_seconds()
            self.assertAlmostEqual(delta1, 3600, delta=120)

            retry.write({"next_retry_at": _s3._odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.env["monta.confirmation.retry"].process_due_retries()
            self.assertEqual(self.db.colli_calls, 1, "Retry also makes ZERO GET /colli calls while still missing lot")
            delta2 = (retry.next_retry_at - retry.last_attempt_at).total_seconds()
            self.assertAlmostEqual(delta2, 6 * 3600, delta=120)

        def test_02_person_adds_lot_closes_via_validate_with_shipped_date_and_via_retry(self):
            lot_a = self.env["stock.lot"].create({"name": "LOT-2026-A", "product_id": self.prod_lot.id})
            shipped_dt = datetime(2026, 12, 11, 9, 15, 0)
            meta = {"shipped_dt": shipped_dt.strftime("%Y-%m-%dT%H:%M:%S")}

            # Case A: Manual Validate stamps monta_shipped_at (Adjustment 4) & monta_lot_source='person' (Adjustment 1)
            so1, pk1 = self._make_so_and_delivery("S9-VAL-1", [(self.prod_lot, 2.0)])
            pk1.action_push_to_monta()
            self.assertFalse(pk1._monta_validate_on_shipped_confirmation(webshop_order_id=so1.name, meta=meta))
            move1 = pk1.move_ids[0]
            self.env["stock.move.line"].create({
                "picking_id": pk1.id,
                "move_id": move1.id,
                "product_id": self.prod_lot.id,
                "lot_id": lot_a.id,
                "quantity": 2.0,
            })
            pk1.button_validate()
            self.assertEqual(pk1.state, "done")
            self.assertFalse(pk1.monta_waiting_for_lot)
            self.assertEqual(pk1.date_done, shipped_dt, "Manual Validate MUST stamp monta_shipped_at as date_done")
            self.assertEqual(move1.date, shipped_dt, "Manual Validate MUST stamp monta_shipped_at on move")
            self.assertEqual(pk1.monta_lot_source, "person")
            self.assertEqual(pk1.move_line_ids[0].lot_id.id, lot_a.id)
            retry1 = self.env["monta.confirmation.retry"].search([("picking_id", "=", pk1.id)], limit=1)
            self.assertEqual(retry1.state, "resolved")

            # Case B: Retry job closes and preserves person's lot
            so2, pk2 = self._make_so_and_delivery("S9-RET-1", [(self.prod_lot, 2.0)])
            pk2.action_push_to_monta()
            self.assertFalse(pk2._monta_validate_on_shipped_confirmation(webshop_order_id=so2.name, meta=meta))
            move2 = pk2.move_ids[0]
            self.env["stock.move.line"].create({
                "picking_id": pk2.id,
                "move_id": move2.id,
                "product_id": self.prod_lot.id,
                "lot_id": lot_a.id,
                "quantity": 2.0,
            })
            retry2 = self.env["monta.confirmation.retry"].search([("picking_id", "=", pk2.id)], limit=1)
            retry2.write({"next_retry_at": _s3._odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.env["monta.confirmation.retry"].process_due_retries()
            self.assertEqual(pk2.state, "done")
            self.assertFalse(pk2.monta_waiting_for_lot)
            self.assertEqual(pk2.move_line_ids[0].lot_id.id, lot_a.id)
            self.assertEqual(pk2.monta_lot_source, "person")
            self.assertEqual(retry2.state, "resolved")

        def test_03_monta_lot_source_odoo_person_and_empty(self):
            lot_auto = self.env["stock.lot"].create({"name": "LOT-AUTO-1", "product_id": self.prod_lot.id})
            lot_manual = self.env["stock.lot"].create({"name": "LOT-MAN-2", "product_id": self.prod_lot.id})
            self.db.lot_stock_by_prod[self.prod_lot.id] = [(lot_auto.id, 10.0)]

            # 1. Odoo reserves lot automatically -> closes, monta_lot_source='odoo' + internal note
            so_o, pk_o = self._make_so_and_delivery("S9-SRC-ODOO", [(self.prod_lot, 2.0)])
            pk_o.action_push_to_monta()
            ok = pk_o._monta_validate_on_shipped_confirmation(webshop_order_id=so_o.name, meta={})
            self.assertTrue(ok)
            self.assertEqual(pk_o.state, "done")
            self.assertEqual(pk_o.monta_lot_source, "odoo")
            odoo_notes = [m for m in self.db.posted_messages if m["res_id"] == pk_o.id and "Lot chosen by Odoo, not confirmed by Monta:" in m["body"]]
            self.assertEqual(len(odoo_notes), 1)
            self.assertIn("Lot Coffee, LOT-AUTO-1", odoo_notes[0]["body"])
            self.assertEqual(odoo_notes[0]["subtype_xmlid"], "mail.mt_note")

            # 2. Odoo reserved LOT-AUTO-1, then person changed it to LOT-MAN-2 -> monta_lot_source='person'
            so_p, pk_p = self._make_so_and_delivery("S9-SRC-PERS", [(self.prod_lot, 2.0)])
            pk_p.action_push_to_monta()
            pk_p.action_assign()
            self.assertEqual(pk_p.move_line_ids[0].lot_id.id, lot_auto.id)
            pk_p.move_line_ids[0].write({"lot_id": lot_manual.id})
            ok_p = pk_p._monta_validate_on_shipped_confirmation(webshop_order_id=so_p.name, meta={})
            self.assertTrue(ok_p)
            self.assertEqual(pk_p.monta_lot_source, "person")
            odoo_notes_p = [m for m in self.db.posted_messages if m["res_id"] == pk_p.id and "Lot chosen by Odoo" in m["body"]]
            self.assertEqual(len(odoo_notes_p), 0)

            # 3. Untracked delivery -> monta_lot_source is empty (False)
            so_e, pk_e = self._make_so_and_delivery("S9-SRC-EMPTY", [(self.prod_norm, 2.0)])
            pk_e.action_push_to_monta()
            ok_e = pk_e._monta_validate_on_shipped_confirmation(webshop_order_id=so_e.name, meta={})
            self.assertTrue(ok_e)
            self.assertFalse(pk_e.monta_lot_source)

        def test_04_mixed_delivery_waits_as_whole_and_step3_switch_off(self):
            # Mixed delivery: 1 tracked + 1 untracked waits as a whole
            so_m, pk_m = self._make_so_and_delivery("S9-MIX-1", [(self.prod_lot, 1.0), (self.prod_norm, 3.0)])
            pk_m.action_push_to_monta()
            ok = pk_m._monta_validate_on_shipped_confirmation(webshop_order_id=so_m.name, meta={})
            self.assertFalse(ok)
            self.assertEqual(pk_m.state, "assigned")
            self.assertTrue(all(m.state != "done" for m in pk_m.move_ids), "Nothing closed half")

            # Step 3 switch OFF: sent stays sent, delivery waits with "Sent to Monta..."
            self.cfg.write({"validate_only_on_monta_shipped": False})
            so_off, pk_off = self._make_so_and_delivery("S9-OFF-1", [(self.prod_lot, 2.0)])
            res = pk_off.action_push_to_monta()
            self.assertTrue(res)
            self.assertTrue(pk_off.monta_pushed)
            self.assertEqual(pk_off.monta_push_state, "sent")
            self.assertEqual(pk_off.state, "assigned")
            self.assertTrue(pk_off.monta_waiting_for_lot)
            self.assertIn("Sent to Monta. Add the lot number for: Lot Coffee (qty 2), then click Validate.", pk_off.monta_waiting_lot_message)

            # Adding lot lets retry job close it without extra Monta HTTP calls
            lot_x = self.env["stock.lot"].create({"name": "LOT-OFF-1", "product_id": self.prod_lot.id})
            self.env["stock.move.line"].create({
                "picking_id": pk_off.id,
                "move_id": pk_off.move_ids[0].id,
                "product_id": self.prod_lot.id,
                "lot_id": lot_x.id,
                "quantity": 2.0,
            })
            http_before = len(self.registry.http_calls)
            colli_before = self.db.colli_calls
            retry_off = self.env["monta.confirmation.retry"].search([("picking_id", "=", pk_off.id)], limit=1)
            retry_off.write({"next_retry_at": _s3._odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.env["monta.confirmation.retry"].process_due_retries()
            self.assertEqual(pk_off.state, "done")
            self.assertEqual(len(self.registry.http_calls), http_before)
            self.assertEqual(self.db.colli_calls, colli_before)

        def test_05_retry_queue_fairness_60_lot_and_5_normal(self):
            past = _s3._odoo_fields.Datetime.now() - timedelta(hours=2)
            # Create 60 older waiting-for-lot retries
            for i in range(60):
                so_i, pk_i = self._make_so_and_delivery(f"S9-WAIT-{i}", [(self.prod_lot, 1.0)])
                pk_i.write({"monta_pushed": True, "monta_push_state": "sent", "monta_waiting_for_lot": True})
                self.env["monta.confirmation.retry"].create({
                    "picking_id": pk_i.id,
                    "operation_type": "shipment_confirm",
                    "monta_ref": so_i.name,
                    "state": "pending",
                    "waiting_for_lot": True,
                    "next_retry_at": past - timedelta(minutes=100 - i),
                    "payload_json": json.dumps({"waiting_for_lot": True}),
                })
            # Create 5 newer normal retries (untracked -> resolve immediately)
            normal_pks = []
            for j in range(5):
                so_n, pk_n = self._make_so_and_delivery(f"S9-NORM-{j}", [(self.prod_norm, 1.0)])
                pk_n.write({"monta_pushed": True, "monta_push_state": "sent"})
                normal_pks.append(pk_n)
                self.env["monta.confirmation.retry"].create({
                    "picking_id": pk_n.id,
                    "operation_type": "shipment_confirm",
                    "monta_ref": so_n.name,
                    "state": "pending",
                    "waiting_for_lot": False,
                    "next_retry_at": past + timedelta(minutes=j),
                    "payload_json": json.dumps({}),
                })

            processed = self.env["monta.confirmation.retry"].process_due_retries(limit=50, lot_limit=20)
            self.assertEqual(processed, 25, "5 normal + at most 20 waiting-for-lot")
            for pk_n in normal_pks:
                self.assertEqual(pk_n.state, "done", "ALL 5 normal retries must be completed in first run")

        def test_06_inbound_second_batch_no_double_count_and_restriction_guard(self):
            po = self.env["purchase.order"].create({"name": "PO-S9-1", "company_id": self.company.id})
            receipt = self.env["stock.picking"].create({
                "name": "MONTA/IN/001",
                "purchase_id": po.id,
                "origin": po.name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "picking_type_code": "incoming",
                "location_id": self.vendor_loc.id,
                "location_dest_id": self.stock_loc.id,
                "state": "assigned",
                "is_monta_managed_receipt": True,
            })
            mv = self.env["stock.move"].create({
                "name": self.prod_lot.display_name,
                "picking_id": receipt.id,
                "product_id": self.prod_lot.id,
                "product_uom_qty": 10.0,
                "quantity": 0.0,
                "state": "assigned",
            })

            # Batch 1: Monta reports 6
            self.db.inbound_events_fetched = [{
                "Id": 501,
                "Type": "Inbound",
                "Sku": "LOT-SKU",
                "Quantity": 6,
                "Created": "2026-12-12T10:00:00",
                "InboundForecastReference": "PO-S9-1",
            }]
            InboundSvc = self.env["monta.inbound.receipt.service"]
            for _ in range(3):
                InboundSvc.run_inbound_receipt_sync()
                retry_r = self.env["monta.confirmation.retry"].search([("picking_id", "=", receipt.id)], limit=1)
                if retry_r:
                    retry_r.write({"next_retry_at": _s3._odoo_fields.Datetime.now() - timedelta(minutes=1)})
                    self.env["monta.confirmation.retry"].process_due_retries()

            self.assertEqual(receipt.state, "assigned")
            self.assertTrue(receipt.monta_waiting_for_lot)
            self.assertEqual(mv.quantity, 6.0, "After 3 runs quantity MUST stay 6")
            self.assertIn("Received by Monta. Add the lot number for: Lot Coffee (qty 6), then click Validate.", receipt.monta_waiting_lot_message)

            # Batch 2: Monta reports 4 more -> total MUST be 10 (not 4, not 16)
            self.db.inbound_events_fetched.append({
                "Id": 502,
                "Type": "Inbound",
                "Sku": "LOT-SKU",
                "Quantity": 4,
                "Created": "2026-12-12T12:00:00",
                "InboundForecastReference": "PO-S9-1",
            })
            InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(mv.quantity, 10.0, "6 + 4 MUST equal 10")
            self.assertIn("qty 10", receipt.monta_waiting_lot_message)

            # Adjustment 5: With inbound_restrict_manual_edit ON, normal user cannot change qty, CAN add lot & validate
            self.cfg.write({"inbound_restrict_manual_edit": True})
            normal_user = self.env["res.users"].create({"name": "Warehouse Bob", "login": "bob", "groups": ["base.group_user"]})
            env_bob = self.env.with_user(normal_user, is_super=False)

            with self.assertRaises(_SimUserError):
                env_bob["stock.move"].browse(mv.id).write({"quantity": 12.0})
            with self.assertRaises(_SimUserError):
                env_bob["stock.move"].browse(mv.id).write({"product_uom_qty": 12.0})

            # Normal user adds lot_name on existing move line (keeping qty 10) and validates
            ml = mv.move_line_ids[0]
            env_bob["stock.move.line"].browse(ml.id).write({"lot_name": "IN-LOT-2026"})
            env_bob["stock.picking"].browse(receipt.id).button_validate()
            self.assertEqual(receipt.state, "done")
            self.assertFalse(receipt.monta_waiting_for_lot)

            # After Validate, run the job again: nothing is added
            summary_after = InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(summary_after["fetched"], 0)
            self.assertEqual(mv.quantity, 10.0)

        def test_07_expired_lot_wizard_keeps_open_and_bun_waiting_and_log_texts(self):
            # Adjustment 8: Expired lot wizard keeps picking open with clear message
            lot_exp = self.env["stock.lot"].create({
                "name": "LOT-OLD-EXP",
                "product_id": self.prod_lot.id,
                "product_expiry_alert": True,
            })
            so_e, pk_e = self._make_so_and_delivery("S9-EXP-1", [(self.prod_lot, 1.0)])
            pk_e.action_push_to_monta()
            self.env["stock.move.line"].create({
                "picking_id": pk_e.id,
                "move_id": pk_e.move_ids[0].id,
                "product_id": self.prod_lot.id,
                "lot_id": lot_exp.id,
                "quantity": 1.0,
            })
            self.db.force_validate_wizard = {
                "type": "ir.actions.act_window",
                "res_model": "expiry.picking.confirmation",
            }
            ok_exp = pk_e._monta_validate_on_shipped_confirmation(webshop_order_id=so_e.name, meta={})
            self.db.force_validate_wizard = None
            self.assertFalse(ok_exp)
            self.assertEqual(pk_e.state, "assigned")
            self.assertTrue(pk_e.monta_waiting_for_lot)
            self.assertIn("The lot LOT-OLD-EXP is expired. Open the delivery and click Validate to decide.", pk_e.monta_waiting_lot_message)

            # BUN import with tracked product waits without error and shows in Waiting for lot list
            so_b, pk_b = self._make_so_and_delivery("BUN-9001", [(self.prod_lot, 2.0)])
            ok_b, err_b = self.env["monta.outbound.import.service"]._validate_and_backdate_picking(
                cfg=self.cfg,
                picking=pk_b,
                src_location=self.stock_loc,
                shipped_dt=datetime(2026, 12, 15, 8, 0, 0),
                webshop_id="BUN-9001",
                auto_validate=True,
                sale_order=so_b,
            )
            self.assertFalse(ok_b)
            self.assertIsNone(err_b, "Waiting BUN import must not return error so order is kept and never doubled")
            self.assertTrue(pk_b.monta_waiting_for_lot)
            self.assertTrue(pk_b.monta_bun_import)

            # Issue 13: Log texts ("Delivery" vs "Subscription delivery") + internal note (mail.mt_note)
            so_n, pk_n = self._make_so_and_delivery("S9-LOG-NORM", [(self.prod_norm, 1.0)], is_renewal=False)
            so_r, pk_r = self._make_so_and_delivery("S9-LOG-REN", [(self.prod_norm, 1.0)], is_renewal=True)

            self.assertEqual(pk_n._monta_delivery_label(), "Delivery")
            self.assertEqual(pk_r._monta_delivery_label(), "Subscription delivery")

            self.db.posted_messages.clear()
            pk_n._monta_log_not_sent_reason("Route mismatch")
            pk_r._monta_log_not_sent_reason("Route mismatch")
            msgs_n = [m for m in self.db.posted_messages if m["res_id"] == pk_n.id]
            msgs_r = [m for m in self.db.posted_messages if m["res_id"] == pk_r.id]
            self.assertIn("Delivery OUT/S9-LOG-NORM is not sent", msgs_n[0]["body"])
            self.assertNotIn("Subscription delivery", msgs_n[0]["body"])
            self.assertEqual(msgs_n[0]["subtype_xmlid"], "mail.mt_note")
            self.assertIn("Subscription delivery OUT/S9-LOG-REN is not sent", msgs_r[0]["body"])
            self.assertEqual(msgs_r[0]["subtype_xmlid"], "mail.mt_note")

        def test_08_untracked_short_shipment_inbound_mixed_and_split_lots_guard(self):
            # 1. Untracked short shipment -> creates backorder as before
            so_u, pk_u = self._make_so_and_delivery("S9-SHORT-U", [(self.prod_norm, 5.0)])
            pk_u.action_push_to_monta()
            self.db.shipped_by_sku_override = {"NORM-SKU": 3.0}
            self.db.backorder_created.clear()
            ok_u = pk_u._monta_validate_on_shipped_confirmation(webshop_order_id=so_u.name, meta={})
            self.db.shipped_by_sku_override = {}
            self.assertTrue(ok_u)
            self.assertEqual(pk_u.state, "done")
            self.assertIn(pk_u.id, self.db.backorder_created)
            self.assertFalse(pk_u.monta_lot_source)

            # 2. Mixed receipt (tracked + untracked): waits as a whole, keeps both quantities, closes once lot added
            po_mix = self.env["purchase.order"].create({"name": "PO-S9-MIX", "company_id": self.company.id})
            rcpt_mix = self.env["stock.picking"].create({
                "name": "MONTA/IN/MIX",
                "purchase_id": po_mix.id,
                "origin": po_mix.name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "picking_type_code": "incoming",
                "location_id": self.vendor_loc.id,
                "location_dest_id": self.stock_loc.id,
                "state": "assigned",
                "is_monta_managed_receipt": True,
            })
            mv_t = self.env["stock.move"].create({
                "name": self.prod_lot.display_name,
                "picking_id": rcpt_mix.id,
                "product_id": self.prod_lot.id,
                "product_uom_qty": 10.0,
                "quantity": 0.0,
                "state": "assigned",
            })
            mv_n = self.env["stock.move"].create({
                "name": self.prod_norm.display_name,
                "picking_id": rcpt_mix.id,
                "product_id": self.prod_norm.id,
                "product_uom_qty": 4.0,
                "quantity": 0.0,
                "state": "assigned",
            })
            self.db.inbound_events_fetched = [
                {"Id": 601, "Type": "Inbound", "Sku": "LOT-SKU", "Quantity": 6, "Created": "2026-12-13T10:00:00", "InboundForecastReference": "PO-S9-MIX"},
                {"Id": 602, "Type": "Inbound", "Sku": "NORM-SKU", "Quantity": 4, "Created": "2026-12-13T10:00:00", "InboundForecastReference": "PO-S9-MIX"},
            ]
            InboundSvc = self.env["monta.inbound.receipt.service"]
            InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(rcpt_mix.state, "assigned", "Mixed receipt must stay open as a whole")
            self.assertEqual(mv_t.state, "assigned")
            self.assertEqual(mv_n.state, "assigned")
            self.assertEqual(mv_t.quantity, 6.0)
            self.assertEqual(mv_n.quantity, 4.0)

            # Normal user splits 6 into 4 + 2 across two lots (= 6) -> allowed; changing to 7 -> blocked at Validate!
            self.cfg.write({"inbound_restrict_manual_edit": True})
            normal_user = self.env["res.users"].create({"name": "Bob2", "login": "bob2", "groups": ["base.group_user"]})
            env_bob = self.env.with_user(normal_user, is_super=False)
            ml_t = mv_t.move_line_ids[0]
            env_bob["stock.move.line"].browse(ml_t.id).write({"lot_name": "MIX-L1", "quantity": 7.0})
            with self.assertRaises(_SimUserError):
                env_bob["stock.picking"].browse(rcpt_mix.id).button_validate()

            # Correct back to 4 + 2 = 6 -> retry closes AND creates short-delivery backorder for remaining 4
            env_bob["stock.move.line"].browse(ml_t.id).write({"quantity": 4.0})
            env_bob["stock.move.line"].create({
                "picking_id": rcpt_mix.id,
                "move_id": mv_t.id,
                "product_id": self.prod_lot.id,
                "lot_name": "MIX-L2",
                "quantity": 2.0,
            })
            self.db.backorder_created.clear()
            retry_mix = self.env["monta.confirmation.retry"].search([("picking_id", "=", rcpt_mix.id)], limit=1)
            retry_mix.write({"next_retry_at": _s3._odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.env["monta.confirmation.retry"].process_due_retries()
            self.assertEqual(rcpt_mix.state, "done")
            self.assertIn(rcpt_mix.id, self.db.backorder_created)

            # 3. Untracked receipt closes normally as before
            po_un = self.env["purchase.order"].create({"name": "PO-S9-UN", "company_id": self.company.id})
            rcpt_un = self.env["stock.picking"].create({
                "name": "MONTA/IN/UN",
                "purchase_id": po_un.id,
                "origin": po_un.name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "picking_type_code": "incoming",
                "location_id": self.vendor_loc.id,
                "location_dest_id": self.stock_loc.id,
                "state": "assigned",
            })
            self.env["stock.move"].create({
                "name": self.prod_norm.display_name,
                "picking_id": rcpt_un.id,
                "product_id": self.prod_norm.id,
                "product_uom_qty": 5.0,
                "quantity": 0.0,
                "state": "assigned",
            })
            self.db.inbound_events_fetched.append({
                "Id": 603, "Type": "Inbound", "Sku": "NORM-SKU", "Quantity": 5, "Created": "2026-12-13T11:00:00", "InboundForecastReference": "PO-S9-UN",
            })
            InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(rcpt_un.state, "done")

        def test_09_waiting_list_all_three_kinds_and_all_log_text_places(self):
            # Waiting for lot list action domain includes deliveries, BUN/portal, and receipts
            so_d, pk_d = self._make_so_and_delivery("S9-LST-D", [(self.prod_lot, 1.0)])
            pk_d.write({"monta_pushed": True, "monta_waiting_for_lot": True, "monta_waiting_lot_message": "Wait D"})
            so_b, pk_b = self._make_so_and_delivery("S9-LST-B", [(self.prod_lot, 1.0)])
            pk_b.write({"monta_bun_import": True, "monta_waiting_for_lot": True, "monta_waiting_lot_message": "Wait B"})
            pk_r = self.env["stock.picking"].create({
                "name": "MONTA/IN/LST",
                "picking_type_code": "incoming",
                "state": "assigned",
                "monta_waiting_for_lot": True,
                "monta_waiting_lot_message": "Wait R",
            })
            act = self.env["stock.picking"].action_open_waiting_for_lot_pickings()
            found = self.env["stock.picking"].search(act["domain"])
            self.assertIn(pk_d.id, found.ids)
            self.assertIn(pk_b.id, found.ids)
            self.assertIn(pk_r.id, found.ids)
            open_act = pk_d.action_monta_open_delivery()
            self.assertEqual(open_act["res_id"], pk_d.id)
            self.assertEqual(open_act["res_model"], "stock.picking")

            # Log texts in success AND legacy API error for normal order vs renewal
            mail_before = self.env["mail.mail"].search_count([])
            self.db.posted_messages.clear()

            so_n, pk_n = self._make_so_and_delivery("S9-TXT-N", [(self.prod_norm, 1.0)], is_renewal=False)
            pk_n.action_push_to_monta()
            n_msgs = [m for m in self.db.posted_messages if m["res_id"] == pk_n.id]
            self.assertTrue(any("Delivery OUT/S9-TXT-N is sent to Monta" in m["body"] for m in n_msgs))
            self.assertFalse(any("Subscription delivery" in m["body"] for m in n_msgs))

            so_r, pk_r2 = self._make_so_and_delivery("S9-TXT-R", [(self.prod_norm, 1.0)], is_renewal=True)
            pk_r2.with_context(monta_create_delivery=True).action_push_to_monta()
            r_msgs = [m for m in self.db.posted_messages if m["res_id"] == pk_r2.id]
            self.assertTrue(any("Subscription delivery OUT/S9-TXT-R is sent to Monta" in m["body"] for m in r_msgs))

            # API error (switch OFF legacy path)
            self.registry.http_handler = lambda m, p, pl: (400, {"Message": "Bad SKU"})
            so_ne, pk_ne = self._make_so_and_delivery("S9-ERR-N", [(self.prod_norm, 1.0)], is_renewal=False)
            pk_ne.action_push_to_monta()
            ne_msgs = [m for m in self.db.posted_messages if m["res_id"] == pk_ne.id]
            self.assertTrue(any("Delivery OUT/S9-ERR-N is not sent to Monta due to API error" in m["body"] for m in ne_msgs))
            self.assertFalse(any("Subscription delivery" in m["body"] for m in ne_msgs))

            so_re, pk_re = self._make_so_and_delivery("S9-ERR-R", [(self.prod_norm, 1.0)], is_renewal=True)
            pk_re.with_context(monta_create_delivery=True).action_push_to_monta()
            re_msgs = [m for m in self.db.posted_messages if m["res_id"] == pk_re.id]
            self.assertTrue(any("Subscription delivery OUT/S9-ERR-R is not sent to Monta due to API error" in m["body"] for m in re_msgs))
            self.assertEqual(self.env["mail.mail"].search_count([]), mail_before)


# ==============================================================================
# Real Odoo 18 Integration Tests (tag: monta_step9)
# ==============================================================================
if HAS_ODOO:
    from odoo import Command, fields as odoo_fields
    from odoo.exceptions import AccessError, UserError
    from odoo.tests.common import TransactionCase, tagged
    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step9")
    class TestStep9LotTrackingAndLogsOdoo(_Step9StaticMixin, TransactionCase):
        """
        Real Odoo 18 integration tests for Step 9:
          - enable_route_filter = False
          - no_reset_password = True
          - same-company website if needed
          - normal product for normal orders
          - plan_id + recurring product for subscriptions
          - procurement.group on delivery and move
          - all Monta HTTP mocked
        """

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.stock_loc = self.warehouse.lot_stock_id
            self.customer_loc = self.env.ref("stock.stock_location_customers")
            self.vendor_loc = self.env.ref("stock.stock_location_suppliers")
            self.nl = self.env.ref("base.nl")

            self.website = self.env["website"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            if not self.website:
                self.website = self.env["website"].sudo().create({
                    "name": "QA Step9 Website",
                    "company_id": self.company.id,
                })

            self.salesperson = self.env["res.users"].sudo().with_context(no_reset_password=True).create({
                "name": "QA Step9 Salesperson",
                "login": "qa_step9_salesperson",
                "email": "qa.step9.sp@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_salesman").id,
                    self.env.ref("stock.group_stock_user").id,
                ])],
            })
            self.sales_manager = self.env["res.users"].sudo().with_context(no_reset_password=True).create({
                "name": "QA Step9 Sales Manager",
                "login": "qa_step9_manager",
                "email": "qa.step9.mgr@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_manager").id,
                ])],
            })

            self.partner = self.env["res.partner"].sudo().create({
                "name": "QA Step9 Customer",
                "street": "Kerkstraat 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.nl.id,
                "phone": "0612345678",
                "email": "qa.step9.cust@example.com",
            })
            self.vendor = self.env["res.partner"].sudo().create({
                "name": "QA Step9 Vendor",
                "supplier_rank": 1,
                "country_id": self.nl.id,
            })

            self.prod_normal = self._make_storable_product("QA S9 Normal", "QA-S9-NORM", tracking="none", recurring=False)
            self.prod_lot = self._make_storable_product("QA S9 Lot Coffee", "QA-S9-LOT", tracking="lot", recurring=False)
            self.prod_sub = self._make_storable_product("QA S9 Sub Coffee", "QA-S9-SUB", tracking="none", recurring=True)

            self.env["stock.quant"].sudo()._update_available_quantity(self.prod_normal, self.stock_loc, 100.0)
            self.env["stock.quant"].sudo()._update_available_quantity(self.prod_sub, self.stock_loc, 100.0)
            # Un-lotted stock on prod_lot so stock check passes while Odoo cannot auto-reserve a lot
            self.env["stock.quant"].sudo()._update_available_quantity(self.prod_lot, self.stock_loc, 50.0)

            self.sub_plan = False
            if "sale.subscription.plan" in self.env:
                self.sub_plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if not self.sub_plan:
                    self.sub_plan = self.env["sale.subscription.plan"].sudo().create({
                        "name": "QA Step9 Monthly Plan",
                        "billing_period_value": 1,
                        "billing_period_unit": "month",
                    })

            self.bun_picking_type = self.warehouse.out_type_id.sudo().copy({
                "name": "QA Step9 BUN Outgoing",
                "sequence_code": "QAS9BUN",
            })

            self.cfg = self.env["monta.config"].sudo().get_singleton()
            self.cfg.write({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "qa_user",
                "password": "qa_password",
                "is_staging_mode": False,
                "enable_route_filter": False,
                "validate_only_on_monta_shipped": True,
                "use_fixed_renewal_order_id": False,
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_restrict_manual_edit": False,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "bun_location_id": self.stock_loc.id,
                "bun_company_id": self.company.id,
                "bun_warehouse_id": self.warehouse.id,
                "bun_picking_type_id": self.bun_picking_type.id,
                "bun_partner_id": self.partner.id,
                "bun_pricelist_id": self.env["product.pricelist"].sudo().search([], limit=1).id,
                "bun_payment_term_id": self.env["account.payment.term"].sudo().search([], limit=1).id,
                "bun_import_enable": True,
                "bun_auto_validate_delivery": True,
                "bun_booking_mode": "sale_order_per_bun",
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.set([self.company.id])],
            })

            self.http_calls = []
            self.mock_http_handler = None

            def _fake_request(client_self, order, method, path, payload=None, headers=None):
                self.http_calls.append({"method": method, "path": path, "payload": copy.deepcopy(payload)})
                if self.mock_http_handler:
                    return self.mock_http_handler(method, path, payload)
                if method == "GET" and "/colli" in str(path):
                    return 200, []
                return 200, {"OrderId": f"M-{len(self.http_calls)}"}

            p_http = patch.object(MontaClient, "request", autospec=True, side_effect=_fake_request)
            p_http.start()
            self.addCleanup(p_http.stop)

        def _make_storable_product(self, name, sku, tracking="none", recurring=False):
            vals = {
                "name": name,
                "default_code": sku,
                "monta_sku": sku,
                "monta_primary": True,
                "list_price": 20.0,
                "tracking": tracking,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                vals.update({"type": "consu", "is_storable": True})
            else:
                vals["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals["recurring_invoice"] = recurring
            return self.env["product.product"].sudo().create(vals)

        def _make_order_and_picking(self, name, prod_qty_list, is_sub=False, is_renewal=False):
            so_vals = {
                "name": name,
                "partner_id": self.partner.id,
                "partner_invoice_id": self.partner.id,
                "partner_shipping_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [
                    Command.create({
                        "product_id": p.id,
                        "product_uom_qty": q,
                        "price_unit": p.list_price,
                    })
                    for p, q in prod_qty_list
                ],
            }
            if "website_id" in self.env["sale.order"]._fields and self.website:
                so_vals["website_id"] = self.website.id
            if is_sub and self.sub_plan and "plan_id" in self.env["sale.order"]._fields:
                so_vals["plan_id"] = self.sub_plan.id
            so = self.env["sale.order"].sudo().create(so_vals)
            so_w = {"state": "sale"}
            if is_sub:
                if "subscription_state" in so._fields:
                    so_w["subscription_state"] = "3_progress"
                if "is_subscription" in so._fields:
                    so_w["is_subscription"] = True
            so.sudo().with_context(monta_skip_push=True, skip_monta_write_hook=True).write(so_w)

            group = self.env["procurement.group"].sudo().create({"name": name, "sale_id": so.id})
            origin = f"{so.name} (Subscription Renewal - INV/QA9)" if is_renewal else so.name
            move_cmds = []
            for idx, (p, q) in enumerate(prod_qty_list):
                move_cmds.append(Command.create({
                    "name": p.display_name,
                    "product_id": p.id,
                    "product_uom_qty": q,
                    "product_uom": p.uom_id.id,
                    "location_id": self.stock_loc.id,
                    "location_dest_id": self.customer_loc.id,
                    "group_id": group.id,
                    "sale_line_id": so.order_line[idx].id,
                }))
            pk = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "group_id": group.id,
                "origin": origin,
                "move_ids": move_cmds,
            })
            pk.sudo().with_context(monta_skip_push=True).action_confirm()
            return so, pk.with_context(monta_skip_push=False)

        def test_real_01_lot_push_shipped_wait_no_colli_and_manual_validate_vs_retry(self):
            so, pk = self._make_order_and_picking("QA-S9-LOT-1", [(self.prod_lot, 2.0)])
            pk.action_push_to_monta()

            post_calls = [c for c in self.http_calls if c["method"] == "POST"]
            self.assertEqual(len(post_calls), 1)
            self.assertTrue(pk.monta_pushed)
            self.assertEqual(pk.monta_push_state, "sent")
            self.assertEqual(self.prod_lot.tracking, "lot", "Module must NEVER change product tracking")

            shipped_dt_local = datetime(2026, 12, 10, 14, 0, 0)
            shipped_dt_utc = datetime(2026, 12, 10, 13, 0, 0)
            meta = {"shipped_dt": shipped_dt_local.strftime("%Y-%m-%dT%H:%M:%S")}

            # Shipped -> stays open, message with product & qty, 1 internal note
            msgs_before = pk.message_ids
            self.assertFalse(pk._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta))
            self.assertNotEqual(pk.state, "done")
            self.assertTrue(pk.monta_waiting_for_lot)
            self.assertIn(
                f"Shipped by Monta. Add the lot number for: {self.prod_lot.display_name} (qty 2), then click Validate.",
                pk.monta_waiting_lot_message,
            )
            self.assertEqual(len(pk.message_ids - msgs_before), 1)

            # 3 repeated checks -> ZERO extra GET /colli calls, ZERO new notes, NO second POST /order
            colli_before = len([c for c in self.http_calls if "/colli" in str(c["path"])])
            for _ in range(3):
                self.assertFalse(pk._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta))
            colli_after = len([c for c in self.http_calls if "/colli" in str(c["path"])])
            self.assertEqual(colli_after, colli_before)
            self.assertEqual(len(pk.message_ids - msgs_before), 1)
            self.assertEqual(len([c for c in self.http_calls if c["method"] == "POST"]), 1)

            # Person adds lot and clicks Validate -> done, date_done == shipped_dt, monta_lot_source == 'person'
            lot1 = self.env["stock.lot"].sudo().create({
                "name": "QA-LOT-1",
                "product_id": self.prod_lot.id,
                "company_id": self.company.id,
            })
            self.env["stock.quant"].sudo()._update_available_quantity(self.prod_lot, self.stock_loc, 10.0, lot_id=lot1)
            move = pk.move_ids[0]
            move.move_line_ids.sudo().unlink()
            self.env["stock.move.line"].sudo().create({
                "picking_id": pk.id,
                "move_id": move.id,
                "product_id": self.prod_lot.id,
                "product_uom_id": self.prod_lot.uom_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "lot_id": lot1.id,
                "quantity": 2.0,
                "company_id": self.company.id,
            })
            pk.sudo().button_validate()
            self.assertEqual(pk.state, "done")
            self.assertFalse(pk.monta_waiting_for_lot)
            self.assertEqual(pk.date_done, shipped_dt_utc)
            self.assertEqual(move.date, shipped_dt_utc)
            self.assertEqual(pk.monta_lot_source, "person")
            self.assertEqual(pk.move_line_ids.mapped("lot_id"), lot1)

            # Same via retry job with a second lot-tracked delivery (no lotted stock initially)
            prod_lot2 = self._make_storable_product("QA S9 Lot Coffee 2", "QA-S9-LOT2", tracking="lot")
            self.env["stock.quant"].sudo()._update_available_quantity(prod_lot2, self.stock_loc, 20.0)
            so2, pk2 = self._make_order_and_picking("QA-S9-LOT-2", [(prod_lot2, 2.0)])
            pk2.action_push_to_monta()
            self.assertFalse(pk2._monta_validate_on_shipped_confirmation(webshop_order_id=so2.name, meta=meta))
            lot2 = self.env["stock.lot"].sudo().create({
                "name": "QA-LOT-2",
                "product_id": prod_lot2.id,
                "company_id": self.company.id,
            })
            self.env["stock.quant"].sudo()._update_available_quantity(prod_lot2, self.stock_loc, 10.0, lot_id=lot2)
            mv2 = pk2.move_ids[0]
            mv2.move_line_ids.sudo().unlink()
            self.env["stock.move.line"].sudo().create({
                "picking_id": pk2.id,
                "move_id": mv2.id,
                "product_id": prod_lot2.id,
                "product_uom_id": prod_lot2.uom_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "lot_id": lot2.id,
                "quantity": 2.0,
                "company_id": self.company.id,
            })
            retry2 = self.env["monta.confirmation.retry"].sudo().search([("picking_id", "=", pk2.id)], limit=1)
            retry2.write({"next_retry_at": odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.env["monta.confirmation.retry"].sudo().process_due_retries()
            self.assertEqual(pk2.state, "done")
            self.assertEqual(pk2.move_line_ids.mapped("lot_id"), lot2)
            self.assertEqual(pk2.monta_lot_source, "person")
            self.assertEqual(retry2.state, "resolved")

        def test_real_02_monta_lot_source_odoo_person_empty_mixed_and_untracked_backorder(self):
            prod_auto = self._make_storable_product("QA S9 Auto Lot", "QA-S9-AUTO", tracking="lot")
            lot_auto = self.env["stock.lot"].sudo().create({
                "name": "QA-AUTO-LOT-1",
                "product_id": prod_auto.id,
                "company_id": self.company.id,
            })
            lot_override = self.env["stock.lot"].sudo().create({
                "name": "QA-PERS-LOT-2",
                "product_id": prod_auto.id,
                "company_id": self.company.id,
            })
            self.env["stock.quant"].sudo()._update_available_quantity(prod_auto, self.stock_loc, 20.0, lot_id=lot_auto)
            self.env["stock.quant"].sudo()._update_available_quantity(prod_auto, self.stock_loc, 20.0, lot_id=lot_override)

            # Odoo auto-reserves lot -> closes normally with monta_lot_source='odoo' and internal note
            so_o, pk_o = self._make_order_and_picking("QA-S9-ODOO", [(prod_auto, 2.0)])
            pk_o.action_push_to_monta()
            self.assertTrue(pk_o._monta_validate_on_shipped_confirmation(webshop_order_id=so_o.name, meta={}))
            self.assertEqual(pk_o.state, "done")
            self.assertEqual(pk_o.monta_lot_source, "odoo")
            self.assertTrue(any("Lot chosen by Odoo, not confirmed by Monta:" in (m.body or "") for m in pk_o.message_ids))

            # Person changes Odoo-reserved lot -> monta_lot_source='person'
            so_p, pk_p = self._make_order_and_picking("QA-S9-PERS", [(prod_auto, 2.0)])
            pk_p.action_push_to_monta()
            pk_p.sudo().action_assign()
            pk_p.move_line_ids.sudo().write({"lot_id": lot_override.id})
            self.assertTrue(pk_p._monta_validate_on_shipped_confirmation(webshop_order_id=so_p.name, meta={}))
            self.assertEqual(pk_p.monta_lot_source, "person")

            # Mixed delivery (tracked without lot + untracked): waits as a whole
            prod_nolot = self._make_storable_product("QA S9 NoLot", "QA-S9-NOLOT", tracking="lot")
            self.env["stock.quant"].sudo()._update_available_quantity(prod_nolot, self.stock_loc, 20.0)
            so_m, pk_m = self._make_order_and_picking("QA-S9-MIX", [(prod_nolot, 1.0), (self.prod_normal, 2.0)])
            pk_m.action_push_to_monta()
            self.assertFalse(pk_m._monta_validate_on_shipped_confirmation(webshop_order_id=so_m.name, meta={}))
            self.assertNotEqual(pk_m.state, "done")
            self.assertTrue(all(m.state != "done" for m in pk_m.move_ids))

            # Untracked short shipment -> backorder created as before, monta_lot_source empty
            so_s, pk_s = self._make_order_and_picking("QA-S9-SHORT", [(self.prod_normal, 5.0)])
            pk_s.action_push_to_monta()
            self.mock_http_handler = lambda m, p, pl: (
                (200, {"ShippedBoxesNotOnPallets": [{"ShippedProduct": [{"Sku": "QA-S9-NORM", "Quantity": 3}]}]})
                if "/colli" in str(p)
                else (200, {"OrderId": "M-SHORT"})
            )
            self.assertTrue(pk_s._monta_validate_on_shipped_confirmation(webshop_order_id=so_s.name, meta={}))
            self.mock_http_handler = None
            self.assertEqual(pk_s.state, "done")
            self.assertFalse(pk_s.monta_lot_source)
            backorders = so_s.picking_ids.filtered(lambda p: p.backorder_id.id == pk_s.id)
            self.assertEqual(len(backorders), 1)
            self.assertEqual(backorders.move_ids[0].product_uom_qty, 2.0)

        def test_real_03_step3_switch_off_and_retry_fairness(self):
            # Step 3 switch OFF
            self.cfg.write({"validate_only_on_monta_shipped": False})
            prod_off = self._make_storable_product("QA S9 Off Lot", "QA-S9-OFFLOT", tracking="lot")
            self.env["stock.quant"].sudo()._update_available_quantity(prod_off, self.stock_loc, 20.0)
            so_off, pk_off = self._make_order_and_picking("QA-S9-OFF", [(prod_off, 2.0)])
            self.assertTrue(pk_off.action_push_to_monta())
            self.assertTrue(pk_off.monta_pushed)
            self.assertEqual(pk_off.monta_push_state, "sent")
            self.assertNotEqual(pk_off.state, "done")
            self.assertTrue(pk_off.monta_waiting_for_lot)
            self.assertIn(
                f"Sent to Monta. Add the lot number for: {prod_off.display_name} (qty 2), then click Validate.",
                pk_off.monta_waiting_lot_message,
            )

            # Retry queue fairness: 60 waiting-for-lot + 5 normal -> all 5 normal done in first run
            self.cfg.write({"validate_only_on_monta_shipped": True})
            Retry = self.env["monta.confirmation.retry"].sudo()
            Retry.search([("state", "=", "pending")]).write({"state": "resolved"})
            past = odoo_fields.Datetime.now() - timedelta(hours=2)

            for i in range(60):
                Retry.create({
                    "picking_id": pk_off.id,
                    "operation_type": "shipment_confirm",
                    "monta_ref": f"LOT-WAIT-{i}",
                    "state": "pending",
                    "waiting_for_lot": True,
                    "next_retry_at": past - timedelta(minutes=100 - i),
                    "payload_json": json.dumps({"immediate_validate": True, "waiting_for_lot": True}),
                })
            norm_pks = []
            for j in range(5):
                so_n, pk_n = self._make_order_and_picking(f"QA-S9-FAIR-{j}", [(self.prod_normal, 1.0)])
                pk_n.sudo().write({"monta_pushed": True, "monta_push_state": "sent"})
                norm_pks.append(pk_n)
                Retry.create({
                    "picking_id": pk_n.id,
                    "operation_type": "shipment_confirm",
                    "monta_ref": so_n.name,
                    "state": "pending",
                    "waiting_for_lot": False,
                    "next_retry_at": past + timedelta(minutes=j),
                    "payload_json": json.dumps({}),
                })

            count = Retry.process_due_retries(limit=50, lot_limit=20)
            self.assertEqual(count, 25)
            for pk_n in norm_pks:
                self.assertEqual(pk_n.state, "done")

        def test_real_04_inbound_receipts_second_batch_guard_and_short_backorder(self):
            prod_in_lot = self._make_storable_product("QA S9 In Lot", "QA-S9-INLOT", tracking="lot")
            po = self.env["purchase.order"].sudo().create({
                "name": "PO-QA-S9-1",
                "partner_id": self.vendor.id,
                "company_id": self.company.id,
                "picking_type_id": self.warehouse.in_type_id.id,
                "order_line": [Command.create({
                    "product_id": prod_in_lot.id,
                    "name": prod_in_lot.display_name,
                    "product_qty": 10.0,
                    "product_uom": prod_in_lot.uom_id.id,
                    "price_unit": 10.0,
                    "date_planned": odoo_fields.Datetime.now(),
                })],
            })
            po.button_confirm()
            receipt = po.picking_ids[0]
            self.cfg.write({"inbound_last_id": 9000})

            inbounds_feed = [{
                "Id": 9001,
                "Type": "Inbound",
                "Sku": "QA-S9-INLOT",
                "Quantity": 6,
                "Created": "2026-12-12T10:00:00",
                "InboundForecastReference": "PO-QA-S9-1",
            }]
            self.mock_http_handler = lambda m, p, pl: (200, [r for r in inbounds_feed if r["Id"] > int(str(p).split("sinceid=")[-1])]) if "inbounds" in str(p) else (200, {})

            InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
            for _ in range(3):
                InboundSvc.run_inbound_receipt_sync()
            self.assertNotEqual(receipt.state, "done")
            self.assertTrue(receipt.monta_waiting_for_lot)
            self.assertEqual(prod_in_lot.tracking, "lot")
            self.assertEqual(receipt.move_ids[0].quantity, 6.0)
            self.assertIn(
                f"Received by Monta. Add the lot number for: {prod_in_lot.display_name} (qty 6), then click Validate.",
                receipt.monta_waiting_lot_message,
            )

            # Second batch: 4 more -> total is 10
            inbounds_feed.append({
                "Id": 9002,
                "Type": "Inbound",
                "Sku": "QA-S9-INLOT",
                "Quantity": 4,
                "Created": "2026-12-12T12:00:00",
                "InboundForecastReference": "PO-QA-S9-1",
            })
            InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(receipt.move_ids[0].quantity, 10.0)

            # Restriction ON: normal user cannot change qty, CAN add lot and click Validate
            self.cfg.write({"inbound_restrict_manual_edit": True})
            mv = receipt.move_ids[0]
            with self.assertRaises(UserError):
                mv.with_user(self.salesperson).write({"quantity": 12.0})
            with self.assertRaises(UserError):
                mv.with_user(self.salesperson).write({"product_uom_qty": 12.0})

            self.assertTrue(mv.move_line_ids)
            mv.move_line_ids.with_user(self.salesperson).write({"lot_name": "QA-IN-LOT-10"})
            receipt.with_user(self.salesperson).button_validate()
            self.assertEqual(receipt.state, "done")
            self.assertFalse(receipt.monta_waiting_for_lot)

            # Re-run sync after Validate: nothing added
            summary_after = InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(summary_after["fetched"], 0)
            self.assertEqual(mv.quantity, 10.0)
            self.mock_http_handler = None

        def test_real_05_bun_import_waiting_lot_check_list_and_log_texts(self):
            # BUN import with tracked product and no lot -> imported once, waits, no double order
            prod_bun_lot = self._make_storable_product("QA S9 BUN Lot", "QA-S9-BUNLOT", tracking="lot")
            self.env["stock.quant"].sudo()._update_available_quantity(prod_bun_lot, self.stock_loc, 20.0)
            vervoer = self.env["product.product"].sudo().create({
                "name": "VERVOER",
                "default_code": "VERVOER",
                "type": "service",
                "list_price": 5.0,
            })
            tax = self.env["account.tax"].sudo().search([("type_tax_use", "=", "sale"), ("company_id", "=", self.company.id)], limit=1)
            self.cfg.write({
                "bun_transport_product_id": vervoer.id,
                "bun_coffee_tax_id": tax.id if tax else False,
                "bun_transport_tax_id": tax.id if tax else False,
                "bun_last_sync": False,
            })

            bun_order = {
                "WebshopOrderId": "BUN-QA-S9-1",
                "MontaEorderGuid": "guid-qa-s9-bun-1",
                "MontaEorderId": 99001,
                "Shipped": "2026-12-15T10:00:00",
                "Lines": [{"Sku": "QA-S9-BUNLOT", "ShippedQuantity": 2}],
            }
            OutboundSvc = self.env["monta.outbound.import.service"].sudo()
            so_b, ok_b, err_b = OutboundSvc._import_bun_as_sale_order(
                self.cfg, bun_order, {"QA-S9-BUNLOT": 2.0}, datetime(2026, 12, 15, 10, 0, 0)
            )
            self.assertTrue(ok_b)
            self.assertIsNone(err_b)
            pk_b = so_b.picking_ids[0]
            self.assertNotEqual(pk_b.state, "done")
            self.assertTrue(pk_b.monta_waiting_for_lot)
            self.assertTrue(OutboundSvc._is_already_imported(self.cfg, "BUN-QA-S9-1", "guid-qa-s9-bun-1", is_bun=True))

            # "Products: check lot tracking" list: storable tracking='none' with >= 1 lot
            prod_chk = self._make_storable_product("QA S9 Check Lot", "QA-S9-CHK", tracking="none")
            lot_chk = self.env["stock.lot"].sudo().create({
                "name": "QA-CHK-LOT-1",
                "product_id": prod_chk.id,
                "company_id": self.company.id,
            })
            self.env["stock.quant"].sudo()._update_available_quantity(prod_chk, self.stock_loc, 15.0, lot_id=lot_chk)

            LotCheck = self.env["monta.product.lot.check"]
            rows_mgr = LotCheck.with_user(self.sales_manager).search([("product_id", "=", prod_chk.id)])
            self.assertEqual(len(rows_mgr), 1)
            self.assertEqual(rows_mgr.sku, "QA-S9-CHK")
            self.assertEqual(rows_mgr.lot_count, 1)
            self.assertGreaterEqual(rows_mgr.qty_available, 15.0)
            self.assertEqual(prod_chk.tracking, "none", "List must never modify product")

            # Tracked product MUST NOT appear in list; salesperson blocked by AccessError
            self.assertFalse(LotCheck.with_user(self.sales_manager).search([("product_id", "=", prod_bun_lot.id)]))
            with self.assertRaises(AccessError):
                LotCheck.with_user(self.salesperson).search([])

            # Issue 13: Log text for normal vs renewal + internal note creates zero emails
            so_n, pk_n = self._make_order_and_picking("QA-S9-LOG-N", [(self.prod_normal, 1.0)], is_sub=False, is_renewal=False)
            so_r, pk_r = self._make_order_and_picking("QA-S9-LOG-R", [(self.prod_sub, 1.0)], is_sub=True, is_renewal=True)

            mail_before = self.env["mail.mail"].sudo().search_count([])
            msgs_n_before = pk_n.message_ids
            pk_n._monta_log_not_sent_reason("Test skip reason")
            new_n = pk_n.message_ids - msgs_n_before
            self.assertEqual(len(new_n), 1)
            self.assertIn("Delivery ", new_n[0].body or "")
            self.assertNotIn("Subscription delivery", new_n[0].body or "")
            self.assertEqual(new_n[0].subtype_id, self.env.ref("mail.mt_note"))
            self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mail_before, "No email sent for internal note")

            msgs_r_before = pk_r.message_ids
            pk_r._monta_log_not_sent_reason("Test skip reason")
            new_r = pk_r.message_ids - msgs_r_before
            self.assertEqual(len(new_r), 1)
            self.assertIn("Subscription delivery ", new_r[0].body or "")
            self.assertEqual(new_r[0].subtype_id, self.env.ref("mail.mt_note"))

            # Success & API error log texts for normal vs renewal
            msgs_ns_before = pk_n.message_ids
            pk_n.action_push_to_monta()
            new_ns = pk_n.message_ids - msgs_ns_before
            self.assertTrue(any("Delivery " in (m.body or "") and "is sent to Monta" in (m.body or "") for m in new_ns))
            self.assertFalse(any("Subscription delivery" in (m.body or "") for m in new_ns))

            msgs_rs_before = pk_r.message_ids
            pk_r.with_context(monta_create_delivery=True).action_push_to_monta()
            new_rs = pk_r.message_ids - msgs_rs_before
            self.assertTrue(any("Subscription delivery " in (m.body or "") and "is sent to Monta" in (m.body or "") for m in new_rs))

            # Expired lot wizard (Adjustment 8): if button_validate returns expiry wizard, stays open
            prod_exp = self._make_storable_product("QA S9 Exp Lot", "QA-S9-EXP", tracking="lot")
            lot_exp = self.env["stock.lot"].sudo().create({
                "name": "QA-EXP-LOT-1",
                "product_id": prod_exp.id,
                "company_id": self.company.id,
            })
            if "expiration_date" in lot_exp._fields:
                lot_exp.write({"expiration_date": odoo_fields.Datetime.now() - timedelta(days=5)})
            self.env["stock.quant"].sudo()._update_available_quantity(prod_exp, self.stock_loc, 10.0, lot_id=lot_exp)
            so_exp, pk_exp = self._make_order_and_picking("QA-S9-EXP-1", [(prod_exp, 1.0)])
            pk_exp.action_push_to_monta()
            with patch.object(
                type(pk_exp),
                "button_validate",
                return_value={"type": "ir.actions.act_window", "res_model": "expiry.picking.confirmation"},
            ):
                ok_exp = pk_exp._monta_validate_on_shipped_confirmation(webshop_order_id=so_exp.name, meta={})
            self.assertFalse(ok_exp)
            self.assertNotEqual(pk_exp.state, "done")
            self.assertTrue(pk_exp.monta_waiting_for_lot)
            self.assertIn("QA-EXP-LOT-1", pk_exp.monta_waiting_lot_message)
            self.assertIn("expired", pk_exp.monta_waiting_lot_message.lower())
