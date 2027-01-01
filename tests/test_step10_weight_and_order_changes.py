# -*- coding: utf-8 -*-
"""
Step 10 (Issue 10) Comprehensive Verification Suite — Weight, Order Changes, Backorders, UoM & Pack Fix
=====================================================================================================

Tests BOTH:
  1. Simulated local unit tests (`python3 -m unittest tests/test_step10_weight_and_order_changes.py`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step10`)

Covers every Step 10 requirement and all 9 adjustments:
  - Order-change detection (sent monta_sent_lines_json vs Monta Order.Lines & /colli):
      * Replaced product (ML250W x1 -> ML1000W x1; ML250W x3 -> ML1000W x1; ML1000W x1 -> ML250W x4)
      * Increased qty (TR1000W-KC x2 -> x4), extra products (+3 SKUs)
      * Ignores IsFlyer and DISC
      * One deduplicated internal note (mail.mt_note), zero customer emails, zero extra API calls
      * Weight diff in kg + "weight unknown" when a product has no weight in Odoo
      * Read-only list "Changed in Monta" (default filter "Still open"; closed leaves default view)
  - Saving monta_sent_lines_json on send AND on "already exists in Monta", never overwritten
  - Old delivery without monta_sent_lines_json: NO "changed" flag, backorder at close still not pushable
  - Pre-ship order-line change -> flag & note; change back -> flag removed, 1 note each, closes normally
  - Option A: changed delivery stays open, NO backorder created
  - Single-line order where all shipped quantities are 0 (ML250W x3 -> ML1000W x1): never closes with
    original quantity, ML250W stock stays untouched
  - Button "Use Monta's products" (Inventory Managers & Monta Admins only):
      * Shows changes + "The sales order stays the same."
      * Happy path: updates moves, closes without backorder, stamps Monta shipped date (UTC),
        SO lines/price/invoices untouched, 1 internal note with actor
      * With lots (waits as Step 9), low stock (waits with clear error), unknown SKU (stops until chosen),
        double SKU (suggests ordered product if same SKU, stops when ambiguous until chosen)
  - Real short-shipment backorder & manual backorder on changed delivery:
      * Marked monta_block_auto_push_backorder=True
      * Blocked from push button, SO "Send to Monta", 5-minute cron, and retry job
      * Sent ONE time via -EXTRA way; manual backorder on normal delivery unchanged
  - Subscription renewal with replaced product: next renewal sent normally
  - Unit of measure (convert_uom_and_check_whole_qty switch default OFF):
      * Kit FDS100 (100 Sachet of FDS600 Box of 600): blocked with clear error + Step 5 ticket
      * Whole conversion (600 Sachet -> 1 Box of 600): sends OrderedQuantity=1
      * Normal order payload identical with switch ON and OFF
  - utils/pack.py: same product on 2 kit lines / diamond kit both expanded; parent-chain cycle stops safely
"""
import copy
import importlib
import json
import os
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from types import SimpleNamespace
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
class _Step10StaticMixin:
    def test_static_01_views_and_security_valid(self):
        for rel in (
            "views/monta_config_views.xml",
            "views/stock_picking_views.xml",
            "views/monta_retry_views.xml",
            "views/monta_use_monta_products_wizard_views.xml",
        ):
            ET.parse(os.path.join(ROOT_DIR, rel))

        with open(os.path.join(ROOT_DIR, "views/monta_config_views.xml"), "r", encoding="utf-8") as fh:
            cfg_xml = fh.read()
        self.assertIn("convert_uom_and_check_whole_qty", cfg_xml)

        with open(os.path.join(ROOT_DIR, "views/stock_picking_views.xml"), "r", encoding="utf-8") as fh:
            pk_xml = fh.read()
        self.assertIn("action_open_use_monta_products_wizard", pk_xml)
        self.assertIn('groups="stock.group_stock_manager,base.group_system"', pk_xml)
        self.assertIn("Use Monta's products", pk_xml)
        self.assertIn(
            "Monta may still ship the missing products under the original order number. Send as a new Monta order anyway?",
            pk_xml,
        )
        self.assertIn("monta_order_changed", pk_xml)
        self.assertIn("monta_block_auto_push_backorder", pk_xml)

        with open(os.path.join(ROOT_DIR, "views/monta_use_monta_products_wizard_views.xml"), "r", encoding="utf-8") as fh:
            wiz_xml = fh.read()
        self.assertIn("The sales order stays the same.", wiz_xml)

        with open(os.path.join(ROOT_DIR, "views/monta_retry_views.xml"), "r", encoding="utf-8") as fh:
            rt_xml = fh.read()
        self.assertIn("Changed in Monta", rt_xml)
        self.assertIn('name="still_open"', rt_xml)
        self.assertIn('name="closed_done"', rt_xml)
        self.assertIn('name="weight_unknown"', rt_xml)
        self.assertIn('create="0" edit="0" delete="0"', rt_xml)

        with open(os.path.join(ROOT_DIR, "security/ir.model.access.csv"), "r", encoding="utf-8") as fh:
            csv_txt = fh.read()
        self.assertIn("model_monta_use_monta_products_wizard,stock.group_stock_manager,1,1,1,1", csv_txt)
        self.assertIn("model_monta_use_monta_products_wizard,base.group_system,1,1,1,1", csv_txt)
        self.assertNotIn("model_monta_use_monta_products_wizard,base.group_user", csv_txt)

    def test_static_02_pack_seen_ancestor_chain_unit(self):
        """utils/pack.py: duplicate lines in one kit & diamond kits expand all; cycles stop safely."""
        if HAS_ODOO:
            from ..utils import pack as pack_mod
        else:
            pack_mod = importlib.import_module("monta_pkg.utils.pack")

        class _FakeProd:
            _name = "product.product"

            def __init__(self, pid, name, pack_lines=None, uom=None):
                self.id = pid
                self.display_name = name
                self.uom_id = uom
                self.product_tmpl_id = SimpleNamespace(id=pid, pack_line_ids=pack_lines or [])
                self.pack_line_ids = []

        class _FakeBomModel:
            def _bom_find(self, **kwargs):
                return False

            def search(self, *args, **kwargs):
                return []

        fake_env = {"mrp.bom": _FakeBomModel()}

        # 1. Same leaf product on 2 lines of the same kit
        leaf_x = _FakeProd(10, "Coffee X")
        kit_dup = _FakeProd(
            1,
            "Kit With Duplicate Line",
            pack_lines=[
                SimpleNamespace(product_id=leaf_x, qty=1.0),
                SimpleNamespace(product_id=leaf_x, qty=2.0),
            ],
        )
        leaves = pack_mod.expand_to_leaf_components(fake_env, 1, kit_dup, 1.0)
        self.assertEqual([(p.id, q) for p, q in leaves], [(10, 1.0), (10, 2.0)])
        self.assertAlmostEqual(sum(q for _p, q in leaves), 3.0)

        # 2. Diamond DAG: Kit -> SubA (has X) + SubB (has X)
        sub_a = _FakeProd(2, "Sub A", pack_lines=[SimpleNamespace(product_id=leaf_x, qty=1.0)])
        sub_b = _FakeProd(3, "Sub B", pack_lines=[SimpleNamespace(product_id=leaf_x, qty=2.0)])
        kit_diamond = _FakeProd(
            4,
            "Diamond Kit",
            pack_lines=[
                SimpleNamespace(product_id=sub_a, qty=1.0),
                SimpleNamespace(product_id=sub_b, qty=1.0),
            ],
        )
        leaves_d = pack_mod.expand_to_leaf_components(fake_env, 1, kit_diamond, 2.0)
        self.assertEqual([(p.id, q) for p, q in leaves_d], [(10, 2.0), (10, 4.0)])

        # 3. Parent-chain cycle: A -> B -> A must stop safely without infinite recursion
        cyc_a = _FakeProd(20, "Cycle A")
        cyc_b = _FakeProd(21, "Cycle B")
        cyc_a.product_tmpl_id.pack_line_ids = [SimpleNamespace(product_id=cyc_b, qty=1.0)]
        cyc_b.product_tmpl_id.pack_line_ids = [SimpleNamespace(product_id=cyc_a, qty=1.0)]
        leaves_cyc = pack_mod.expand_to_leaf_components(fake_env, 1, cyc_a, 1.0)
        self.assertEqual(leaves_cyc, [])

        # 4. Self-cycle: A -> A stops safely
        self_cyc = _FakeProd(22, "Self Cycle")
        self_cyc.product_tmpl_id.pack_line_ids = [SimpleNamespace(product_id=self_cyc, qty=1.0)]
        self.assertEqual(pack_mod.expand_to_leaf_components(fake_env, 1, self_cyc, 1.0), [])


# ==============================================================================
# Simulated Local Unit Test Harness (when running outside Odoo)
# ==============================================================================
if not HAS_ODOO:
    from tests import test_step9_lot_tracking_and_logs as _s9
    from tests import test_step3_done_and_cancel as _s3
    from odoo.exceptions import (
        AccessError as _SimAccessError,
        UserError as _SimUserError,
        ValidationError as _SimValidationError,
    )

    RealStockPicking = _s9.RealStockPicking
    RealSaleOrderMod = importlib.import_module("monta_pkg.models.sale_order")
    RealSaleOrder = RealSaleOrderMod.SaleOrder

    class _SimUom:
        def __init__(self, uid, name, factor):
            self.id = uid
            self.name = name
            self.factor = float(factor)  # units per 1 base (e.g. Box of 600 = 1/600, Sachet = 1)

        def _compute_quantity(self, qty, to_unit, round=True):
            if not to_unit or to_unit.id == self.id:
                return float(qty)
            # factor = how many of this UoM per reference unit: e.g. Sachet factor=600, Box factor=1
            return float(qty) * (to_unit.factor / self.factor)

    class _Step10CtxMixin:
        def with_context(self, *args, **kwargs):
            ctx = dict(self.env.context)
            if args and isinstance(args[0], dict):
                ctx.update(args[0])
            ctx.update(kwargs)
            new_env = _Step10Env(
                self.env._db,
                self.env.registry,
                cursor=self.env.cr,
                context=ctx,
                user_id=getattr(self.env, "_user_id", None),
                is_super=getattr(self.env, "_is_super", True),
            )
            return self.__class__(new_env, self._ids)

    class _Step10Product(_Step10CtxMixin, _s9._Step9Product):
        _fields = {
            **_s9._Step9Product._fields,
            "weight": True,
            "uom_id": True,
        }

        def _defaults(self):
            d = super()._defaults()
            d.update({"weight": 0.0, "uom_id": None})
            return d

        @property
        def uom_id(self):
            u = self._raw().get("uom_id")
            if u is not None:
                return u
            return _SimUom(1, "Units", 1.0)

        @property
        def product_tmpl_id(self):
            return SimpleNamespace(id=self.id, pack_line_ids=[], default_code=self._raw().get("default_code"))

        @staticmethod
        def _is_eligible_monta_stock_product(prod):
            return bool(prod and getattr(prod, "active", True) and getattr(prod, "type", "consu") != "service")

    class _Step10Config(_Step10CtxMixin, _s9._Step9Config):
        _fields = {
            **_s9._Step9Config._fields,
            "convert_uom_and_check_whole_qty": True,
            "enable_error_classification_and_tickets": True,
            "support_ticket_team_ref": True,
        }

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "convert_uom_and_check_whole_qty": False,
                "enable_error_classification_and_tickets": False,
                "support_ticket_team_ref": False,
            })
            return d

    class _Step10SaleLine(_Step10CtxMixin, _s9._SimRecordSet):
        _name = "sale.order.line"
        _fields = {
            "order_id": True,
            "product_id": True,
            "product_uom_qty": True,
            "product_uom": True,
            "is_delivery": True,
            "is_monta_surcharge": True,
            "is_monta_delivery_surcharge": True,
            "price_unit": True,
            "price_tax": True,
        }

        def _defaults(self):
            return {
                "is_delivery": False,
                "is_monta_surcharge": False,
                "is_monta_delivery_surcharge": False,
                "price_unit": 10.0,
                "price_tax": 0.0,
            }

        @property
        def product_id(self):
            pid = self._raw().get("product_id")
            return self.env["product.product"].browse(pid) if pid else self.env["product.product"].browse()

        @property
        def product_uom(self):
            u = self._raw().get("product_uom")
            return u if u is not None else self.product_id.uom_id

    class _Step10SaleOrder(_Step10CtxMixin, _s9._Step3SaleOrder):
        _fields = {
            **_s9._Step3SaleOrder._fields,
            "order_line": True,
            "monta_order_id": True,
            "monta_needs_sync": True,
            "monta_retry_count": True,
            "monta_bun_import": True,
        }

        @property
        def order_line(self):
            self.ensure_one()
            return self.env["sale.order.line"].search([("order_id", "=", self.id)])

        def _monta_config(self):
            return self.env["monta.config"].sudo().get_for_company(self.company_id)

        def _is_company_allowed(self):
            return bool(self._monta_config())

        def _create_monta_log(self, payload, level="info", tag="Monta API", console_summary=None):
            self.env._db.logs.append({"tag": tag, "level": level, "payload": payload})

        _monta_convert_qty_to_product_uom = RealSaleOrder._monta_convert_qty_to_product_uom
        _prepare_monta_lines = RealSaleOrder._prepare_monta_lines
        _prepare_monta_lines_from_components = RealSaleOrder._prepare_monta_lines_from_components
        _action_send_to_monta = RealSaleOrder._action_send_to_monta

    class _Step10Move(_Step10CtxMixin, _s9._Step9Move):
        _fields = {
            **_s9._Step9Move._fields,
            "picked": True,
            "sale_line_id": True,
        }

        def _defaults(self):
            d = super()._defaults()
            d.update({"picked": False, "sale_line_id": False})
            return d

        @property
        def product_uom(self):
            u = self._raw().get("product_uom")
            return u if u is not None else self.product_id.uom_id

        def _action_confirm(self, merge=True):
            self.write({"state": "assigned"})
            return self

    class _Step10BackorderWizard(_Step10CtxMixin, _s9._SimBackorderWizard):
        def process(self):
            pids = self._raw().get("pick_ids") or []
            for p_item in pids:
                pid = p_item[1] if isinstance(p_item, tuple) else p_item
                pk = self.env["stock.picking"].sudo().browse(pid)
                self.env._db.backorder_created.append(pk.id)
                # Create real simulated backorder picking with remaining qty
                rem_moves = []
                for m in pk.move_ids:
                    rem = float(m.product_uom_qty or 0.0) - float(m.quantity or 0.0)
                    if rem > 1e-6:
                        rem_moves.append((m.product_id, rem, m.product_uom))
                if rem_moves:
                    bo = self.env["stock.picking"].sudo().create({
                        "name": f"{pk.name}-BO",
                        "sale_id": pk.sale_id.id if pk.sale_id else False,
                        "partner_id": pk.partner_id.id if pk.partner_id else False,
                        "company_id": pk.company_id.id if pk.company_id else False,
                        "location_id": pk.location_id.id if pk.location_id else False,
                        "location_dest_id": pk.location_dest_id.id if pk.location_dest_id else False,
                        "picking_type_code": pk.picking_type_code,
                        "origin": pk.origin,
                        "backorder_id": pk.id,
                        "state": "assigned",
                    })
                    for prod, rem, uom in rem_moves:
                        self.env["stock.move"].sudo().create({
                            "name": prod.display_name,
                            "picking_id": bo.id,
                            "product_id": prod.id,
                            "product_uom_qty": rem,
                            "product_uom": uom,
                            "quantity": 0.0,
                            "state": "assigned",
                        })
                    should_block = bool(
                        self.env.context.get("monta_automated_close")
                        or self.env.context.get("monta_mark_backorder_not_pushable")
                        or getattr(pk, "monta_order_changed", False)
                    )
                    if should_block:
                        bo.sudo().write({"monta_block_auto_push_backorder": True})
                pk.sudo().with_context(skip_backorder=True, cancel_backorder=True, monta_automated_close=True).button_validate()
            return True

    class _Step10Picking(_Step10CtxMixin, _s9._Step9Picking):
        _fields = {
            **_s9._Step9Picking._fields,
            "backorder_id": True,
            "monta_sent_lines_json": True,
            "monta_actual_lines_json": True,
            "monta_actual_lines_from_colli": True,
            "monta_order_changed": True,
            "monta_order_changed_summary": True,
            "monta_order_changed_at": True,
            "monta_order_changed_note_sig": True,
            "monta_sent_weight_kg": True,
            "monta_actual_weight_kg": True,
            "monta_weight_diff_kg": True,
            "monta_weight_unknown": True,
            "monta_weight_diff_display": True,
            "monta_block_auto_push_backorder": True,
        }

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "backorder_id": False,
                "monta_sent_lines_json": False,
                "monta_actual_lines_json": False,
                "monta_actual_lines_from_colli": False,
                "monta_order_changed": False,
                "monta_order_changed_summary": False,
                "monta_order_changed_at": False,
                "monta_order_changed_note_sig": False,
                "monta_sent_weight_kg": 0.0,
                "monta_actual_weight_kg": 0.0,
                "monta_weight_diff_kg": 0.0,
                "monta_weight_unknown": False,
                "monta_weight_diff_display": False,
                "monta_block_auto_push_backorder": False,
            })
            return d

        @property
        def backorder_id(self):
            bid = self._raw().get("backorder_id")
            return self.env["stock.picking"].browse(bid) if bid else self.env["stock.picking"].browse()

        def _monta_create_support_ticket(self, kind, reason, action_hint="", details="", sku=None, **kwargs):
            self.env._db.tickets.append({
                "picking_id": self.id,
                "kind": kind,
                "reason": reason,
                "details": details,
                "sku": sku,
            })
            self.sudo().write({"monta_ticket_id": len(self.env._db.tickets), "monta_ticket_kind": kind})
            return len(self.env._db.tickets)

        _is_monta_push_eligible = RealStockPicking._is_monta_push_eligible
        _monta_make_webshop_order_id = RealStockPicking._monta_make_webshop_order_id
        _prepare_monta_lines = RealStockPicking._prepare_monta_lines
        _monta_prepare_payload = RealStockPicking._monta_prepare_payload
        _monta_finalize_sent_picking = RealStockPicking._monta_finalize_sent_picking
        _monta_execute_push_locked = RealStockPicking._monta_execute_push_locked
        _monta_normalize_sku_qty_map = RealStockPicking._monta_normalize_sku_qty_map
        _monta_extract_order_lines_from_payload = RealStockPicking._monta_extract_order_lines_from_payload
        _monta_parse_sent_lines_json = RealStockPicking._monta_parse_sent_lines_json
        _monta_format_sku_lines_text = RealStockPicking._monta_format_sku_lines_text
        _monta_find_products_for_sku = RealStockPicking._monta_find_products_for_sku
        _monta_product_weight_kg = RealStockPicking._monta_product_weight_kg
        _monta_compute_weight_summary = RealStockPicking._monta_compute_weight_summary
        _monta_classify_line_diff = RealStockPicking._monta_classify_line_diff
        _monta_check_and_record_order_change = RealStockPicking._monta_check_and_record_order_change
        _monta_user_can_use_monta_products = RealStockPicking._monta_user_can_use_monta_products
        _monta_is_storable_product = RealStockPicking._monta_is_storable_product
        action_open_changed_in_monta_pickings = RealStockPicking.action_open_changed_in_monta_pickings
        _monta_close_applied_monta_products_waiting_for_lot = RealStockPicking._monta_close_applied_monta_products_waiting_for_lot
        _monta_validate_without_backorder_preserving_so = RealStockPicking._monta_validate_without_backorder_preserving_so
        _monta_apply_monta_products_and_close = RealStockPicking._monta_apply_monta_products_and_close
        _monta_validate_on_shipped_confirmation = RealStockPicking._monta_validate_on_shipped_confirmation
        _cron_monta_process_pending_pushes = RealStockPicking._cron_monta_process_pending_pushes

    class _Step10DB(_s9._Step9DB):
        def __init__(self):
            super().__init__()
            self.tickets = []
            self.logs = []

    class _Step10PickingType(_Step10CtxMixin, _s9._SimRecordSet):
        _name = "stock.picking.type"
        _fields = {"name": True, "display_name": True, "code": True, "create_backorder": True}

        def _defaults(self):
            return {"code": "outgoing", "create_backorder": "ask"}

    class _Step10Env(_s9._Step9Env):
        def __init__(self, db, registry, cursor=None, context=None, user_id=None, is_super=True):
            super().__init__(db, registry, cursor=cursor, context=context, user_id=user_id, is_super=is_super)
            self._models["stock.picking.type"] = _Step10PickingType(self)
            self._models["product.product"] = _Step10Product(self)
            self._models["monta.config"] = _Step10Config(self)
            self._models["sale.order"] = _Step10SaleOrder(self)
            self._models["sale.order.line"] = _Step10SaleLine(self)
            self._models["stock.move"] = _Step10Move(self)
            self._models["stock.picking"] = _Step10Picking(self)
            self._models["stock.backorder.confirmation"] = _Step10BackorderWizard(self)
            self._models["mrp.bom"] = SimpleNamespace(
                _bom_find=lambda **kw: False,
                search=lambda *a, **kw: [],
            )

        def with_user(self, user, is_super=False):
            uid = user.id if hasattr(user, "id") else int(user)
            return _Step10Env(
                self._db, self.registry, cursor=self.cr, context=dict(self.context), user_id=uid, is_super=is_super
            )

    class _Step10Cursor(_s9._Step9Cursor):
        def _make_env(self, ctx=None):
            return _Step10Env(self._db, self._registry, cursor=self, context=ctx or {})

    class _Step10Registry(_s9._Step9Registry):
        def cursor(self):
            self._db.new_cursor_count += 1
            return _Step10Cursor(self._db, self, is_fresh_cursor=True)

    class TestStep10WeightAndOrderChangesUnit(_Step10StaticMixin, unittest.TestCase):
        def setUp(self):
            self.db = _Step10DB()
            self.registry = _Step10Registry(self.db)
            self.cursor = _Step10Cursor(self.db, self.registry)
            self.env = _Step10Env(self.db, self.registry, cursor=self.cursor)
            self.company = self.env["res.company"].create({"name": "Moyee Test"})
            self.stock_loc = self.env["stock.location"].create({"name": "Monta/Stock"})
            self.cust_loc = self.env["stock.location"].create({"name": "Customers"})
            self.partner = self.env["res.partner"].create({"name": "Alice", "email": "alice@example.com"})
            self.cfg = self.env["monta.config"].create({
                "enabled": True,
                "validate_only_on_monta_shipped": True,
                "use_fixed_renewal_order_id": False,
                "enable_route_filter": False,
                "enable_error_classification_and_tickets": True,
                "convert_uom_and_check_whole_qty": False,
                "allowed_company_ids": [self.company.id],
            })
            self.uom_unit = _SimUom(1, "Units", 1.0)
            self.uom_box600 = _SimUom(2, "Box of 600", 1.0)
            self.uom_sachet = _SimUom(3, "Sachet", 600.0)

            self.ml250 = self.env["product.product"].create({
                "name": "Microlot 250g",
                "display_name": "[ML250W] Microlot 250g",
                "default_code": "ML250W",
                "weight": 0.25,
                "uom_id": self.uom_unit,
            })
            self.ml1000 = self.env["product.product"].create({
                "name": "Microlot 1000g",
                "display_name": "[ML1000W] Microlot 1000g",
                "default_code": "ML1000W",
                "weight": 1.0,
                "uom_id": self.uom_unit,
            })
            self.tr1000 = self.env["product.product"].create({
                "name": "Triple 1000g",
                "display_name": "[TR1000W-KC] Triple 1000g",
                "default_code": "TR1000W-KC",
                "weight": 1.0,
                "uom_id": self.uom_unit,
            })
            self.noweight = self.env["product.product"].create({
                "name": "No Weight Coffee",
                "display_name": "[NOWEIGHT] No Weight Coffee",
                "default_code": "NOWEIGHT",
                "weight": 0.0,
                "uom_id": self.uom_unit,
            })
            self.fds600 = self.env["product.product"].create({
                "name": "Fairchain Drip 600",
                "display_name": "[FDS600] Fairchain Drip 600",
                "default_code": "FDS600",
                "weight": 6.0,
                "uom_id": self.uom_box600,
            })
            for p in (self.ml250, self.ml1000, self.tr1000, self.noweight, self.fds600):
                self.db.on_hand_by_prod[p.id] = 50.0

        def _make_so_and_pk(self, name, items, is_renewal=False):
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
                "location_id": self.stock_loc.id,
                "location_dest_id": self.cust_loc.id,
                "picking_type_code": "outgoing",
                "origin": origin,
                "state": "assigned",
            })
            for row in items:
                prod = row[0]
                qty = row[1]
                uom = row[2] if len(row) > 2 else prod.uom_id
                sl = self.env["sale.order.line"].create({
                    "order_id": so.id,
                    "product_id": prod.id,
                    "product_uom_qty": qty,
                    "product_uom": uom,
                })
                self.env["stock.move"].create({
                    "name": prod.display_name,
                    "picking_id": pk.id,
                    "product_id": prod.id,
                    "product_uom_qty": qty,
                    "product_uom": uom,
                    "quantity": 0.0,
                    "state": "assigned",
                    "sale_line_id": sl.id,
                })
            return so, pk

        def test_01_sent_lines_saved_on_push_and_duplicate_and_change_detection_with_weight(self):
            # 1. Normal send saves monta_sent_lines_json
            so, pk = self._make_so_and_pk("S10-CHG-1", [(self.ml250, 3.0)])
            self.assertTrue(pk.action_push_to_monta())
            self.assertEqual(json.loads(pk.monta_sent_lines_json), {"ML250W": 3.0})

            # Duplicate "already exists" also saves monta_sent_lines_json
            self.registry.http_handler = lambda m, p, pl: (400, {"OrderInvalidReasons": [{"Code": 1, "Message": "Already exists"}]})
            so_dup, pk_dup = self._make_so_and_pk("S10-DUP-1", [(self.tr1000, 2.0)])
            self.assertTrue(pk_dup.action_push_to_monta())
            self.assertEqual(json.loads(pk_dup.monta_sent_lines_json), {"TR1000W-KC": 2.0})
            self.registry.http_handler = None

            # 2. Replaced product (ML250W x3 = 0.75kg -> ML1000W x1 = 1.00kg => +0.250 kg) + IsFlyer & DISC ignored
            mail_before = self.env["mail.mail"].search_count([])
            self.db.shipped_by_sku_override = {"ML1000W": 1.0, "FLYER1": 1.0, "DISC": 1.0}
            order_payload = {
                "WebshopOrderId": so.name,
                "Lines": [
                    {"Sku": "ML1000W", "OrderedQuantity": 1, "IsFlyer": False},
                    {"Sku": "FLYER1", "OrderedQuantity": 1, "IsFlyer": True},
                    {"Sku": "DISC", "OrderedQuantity": 1, "IsFlyer": False},
                ],
            }
            meta = {"status_raw": json.dumps({"order": order_payload}), "shipped_dt": "2026-12-10T14:00:00"}
            self.db.posted_messages.clear()
            ok = pk._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta)
            self.assertFalse(ok, "Option A: changed delivery must stay open")
            self.assertNotEqual(pk.state, "done")
            self.assertTrue(pk.monta_order_changed)
            self.assertAlmostEqual(pk.monta_weight_diff_kg, 0.25, places=3)
            self.assertEqual(pk.monta_weight_diff_display, "+0.250 kg")
            self.assertIn("Sent: ML250W x3. Monta: ML1000W x1.", pk.monta_order_changed_summary)
            self.assertEqual(self.db.backorder_created, [], "Replaced product must NEVER create a backorder")
            chg_notes = [m for m in self.db.posted_messages if m["res_id"] == pk.id and "Monta changed this order" in m["body"]]
            self.assertEqual(len(chg_notes), 1)
            self.assertEqual(chg_notes[0]["subtype_xmlid"], "mail.mt_note")
            self.assertEqual(self.env["mail.mail"].search_count([]), mail_before)

            # Repeated check -> ZERO extra /colli calls and ZERO duplicate notes
            colli_before = self.db.colli_calls
            self.assertFalse(pk._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta))
            self.assertEqual(self.db.colli_calls, colli_before)
            chg_notes_after = [m for m in self.db.posted_messages if m["res_id"] == pk.id and "Monta changed this order" in m["body"]]
            self.assertEqual(len(chg_notes_after), 1)

            # 3. Unknown weight product shows "weight unknown" (not silently 0)
            so_nw, pk_nw = self._make_so_and_pk("S10-NW-1", [(self.ml250, 1.0)])
            pk_nw.action_push_to_monta()
            res_nw = pk_nw._monta_check_and_record_order_change(
                order_payload={"Lines": [{"Sku": "NOWEIGHT", "OrderedQuantity": 1}]}
            )
            self.assertEqual(res_nw["outcome"], "changed")
            self.assertTrue(pk_nw.monta_weight_unknown)
            self.assertIn("weight unknown", pk_nw.monta_weight_diff_display.lower())
            self.assertIn("NOWEIGHT", pk_nw.monta_weight_diff_display)

        def test_02_old_delivery_no_flag_and_change_back_removes_flag(self):
            # Old delivery without monta_sent_lines_json -> NO changed flag
            so_old, pk_old = self._make_so_and_pk("S10-OLD-1", [(self.ml250, 3.0)])
            pk_old.write({"monta_pushed": True, "monta_push_state": "sent", "monta_sent_lines_json": False})
            res_old = pk_old._monta_check_and_record_order_change(
                order_payload={"Lines": [{"Sku": "ML1000W", "OrderedQuantity": 1}]}
            )
            self.assertEqual(res_old["outcome"], "no_snapshot")
            self.assertFalse(pk_old.monta_order_changed)

            # Single-line old delivery where Monta shipped another SKU (0 of ordered) -> stays open (Adjustment 9)
            self.db.shipped_by_sku_override = {"ML1000W": 1.0}
            self.assertFalse(pk_old._monta_validate_on_shipped_confirmation(webshop_order_id=so_old.name, meta={}))
            self.assertNotEqual(pk_old.state, "done")
            self.assertFalse(pk_old.monta_order_changed)

            # Change and change back (Adjustment 6): 1 note for change, 1 note for change back, flag removed, closes normally
            so_cb, pk_cb = self._make_so_and_pk("S10-CB-1", [(self.ml250, 2.0)])
            pk_cb.action_push_to_monta()
            self.db.posted_messages.clear()

            # Step 1: Order lines changed in Monta before shipping
            res1 = pk_cb._monta_check_and_record_order_change(
                order_payload={"Lines": [{"Sku": "ML1000W", "OrderedQuantity": 1}]}
            )
            self.assertEqual(res1["outcome"], "changed")
            self.assertTrue(pk_cb.monta_order_changed)
            notes1 = [m for m in self.db.posted_messages if m["res_id"] == pk_cb.id]
            self.assertEqual(len(notes1), 1)

            # Step 2: Monta changes it back to ML250W x2 and ships it -> 1 change-back note, flag removed, closes normally
            self.db.shipped_by_sku_override = {"ML250W": 2.0}
            meta_back = {"status_raw": json.dumps({"order": {"Lines": [{"Sku": "ML250W", "OrderedQuantity": 2}]}})}
            self.assertTrue(pk_cb._monta_validate_on_shipped_confirmation(webshop_order_id=so_cb.name, meta=meta_back))
            self.assertEqual(pk_cb.state, "done")
            self.assertFalse(pk_cb.monta_order_changed)
            notes2 = [m for m in self.db.posted_messages if m["res_id"] == pk_cb.id]
            self.assertEqual(len(notes2), 2)
            self.assertIn("changed this order back", notes2[1]["body"].lower())

        def test_03_short_shipment_backorder_blocked_except_extra(self):
            so_s, pk_s = self._make_so_and_pk("S10-SHORT-1", [(self.tr1000, 5.0)])
            pk_s.action_push_to_monta()
            self.db.shipped_by_sku_override = {"TR1000W-KC": 3.0}
            self.assertTrue(pk_s._monta_validate_on_shipped_confirmation(webshop_order_id=so_s.name, meta={}))
            self.assertEqual(pk_s.state, "done")
            self.assertFalse(pk_s.monta_order_changed)

            bos = self.env["stock.picking"].search([("backorder_id", "=", pk_s.id)])
            self.assertEqual(len(bos), 1)
            bo = bos[0]
            self.assertTrue(bo.monta_block_auto_push_backorder)

            # Push button, SO "Send to Monta", 5-minute cron, retry job ALL must NOT push bo
            posts_before = len([c for c in self.registry.http_calls if c[0] == "POST"])
            self.assertFalse(bo.with_context(monta_create_delivery=True).action_push_to_monta())
            self.assertFalse(so_s.with_context(force_send_to_monta=True)._action_send_to_monta())
            bo.write({"monta_push_state": "pending", "monta_push_queued_at": _s3._odoo_fields.Datetime.now() - timedelta(minutes=10)})
            self.env["stock.picking"]._cron_monta_process_pending_pushes()
            bo.write({"monta_push_state": "none"})
            retry = self.env["monta.confirmation.retry"].create({
                "picking_id": bo.id,
                "operation_type": "outbound_push",
                "monta_ref": bo.name,
                "state": "pending",
                "next_retry_at": _s3._odoo_fields.Datetime.now() - timedelta(minutes=1),
            })
            self.env["monta.confirmation.retry"].process_due_retries()
            self.assertEqual(len([c for c in self.registry.http_calls if c[0] == "POST"]), posts_before)
            self.assertFalse(bo.monta_pushed)

            # Marking as -EXTRA sends it ONE time with -EXTRA1
            bo.write({"monta_is_extra_delivery": True})
            self.assertTrue(bo.with_context(monta_create_delivery=True).action_push_to_monta())
            self.assertTrue(bo.monta_pushed)
            self.assertEqual(bo.monta_webshop_order_id, "S10-SHORT-1-EXTRA1")
            posts_after_one = len([c for c in self.registry.http_calls if c[0] == "POST"])
            self.assertEqual(posts_after_one, posts_before + 1)
            # Second push does NOT send again
            bo.with_context(monta_create_delivery=True).action_push_to_monta()
            self.assertEqual(len([c for c in self.registry.http_calls if c[0] == "POST"]), posts_after_one)

        def test_04_uom_conversion_switch_on_and_off_and_normal_payload_identical(self):
            # Normal order payload identical with switch OFF and ON
            so_n, pk_n = self._make_so_and_pk("S10-NORM-1", [(self.tr1000, 2.0, self.uom_unit)])
            self.cfg.write({"convert_uom_and_check_whole_qty": False})
            lines_off_pk = pk_n._prepare_monta_lines()
            lines_off_so = so_n._prepare_monta_lines()
            self.cfg.write({"convert_uom_and_check_whole_qty": True})
            lines_on_pk = pk_n._prepare_monta_lines()
            lines_on_so = so_n._prepare_monta_lines()
            self.assertEqual(lines_off_pk, lines_on_pk)
            self.assertEqual(lines_off_so, lines_on_so)
            self.assertEqual(lines_on_pk, [{"Sku": "TR1000W-KC", "OrderedQuantity": 2, "Description": "TR1000W-KC"}])

            # 100 Sachet of FDS600 (Box of 600) = 0.1667 -> blocked with clear error + Step 5 ticket, zero POST
            so_u, pk_u = self._make_so_and_pk("S10-UOM-1", [(self.fds600, 100.0, self.uom_sachet)])
            posts_before = len([c for c in self.registry.http_calls if c[0] == "POST"])
            self.db.tickets.clear()
            self.assertFalse(pk_u.action_push_to_monta())
            self.assertEqual(len([c for c in self.registry.http_calls if c[0] == "POST"]), posts_before)
            self.assertEqual(pk_u.monta_push_state, "error")
            self.assertIn("not a whole number", (pk_u.monta_push_error or "").lower())
            self.assertEqual(len(self.db.tickets), 1)
            self.assertEqual(self.db.tickets[0]["kind"], "push_uom")

            # Sale order _prepare_monta_lines raises ValidationError too
            with self.assertRaises(_SimValidationError):
                so_u._prepare_monta_lines()

            # 600 Sachet of FDS600 (Box of 600) = 1.0 -> sends OrderedQuantity: 1!
            so_u6, pk_u6 = self._make_so_and_pk("S10-UOM-600", [(self.fds600, 600.0, self.uom_sachet)])
            self.assertEqual(pk_u6._prepare_monta_lines(), [{"Sku": "FDS600", "OrderedQuantity": 1, "Description": "FDS600"}])
            self.assertEqual(so_u6._prepare_monta_lines(), [{"Sku": "FDS600", "OrderedQuantity": 1, "Description": "FDS600"}])

            # Switch OFF -> legacy behaviour (ignores UoM, sends 100)
            self.cfg.write({"convert_uom_and_check_whole_qty": False})
            self.assertEqual(pk_u._prepare_monta_lines(), [{"Sku": "FDS600", "OrderedQuantity": 100, "Description": "FDS600"}])

        def test_05_use_monta_products_permissions_low_stock_lots_and_happy_path(self):
            so, pk = self._make_so_and_pk("S10-UMP-1", [(self.ml250, 3.0)])
            pk.action_push_to_monta()
            pk.write({
                "monta_order_changed": True,
                "monta_actual_lines_json": json.dumps({"ML1000W": 1.0}),
                "monta_shipped_at": datetime(2026, 12, 10, 13, 0, 0),
            })

            # Normal user blocked by AccessError
            normal_u = self.env["res.users"].create({"name": "Normal User", "login": "norm_s10", "groups": ["base.group_user"]})
            with self.assertRaises(_SimAccessError):
                self.env.with_user(normal_u, is_super=False)["stock.picking"].browse(pk.id)._monta_apply_monta_products_and_close(
                    [{"sku": "ML1000W", "product": self.ml1000, "qty_monta": 1.0}]
                )

            # Inventory Manager allowed; low stock keeps open with clear message
            inv_mgr = self.env["res.users"].create({"name": "Inv Manager", "login": "invmgr_s10", "groups": ["stock.group_stock_manager"]})
            self.db.on_hand_by_prod[self.ml1000.id] = 0.0
            res_low = self.env.with_user(inv_mgr, is_super=False)["stock.picking"].browse(pk.id)._monta_apply_monta_products_and_close(
                [{"sku": "ML1000W", "product": self.ml1000, "qty_monta": 1.0}]
            )
            self.assertFalse(res_low["closed"])
            self.assertEqual(res_low["reason"], "low_stock")
            self.assertNotEqual(pk.state, "done")

            # Replenish stock -> closes without backorder, stamped with shipped date, note with actor
            self.db.on_hand_by_prod[self.ml1000.id] = 10.0
            self.db.backorder_created.clear()
            self.db.posted_messages.clear()
            res_ok = self.env.with_user(inv_mgr, is_super=False)["stock.picking"].browse(pk.id)._monta_apply_monta_products_and_close(
                [{"sku": "ML1000W", "product": self.ml1000, "qty_monta": 1.0}]
            )
            self.assertTrue(res_ok["closed"])
            self.assertEqual(pk.state, "done")
            self.assertEqual(pk.date_done, datetime(2026, 12, 10, 13, 0, 0))
            self.assertEqual(self.db.backorder_created, [])
            self.assertTrue(any("Inv Manager" in m["body"] and "Use Monta's products" in m["body"] for m in self.db.posted_messages))

        def test_06_disc_non_storable_moves_and_create_backorder_always(self):
            disc = self.env["product.product"].create({
                "name": "Discount",
                "display_name": "[DISC] Discount",
                "default_code": "DISC",
                "type": "consu",
                "is_storable": False,
                "weight": 0.0,
                "uom_id": self.uom_unit,
            })
            self.db.on_hand_by_prod[disc.id] = 0.0  # Non-storable has 0 quant!

            # 1. Normal order with DISC line, Monta reports only coffee -> closes with NO backorder
            so_d, pk_d = self._make_so_and_pk("S10-DISC-OK", [(self.tr1000, 2.0), (disc, 1.0)])
            pk_d.action_push_to_monta()
            self.db.shipped_by_sku_override = {"TR1000W-KC": 2.0}
            self.db.backorder_created.clear()
            self.assertTrue(pk_d._monta_validate_on_shipped_confirmation(webshop_order_id=so_d.name, meta={}))
            self.assertEqual(pk_d.state, "done")
            self.assertEqual(self.db.backorder_created, [])

            # 2. Old delivery without monta_sent_lines_json, ML250W + DISC, Monta ships ML1000W -> stays open!
            so_old, pk_old = self._make_so_and_pk("S10-DISC-OLD", [(self.ml250, 1.0), (disc, 1.0)])
            pk_old.write({"monta_pushed": True, "monta_push_state": "sent", "monta_sent_lines_json": False})
            self.db.shipped_by_sku_override = {"ML1000W": 1.0}
            self.assertFalse(pk_old._monta_validate_on_shipped_confirmation(webshop_order_id=so_old.name, meta={}))
            self.assertNotEqual(pk_old.state, "done")
            self.assertFalse(pk_old.monta_order_changed)

            # 3. Replaced product with DISC line -> Use Monta's products keeps DISC qty & closes without backorder
            so_r, pk_r = self._make_so_and_pk("S10-DISC-REPL", [(self.ml250, 1.0), (disc, 1.0)])
            pk_r.action_push_to_monta()
            self.db.shipped_by_sku_override = {"ML1000W": 1.0}
            self.assertFalse(pk_r._monta_validate_on_shipped_confirmation(webshop_order_id=so_r.name, meta={}))
            self.assertTrue(pk_r.monta_order_changed)
            inv_mgr = self.env["res.users"].create({"name": "Inv Manager 2", "login": "invmgr2_s10", "groups": ["stock.group_stock_manager"]})
            res_r = self.env.with_user(inv_mgr, is_super=False)["stock.picking"].browse(pk_r.id)._monta_apply_monta_products_and_close(
                [{"sku": "ML1000W", "product": self.ml1000, "qty_monta": 1.0}]
            )
            self.assertTrue(res_r["closed"])
            self.assertEqual(pk_r.state, "done")
            disc_mv = pk_r.move_ids.filtered(lambda m: m.product_id.id == disc.id)[0]
            self.assertEqual(disc_mv.quantity, 1.0)

            # 4. Operation type with create_backorder == 'always' stops with UserError
            always_pt = self.env["stock.picking.type"].create({
                "name": "Always BO",
                "display_name": "Always BO",
                "code": "outgoing",
                "create_backorder": "always",
            })
            so_alw, pk_alw = self._make_so_and_pk("S10-ALW", [(self.ml250, 1.0)])
            pk_alw.write({"picking_type_id": always_pt.id})
            with self.assertRaises(_SimUserError):
                pk_alw._monta_validate_without_backorder_preserving_so(
                    active_moves=pk_alw.move_ids,
                    move_target_qty={pk_alw.move_ids[0].id: 1.0},
                    shipped_dt=datetime(2026, 12, 10, 13, 0, 0),
                )


# ==============================================================================
# Real Odoo 18 Integration Tests (tag: monta_step10)
# ==============================================================================
if HAS_ODOO:
    from odoo import Command, fields as odoo_fields
    from odoo.exceptions import AccessError, UserError, ValidationError
    from odoo.tests.common import TransactionCase, tagged
    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step10")
    class TestStep10WeightAndOrderChangesOdoo(_Step10StaticMixin, TransactionCase):
        """
        Real Odoo 18 integration tests for Step 10 (avoiding all Part A setUp mistakes):
          - Separate copied bun_picking_type_id (NOT warehouse.out_type_id)
          - enable_route_filter = False
          - no_reset_password = True
          - display_name used in message assertions
          - CET -> UTC datetime assertions
          - real /colli ShippedBoxesNotOnPallets payload format
          - all Monta HTTP calls mocked
        """

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.stock_loc = self.warehouse.lot_stock_id
            self.customer_loc = self.env.ref("stock.stock_location_customers")
            self.nl = self.env.ref("base.nl")

            self.website = self.env["website"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            if not self.website:
                self.website = self.env["website"].sudo().create({
                    "name": "QA Step10 Website",
                    "company_id": self.company.id,
                })

            self.salesperson = self.env["res.users"].sudo().with_context(no_reset_password=True).create({
                "name": "QA Step10 Salesperson",
                "login": "qa_step10_salesperson",
                "email": "qa.step10.sp@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_salesman").id,
                    self.env.ref("stock.group_stock_user").id,
                ])],
            })
            self.inv_manager = self.env["res.users"].sudo().with_context(no_reset_password=True).create({
                "name": "QA Step10 Inventory Manager",
                "login": "qa_step10_invmgr",
                "email": "qa.step10.invmgr@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("stock.group_stock_manager").id,
                ])],
            })

            self.partner = self.env["res.partner"].sudo().create({
                "name": "QA Step10 Customer",
                "street": "Kerkstraat 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.nl.id,
                "phone": "0612345678",
                "email": "qa.step10.cust@example.com",
            })

            # Separate BUN picking type so normal deliveries are NOT skipped!
            self.bun_picking_type = self.warehouse.out_type_id.sudo().copy({
                "name": "QA Step10 BUN Outgoing",
                "sequence_code": "QAS10BUN",
            })

            self.sub_plan = False
            if "sale.subscription.plan" in self.env:
                self.sub_plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if not self.sub_plan:
                    self.sub_plan = self.env["sale.subscription.plan"].sudo().create({
                        "name": "QA Step10 Monthly Plan",
                        "billing_period_value": 1,
                        "billing_period_unit": "month",
                    })

            self.cfg = self.env["monta.config"].sudo().get_singleton()
            team_ref = False
            if "helpdesk.team" in self.env:
                team = self.env["helpdesk.team"].sudo().search(
                    [("company_id", "in", [self.company.id, False])], limit=1
                )
                if not team:
                    team = self.env["helpdesk.team"].sudo().create({
                        "name": "QA Step10 Support",
                        "company_id": self.company.id,
                    })
                team_ref = str(team.id)

            self.cfg.write({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "qa_user",
                "password": "qa_password",
                "is_staging_mode": False,
                "enable_route_filter": False,
                "validate_only_on_monta_shipped": True,
                "use_fixed_renewal_order_id": False,
                "enable_error_classification_and_tickets": True,
                "support_ticket_team_ref": team_ref,
                "convert_uom_and_check_whole_qty": False,
                "bun_location_id": self.stock_loc.id,
                "bun_company_id": self.company.id,
                "bun_warehouse_id": self.warehouse.id,
                "bun_picking_type_id": self.bun_picking_type.id,
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.set([self.company.id])],
            })

            # Products with distinct SKUs & weights
            self.prod_ml250 = self._make_product("QA S10 Microlot 250g", "QA-S10-ML250W", weight=0.25)
            self.prod_ml1000 = self._make_product("QA S10 Microlot 1000g", "QA-S10-ML1000W", weight=1.0)
            self.prod_tr1000 = self._make_product("QA S10 Triple 1000g", "QA-S10-TR1000W", weight=1.0)
            self.prod_extra = self._make_product("QA S10 Extra 250g", "QA-S10-EXTRA250", weight=0.25)
            self.prod_noweight = self._make_product("QA S10 NoWeight", "QA-S10-NOWEIGHT", weight=0.0)
            self.prod_lot = self._make_product("QA S10 Lot 1000g", "QA-S10-LOT1000", weight=1.0, tracking="lot")

            for p in (self.prod_ml250, self.prod_ml1000, self.prod_tr1000, self.prod_extra, self.prod_noweight):
                self.env["stock.quant"].sudo()._update_available_quantity(p, self.stock_loc, 50.0)
            # Un-lotted stock on prod_lot so stock check passes while lot is still required
            self.env["stock.quant"].sudo()._update_available_quantity(self.prod_lot, self.stock_loc, 50.0)

            self.http_calls = []
            self.mock_http_handler = None

            def _fake_request(client_self, order, method, path, payload=None, headers=None):
                self.http_calls.append({"method": method, "path": path, "payload": copy.deepcopy(payload)})
                if self.mock_http_handler:
                    return self.mock_http_handler(method, path, payload)
                if method == "GET" and "/colli" in str(path):
                    return 200, {}
                return 200, {"OrderId": f"M10-{len(self.http_calls)}"}

            p_http = patch.object(MontaClient, "request", autospec=True, side_effect=_fake_request)
            p_http.start()
            self.addCleanup(p_http.stop)

        def _make_product(self, name, sku, weight=0.25, tracking="none", uom=None, recurring=False):
            vals = {
                "name": name,
                "default_code": sku,
                "monta_sku": sku,
                "list_price": 15.0,
                "weight": weight,
                "tracking": tracking,
                "company_id": self.company.id,
            }
            if uom:
                vals["uom_id"] = uom.id
                vals["uom_po_id"] = uom.id
            if "is_storable" in self.env["product.product"]._fields:
                vals.update({"type": "consu", "is_storable": True})
            else:
                vals["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals["recurring_invoice"] = recurring
            return self.env["product.product"].sudo().create(vals)

        def _on_hand(self, prod):
            quants = self.env["stock.quant"].sudo().search([
                ("product_id", "=", prod.id),
                ("location_id", "=", self.stock_loc.id),
            ])
            return sum(quants.mapped("quantity"))

        def _colli_body(self, sku_qty_dict):
            return {
                "ShippedBoxesNotOnPallets": [
                    {
                        "ShippedProduct": [
                            {"Sku": sku, "Quantity": qty}
                            for sku, qty in sku_qty_dict.items()
                        ]
                    }
                ]
            }

        def _make_order_and_picking(self, name, prod_qty_uom_list, is_sub=False, is_renewal=False, inv_name="INV/QA10"):
            line_cmds = []
            for row in prod_qty_uom_list:
                p = row[0]
                q = row[1]
                u = row[2] if len(row) > 2 else p.uom_id
                line_cmds.append(Command.create({
                    "product_id": p.id,
                    "product_uom_qty": q,
                    "product_uom": u.id,
                    "price_unit": p.list_price,
                }))
            so_vals = {
                "name": name,
                "partner_id": self.partner.id,
                "partner_invoice_id": self.partner.id,
                "partner_shipping_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": line_cmds,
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
            origin = f"{so.name} (Subscription Renewal - {inv_name})" if is_renewal else so.name
            move_cmds = []
            for idx, row in enumerate(prod_qty_uom_list):
                p = row[0]
                q = row[1]
                u = row[2] if len(row) > 2 else p.uom_id
                move_cmds.append(Command.create({
                    "name": p.display_name,
                    "product_id": p.id,
                    "product_uom_qty": q,
                    "product_uom": u.id,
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

        def test_real_01_single_line_all_zero_never_deducts_original_and_use_monta_products(self):
            """
            Adjustment 9 + Adjustment 1 + Adjustment 8:
            ML250W x3 sent -> ML1000W x1 shipped:
              - Stays open, NO backorder, ML250W stock stays identical (50.0)
              - In "Changed in Monta" default "Still open" list with +0.250 kg
              - "Use Monta's products" (Inventory Manager): updates moves, closes WITHOUT backorder,
                stamps 13:00 UTC (from 14:00 CET), deducts ML1000W x1 (50 -> 49), ML250W still 50,
                Sales Order lines/amount untouched, 1 internal note with actor name,
                leaves default "Still open" view while remaining findable!
            """
            ml250_before = self._on_hand(self.prod_ml250)
            ml1000_before = self._on_hand(self.prod_ml1000)

            so, pk = self._make_order_and_picking("QA-S10-REPL-1", [(self.prod_ml250, 3.0)])
            orig_so_line_ids = list(so.order_line.ids)
            orig_amount = so.amount_total
            pk.action_push_to_monta()
            self.assertEqual(json.loads(pk.monta_sent_lines_json), {"QA-S10-ML250W": 3.0})

            shipped_local = "2026-12-10T14:00:00"
            shipped_utc = datetime(2026, 12, 10, 13, 0, 0)
            order_payload = {
                "WebshopOrderId": so.name,
                "Lines": [
                    {"Sku": "QA-S10-ML1000W", "OrderedQuantity": 1, "IsFlyer": False},
                    {"Sku": "FLYER-PROMO", "OrderedQuantity": 1, "IsFlyer": True},
                    {"Sku": "DISC", "OrderedQuantity": 1, "IsFlyer": False},
                ],
            }
            meta = {"shipped_dt": shipped_local, "status_raw": json.dumps({"order": order_payload})}
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-ML1000W": 1, "FLYER-PROMO": 1, "DISC": 1}))
                if "/colli" in str(p)
                else (200, {"OrderId": "M10-OK"})
            )
            mail_before = self.env["mail.mail"].sudo().search_count([])
            msgs_before = pk.message_ids
            self.assertFalse(pk._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta))
            self.mock_http_handler = None

            self.assertNotEqual(pk.state, "done")
            self.assertTrue(pk.monta_order_changed)
            self.assertAlmostEqual(pk.monta_weight_diff_kg, 0.25, places=3)
            self.assertEqual(pk.monta_weight_diff_display, "+0.250 kg")
            self.assertEqual(self._on_hand(self.prod_ml250), ml250_before, "ML250W stock MUST stay unchanged!")
            self.assertEqual(self._on_hand(self.prod_ml1000), ml1000_before)
            self.assertFalse(so.picking_ids.filtered(lambda p: p.backorder_id.id == pk.id))
            self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mail_before)
            new_msgs = pk.message_ids - msgs_before
            self.assertEqual(len(new_msgs), 1)
            self.assertEqual(new_msgs[0].subtype_id, self.env.ref("mail.mt_note"))

            # Visible in default "Still open" list of "Changed in Monta"
            act = self.env["stock.picking"].action_open_changed_in_monta_pickings()
            self.assertEqual(act["context"].get("search_default_still_open"), 1)
            open_list = self.env["stock.picking"].sudo().search(act["domain"] + [("state", "not in", ("done", "cancel"))])
            self.assertIn(pk.id, open_list.ids)

            # Salesperson blocked from "Use Monta's products"
            with self.assertRaises(AccessError):
                pk.with_user(self.salesperson).action_open_use_monta_products_wizard()

            # Inventory Manager opens wizard and confirms
            wiz_act = pk.with_user(self.inv_manager).action_open_use_monta_products_wizard()
            wiz = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(wiz_act["res_id"])
            self.assertEqual(len(wiz.line_ids), 2)
            wiz.action_confirm()

            self.assertEqual(pk.state, "done")
            self.assertEqual(pk.date_done, shipped_utc)
            self.assertFalse(so.picking_ids.filtered(lambda p: p.backorder_id.id == pk.id), "No backorder created!")
            self.assertEqual(self._on_hand(self.prod_ml250), ml250_before, "ML250W stock stays unchanged")
            self.assertEqual(self._on_hand(self.prod_ml1000), ml1000_before - 1.0, "ML1000W x1 deducted from stock")
            self.assertEqual(list(so.order_line.ids), orig_so_line_ids, "Sales order lines stay the same!")
            self.assertEqual(so.amount_total, orig_amount, "Sales order total stays the same!")
            self.assertTrue(
                any("QA Step10 Inventory Manager" in (m.body or "") and "Use Monta's products" in (m.body or "") for m in pk.message_ids)
            )

            # Leaves default "Still open" view once closed, but still findable in "Changed in Monta"
            open_list_after = self.env["stock.picking"].sudo().search(act["domain"] + [("state", "not in", ("done", "cancel"))])
            all_list_after = self.env["stock.picking"].sudo().search(act["domain"])
            self.assertNotIn(pk.id, open_list_after.ids)
            self.assertIn(pk.id, all_list_after.ids)

        def test_real_02_use_monta_products_lots_low_stock_unknown_sku_and_double_sku(self):
            # 1. With tracked product (no lot): waits as Step 9; after adding lot, closes cleanly
            so_l, pk_l = self._make_order_and_picking("QA-S10-UMP-LOT", [(self.prod_ml250, 1.0)])
            pk_l.action_push_to_monta()
            pk_l.sudo().write({
                "monta_order_changed": True,
                "monta_actual_lines_json": json.dumps({"QA-S10-LOT1000": 1.0}),
                "monta_shipped_at": datetime(2026, 12, 10, 13, 0, 0),
            })
            wiz_act = pk_l.with_user(self.inv_manager).action_open_use_monta_products_wizard()
            wiz = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(wiz_act["res_id"])
            wiz.action_confirm()
            self.assertNotEqual(pk_l.state, "done")
            self.assertTrue(pk_l.monta_waiting_for_lot)
            self.assertIn(self.prod_lot.display_name, pk_l.monta_waiting_lot_message)

            # Add lot and close via retry job
            lot_obj = self.env["stock.lot"].sudo().create({
                "name": "QA-S10-LOT-01",
                "product_id": self.prod_lot.id,
                "company_id": self.company.id,
            })
            self.env["stock.quant"].sudo()._update_available_quantity(self.prod_lot, self.stock_loc, 10.0, lot_id=lot_obj)
            lot_move = pk_l.move_ids.filtered(lambda m: m.product_id.id == self.prod_lot.id)[0]
            lot_move.move_line_ids.sudo().unlink()
            self.env["stock.move.line"].sudo().create({
                "picking_id": pk_l.id,
                "move_id": lot_move.id,
                "product_id": self.prod_lot.id,
                "product_uom_id": self.prod_lot.uom_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "lot_id": lot_obj.id,
                "quantity": 1.0,
                "company_id": self.company.id,
            })
            retry = self.env["monta.confirmation.retry"].sudo().search([("picking_id", "=", pk_l.id), ("state", "=", "pending")], limit=1)
            retry.write({"next_retry_at": odoo_fields.Datetime.now() - timedelta(minutes=1)})
            self.env["monta.confirmation.retry"].sudo().process_due_retries()
            self.assertEqual(pk_l.state, "done")
            self.assertFalse(pk_l.monta_waiting_for_lot)

            # 2. With low stock: stays open with clear error, invents no stock
            prod_zero = self._make_product("QA S10 Zero Stock", "QA-S10-ZERO", weight=1.0)
            so_z, pk_z = self._make_order_and_picking("QA-S10-UMP-LOW", [(self.prod_ml250, 1.0)])
            pk_z.action_push_to_monta()
            pk_z.sudo().write({
                "monta_order_changed": True,
                "monta_actual_lines_json": json.dumps({"QA-S10-ZERO": 2.0}),
            })
            wiz_z_act = pk_z.with_user(self.inv_manager).action_open_use_monta_products_wizard()
            wiz_z = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(wiz_z_act["res_id"])
            wiz_z.action_confirm()
            self.assertNotEqual(pk_z.state, "done")
            self.assertIn("insufficient stock", (pk_z.monta_confirm_error or "").lower())
            self.assertEqual(self._on_hand(prod_zero), 0.0)

            # 3. Unknown SKU: stops with clear UserError until chosen in window, then closes
            so_u, pk_u = self._make_order_and_picking("QA-S10-UMP-UNK", [(self.prod_ml250, 1.0)])
            pk_u.action_push_to_monta()
            pk_u.sudo().write({
                "monta_order_changed": True,
                "monta_actual_lines_json": json.dumps({"QA-S10-NONEXISTENT": 1.0}),
            })
            wiz_u_act = pk_u.with_user(self.inv_manager).action_open_use_monta_products_wizard()
            wiz_u = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(wiz_u_act["res_id"])
            unk_line = wiz_u.line_ids.filtered(lambda l: l.sku == "QA-S10-NONEXISTENT")
            self.assertTrue(unk_line.is_unknown_sku)
            self.assertFalse(unk_line.product_id)
            with self.assertRaises(UserError):
                wiz_u.action_confirm()
            unk_line.write({"product_id": self.prod_ml1000.id})
            wiz_u.action_confirm()
            self.assertEqual(pk_u.state, "done")

            # 4. Double SKU (two coffees share the same SKU):
            #    a) Not ordered -> empty, stops until person chooses
            #    b) Ordered product has same SKU -> suggests ordered product!
            dup_a = self._make_product("QA S10 Kenya 1000g", "QA-S10-SHARED1000", weight=1.0)
            dup_b = self._make_product("QA S10 Ethiopia 1000g", "QA-S10-SHARED1000", weight=1.0)
            self.env["stock.quant"].sudo()._update_available_quantity(dup_a, self.stock_loc, 20.0)
            self.env["stock.quant"].sudo()._update_available_quantity(dup_b, self.stock_loc, 20.0)

            so_d1, pk_d1 = self._make_order_and_picking("QA-S10-UMP-DUP1", [(self.prod_ml250, 1.0)])
            pk_d1.action_push_to_monta()
            pk_d1.sudo().write({
                "monta_order_changed": True,
                "monta_actual_lines_json": json.dumps({"QA-S10-SHARED1000": 1.0}),
            })
            wiz_d1 = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(
                pk_d1.with_user(self.inv_manager).action_open_use_monta_products_wizard()["res_id"]
            )
            d1_line = wiz_d1.line_ids.filtered(lambda l: l.sku == "QA-S10-SHARED1000")
            self.assertTrue(d1_line.needs_choice)
            self.assertFalse(d1_line.product_id, "Ambiguous double SKU not on order must NOT be guessed")
            with self.assertRaises(UserError):
                wiz_d1.action_confirm()
            d1_line.write({"product_id": dup_b.id})
            wiz_d1.action_confirm()
            self.assertEqual(pk_d1.state, "done")

            # Ordered product shares the SKU (e.g. qty changed 1 -> 2): wizard suggests ordered product (dup_a)
            so_d2, pk_d2 = self._make_order_and_picking("QA-S10-UMP-DUP2", [(dup_a, 1.0)])
            pk_d2.action_push_to_monta()
            pk_d2.sudo().write({
                "monta_order_changed": True,
                "monta_actual_lines_json": json.dumps({"QA-S10-SHARED1000": 2.0}),
            })
            wiz_d2 = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(
                pk_d2.with_user(self.inv_manager).action_open_use_monta_products_wizard()["res_id"]
            )
            d2_line = wiz_d2.line_ids.filtered(lambda l: l.sku == "QA-S10-SHARED1000")
            self.assertTrue(d2_line.needs_choice)
            self.assertEqual(d2_line.product_id, dup_a, "Must suggest ordered product when SKU matches")

        def test_real_03_short_shipment_backorder_guards_manual_close_and_old_delivery(self):
            # 1. Real short shipment: 5 ordered, 3 shipped -> backorder of 2 marked not pushable
            so_s, pk_s = self._make_order_and_picking("QA-S10-SHORT-1", [(self.prod_tr1000, 5.0)])
            pk_s.action_push_to_monta()
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-TR1000W": 3})) if "/colli" in str(p) else (200, {"OrderId": "M-S"})
            )
            self.assertTrue(pk_s._monta_validate_on_shipped_confirmation(webshop_order_id=so_s.name, meta={}))
            self.mock_http_handler = None
            self.assertEqual(pk_s.state, "done")
            self.assertFalse(pk_s.monta_order_changed)

            bos = so_s.picking_ids.filtered(lambda p: p.backorder_id.id == pk_s.id)
            self.assertEqual(len(bos), 1)
            bo = bos[0]
            self.assertTrue(bo.monta_block_auto_push_backorder)

            # Push button, SO "Send to Monta", 5-min job, retry job ALL must NOT push bo
            posts_before = len([c for c in self.http_calls if c["method"] == "POST"])
            self.assertFalse(bo.action_send_renewal_to_monta())
            self.assertFalse(so_s.action_manual_send_to_monta())
            bo.sudo().write({
                "monta_push_state": "pending",
                "monta_push_queued_at": odoo_fields.Datetime.now() - timedelta(minutes=10),
            })
            self.env["stock.picking"].sudo()._cron_monta_process_pending_pushes()
            bo.sudo().write({"monta_push_state": "none"})
            self.env["monta.confirmation.retry"].sudo().create({
                "picking_id": bo.id,
                "operation_type": "outbound_push",
                "monta_ref": bo.name,
                "state": "pending",
                "next_retry_at": odoo_fields.Datetime.now() - timedelta(minutes=1),
            })
            self.env["monta.confirmation.retry"].sudo().process_due_retries()
            self.assertEqual(len([c for c in self.http_calls if c["method"] == "POST"]), posts_before)
            self.assertFalse(bo.monta_pushed)

            # Extra way (-EXTRA) sends it ONE time
            bo.sudo().write({"monta_is_extra_delivery": True})
            self.assertTrue(bo.action_send_renewal_to_monta())
            self.assertTrue(bo.monta_pushed)
            self.assertEqual(bo.monta_webshop_order_id, "QA-S10-SHORT-1-EXTRA1")
            posts_after_extra = len([c for c in self.http_calls if c["method"] == "POST"])
            self.assertEqual(posts_after_extra, posts_before + 1)
            bo.action_send_renewal_to_monta()
            self.assertEqual(len([c for c in self.http_calls if c["method"] == "POST"]), posts_after_extra)

            # 2. Manual backorder on a CHANGED delivery (Adjustment 2) is also marked not pushable!
            so_mc, pk_mc = self._make_order_and_picking("QA-S10-MANCHG", [(self.prod_tr1000, 4.0)])
            pk_mc.action_push_to_monta()
            pk_mc.sudo().write({"monta_order_changed": True})
            pk_mc.move_ids[0].sudo().quantity = 2.0
            res_mc = pk_mc.sudo().button_validate()
            if isinstance(res_mc, dict) and res_mc.get("res_model") == "stock.backorder.confirmation":
                self.env["stock.backorder.confirmation"].sudo().with_context(res_mc.get("context") or {}).create({
                    "pick_ids": [(4, pk_mc.id)],
                }).process()
            mc_bo = so_mc.picking_ids.filtered(lambda p: p.backorder_id.id == pk_mc.id)
            self.assertEqual(len(mc_bo), 1)
            self.assertTrue(mc_bo.monta_block_auto_push_backorder)

            # 3. Manual backorder made by a person on a NORMAL delivery stays pushable (unchanged)
            so_mn, pk_mn = self._make_order_and_picking("QA-S10-MANNORM", [(self.prod_tr1000, 4.0)])
            pk_mn.move_ids[0].sudo().quantity = 2.0
            res_mn = pk_mn.sudo().button_validate()
            if isinstance(res_mn, dict) and res_mn.get("res_model") == "stock.backorder.confirmation":
                self.env["stock.backorder.confirmation"].sudo().with_context(res_mn.get("context") or {}).create({
                    "pick_ids": [(4, pk_mn.id)],
                }).process()
            mn_bo = so_mn.picking_ids.filtered(lambda p: p.backorder_id.id == pk_mn.id)
            self.assertEqual(len(mn_bo), 1)
            self.assertFalse(mn_bo.monta_block_auto_push_backorder)

            # 4. Old delivery without monta_sent_lines_json: no changed flag, backorder at close still not pushable
            so_old, pk_old = self._make_order_and_picking("QA-S10-OLD", [(self.prod_tr1000, 5.0)])
            pk_old.sudo().write({"monta_pushed": True, "monta_push_state": "sent", "monta_sent_lines_json": False})
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-TR1000W": 2})) if "/colli" in str(p) else (200, {})
            )
            self.assertTrue(pk_old._monta_validate_on_shipped_confirmation(webshop_order_id=so_old.name, meta={}))
            self.mock_http_handler = None
            self.assertFalse(pk_old.monta_order_changed)
            old_bo = so_old.picking_ids.filtered(lambda p: p.backorder_id.id == pk_old.id)
            self.assertEqual(len(old_bo), 1)
            self.assertTrue(old_bo.monta_block_auto_push_backorder)

        def test_real_04_change_back_subscription_next_renewal_and_uom_switch(self):
            # 1. Change and change back: 1 note each, flag removed, closes normally
            so_cb, pk_cb = self._make_order_and_picking("QA-S10-CB", [(self.prod_ml250, 2.0)])
            pk_cb.action_push_to_monta()
            msgs_0 = pk_cb.message_ids
            pk_cb._monta_check_and_record_order_change(
                order_payload={"Lines": [{"Sku": "QA-S10-ML1000W", "OrderedQuantity": 1}]}
            )
            self.assertTrue(pk_cb.monta_order_changed)
            chg_msgs_1 = (pk_cb.message_ids - msgs_0).filtered(lambda m: "Monta changed" in (m.body or ""))
            self.assertEqual(len(chg_msgs_1), 1)

            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-ML250W": 2})) if "/colli" in str(p) else (200, {})
            )
            meta_back = {"status_raw": json.dumps({"order": {"Lines": [{"Sku": "QA-S10-ML250W", "OrderedQuantity": 2}]}})}
            self.assertTrue(pk_cb._monta_validate_on_shipped_confirmation(webshop_order_id=so_cb.name, meta=meta_back))
            self.mock_http_handler = None
            self.assertEqual(pk_cb.state, "done")
            self.assertFalse(pk_cb.monta_order_changed)
            chg_msgs_2 = (pk_cb.message_ids - msgs_0).filtered(lambda m: "Monta changed" in (m.body or ""))
            self.assertEqual(len(chg_msgs_2), 2)

            # 2. Subscription renewal with replaced product -> next renewal is sent normally!
            prod_sub = self._make_product("QA S10 Sub 250g", "QA-S10-SUB250", weight=0.25, recurring=True)
            self.env["stock.quant"].sudo()._update_available_quantity(prod_sub, self.stock_loc, 50.0)
            so_sub, pk_r1 = self._make_order_and_picking(
                "QA-S10-SUB-1", [(prod_sub, 1.0)], is_sub=True, is_renewal=True, inv_name="INV/R1"
            )
            self.assertTrue(pk_r1.with_context(monta_create_delivery=True).action_push_to_monta())
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-ML1000W": 1})) if "/colli" in str(p) else (200, {"OrderId": "M-SUB"})
            )
            self.assertFalse(pk_r1._monta_validate_on_shipped_confirmation(webshop_order_id=pk_r1.monta_webshop_order_id, meta={}))
            self.mock_http_handler = None
            self.assertTrue(pk_r1.monta_order_changed)
            self.assertNotEqual(pk_r1.state, "done")

            # Next renewal picking on the same subscription -> sent normally!
            grp2 = self.env["procurement.group"].sudo().create({"name": "QA-S10-SUB-R2", "sale_id": so_sub.id})
            pk_r2 = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "sale_id": so_sub.id,
                "group_id": grp2.id,
                "origin": f"{so_sub.name} (Subscription Renewal - INV/R2)",
                "move_ids": [Command.create({
                    "name": prod_sub.display_name,
                    "product_id": prod_sub.id,
                    "product_uom_qty": 1.0,
                    "product_uom": prod_sub.uom_id.id,
                    "location_id": self.stock_loc.id,
                    "location_dest_id": self.customer_loc.id,
                    "group_id": grp2.id,
                    "sale_line_id": so_sub.order_line[0].id,
                })],
            })
            pk_r2.sudo().with_context(monta_skip_push=True).action_confirm()
            self.assertTrue(pk_r2.with_context(monta_skip_push=False, monta_create_delivery=True).action_push_to_monta())
            self.assertTrue(pk_r2.monta_pushed)

            # 3. UoM conversion: normal order payload identical ON vs OFF; FDS100 (100 Sachet of Box of 600) blocked + ticket
            uom_cat = self.env["uom.category"].sudo().create({"name": "QA S10 Sachet Category"})
            uom_sachet = self.env["uom.uom"].sudo().create({
                "name": "QA Sachet",
                "category_id": uom_cat.id,
                "uom_type": "reference",
                "factor": 1.0,
                "rounding": 1.0,
            })
            uom_box600 = self.env["uom.uom"].sudo().create({
                "name": "QA Box of 600",
                "category_id": uom_cat.id,
                "uom_type": "bigger",
                "factor_inv": 600.0,
                "rounding": 1.0,
            })
            prod_fds600 = self._make_product("QA S10 FDS600", "QA-S10-FDS600", weight=6.0, uom=uom_box600)
            self.env["stock.quant"].sudo()._update_available_quantity(prod_fds600, self.stock_loc, 10.0)

            # Phantom BoM kit FDS100 = 100 Sachet of FDS600 (Box of 600)
            prod_fds100 = self._make_product("QA S10 Kit FDS100", "QA-S10-FDS100", weight=1.0)
            self.env["mrp.bom"].sudo().create({
                "product_tmpl_id": prod_fds100.product_tmpl_id.id,
                "product_id": prod_fds100.id,
                "product_qty": 1.0,
                "type": "phantom",
                "company_id": self.company.id,
                "bom_line_ids": [Command.create({
                    "product_id": prod_fds600.id,
                    "product_qty": 100.0,
                    "product_uom_id": uom_sachet.id,
                })],
            })

            # Normal order payload exact same ON vs OFF
            so_norm, pk_norm = self._make_order_and_picking("QA-S10-NORM", [(self.prod_tr1000, 2.0)])
            self.cfg.write({"convert_uom_and_check_whole_qty": False})
            p_off = pk_norm._monta_prepare_payload(so_norm, so_norm.name)
            self.cfg.write({"convert_uom_and_check_whole_qty": True})
            p_on = pk_norm._monta_prepare_payload(so_norm, so_norm.name)
            self.assertEqual(p_off, p_on)

            # Non-whole on picking (100 Sachet of Box of 600) -> blocked, error + Step 5 ticket, zero POST
            so_u, pk_u = self._make_order_and_picking("QA-S10-UOM-BAD", [(prod_fds600, 100.0, uom_sachet)])
            posts_before = len([c for c in self.http_calls if c["method"] == "POST"])
            mail_before = self.env["mail.mail"].sudo().search_count([])
            self.assertFalse(pk_u.action_push_to_monta())
            self.assertEqual(len([c for c in self.http_calls if c["method"] == "POST"]), posts_before)
            self.assertEqual(pk_u.monta_push_state, "error")
            self.assertIn("not a whole number", (pk_u.monta_push_error or "").lower())
            if "helpdesk.ticket" in self.env and self.cfg.support_ticket_team_ref:
                self.assertTrue(pk_u.monta_ticket_id)
                self.assertEqual(pk_u.monta_ticket_kind, "push_uom")
            self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mail_before)
            with self.assertRaises(ValidationError):
                so_u._prepare_monta_lines()

            # Phantom BoM kit FDS100 on sale.order: 1 kit = 100 Sachet = 0.1667 Box -> ValidationError;
            # 6 kits = 600 Sachet = 1 Box -> OrderedQuantity: 1
            so_kit1, _pk_kit1 = self._make_order_and_picking("QA-S10-KIT1", [(prod_fds100, 1.0)])
            with self.assertRaises(ValidationError):
                so_kit1._prepare_monta_lines()
            so_kit6, _pk_kit6 = self._make_order_and_picking("QA-S10-KIT6", [(prod_fds100, 6.0)])
            self.assertEqual(
                so_kit6._prepare_monta_lines(),
                [{"Sku": "QA-S10-FDS600", "OrderedQuantity": 1, "Description": "QA-S10-FDS600"}],
            )

            # Whole conversion directly on picking & SO: 600 Sachet -> 1 Box of 600
            so_uok, pk_uok = self._make_order_and_picking("QA-S10-UOM-OK", [(prod_fds600, 600.0, uom_sachet)])
            self.assertEqual(pk_uok._prepare_monta_lines(), [{"Sku": "QA-S10-FDS600", "OrderedQuantity": 1, "Description": "QA-S10-FDS600"}])
            self.assertEqual(so_uok._prepare_monta_lines(), [{"Sku": "QA-S10-FDS600", "OrderedQuantity": 1, "Description": "QA-S10-FDS600"}])

            # 4. Phantom BoM kit with same product on 2 lines (utils/pack.py seen fix in real Odoo)
            prod_dupkit = self._make_product("QA S10 DupKit", "QA-S10-DUPKIT", weight=0.5)
            self.env["mrp.bom"].sudo().create({
                "product_tmpl_id": prod_dupkit.product_tmpl_id.id,
                "product_id": prod_dupkit.id,
                "product_qty": 1.0,
                "type": "phantom",
                "company_id": self.company.id,
                "bom_line_ids": [
                    Command.create({"product_id": self.prod_ml250.id, "product_qty": 1.0, "product_uom_id": self.prod_ml250.uom_id.id}),
                    Command.create({"product_id": self.prod_ml250.id, "product_qty": 2.0, "product_uom_id": self.prod_ml250.uom_id.id}),
                ],
            })
            so_dk, _pk_dk = self._make_order_and_picking("QA-S10-DUPKIT-SO", [(prod_dupkit, 1.0)])
            self.assertEqual(
                so_dk._prepare_monta_lines(),
                [{"Sku": "QA-S10-ML250W", "OrderedQuantity": 3, "Description": "QA-S10-ML250W"}],
            )

        def test_real_05_disc_non_storable_subscription_renewal_and_normal_so_line(self):
            # Non-storable DISC product (type='consu', is_storable=False) — creates delivery moves, no quants
            disc_vals = {
                "name": "QA S10 Discount",
                "default_code": "DISC",
                "monta_sku": "DISC",
                "type": "consu",
                "list_price": -5.0,
                "weight": 0.0,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                disc_vals["is_storable"] = False
            prod_disc = self.env["product.product"].sudo().create(disc_vals)

            # 1. Replaced product with a DISC line on the order:
            #    stays open, "Use Monta's products" works, NO backorder, SO lines stay the same!
            ml250_before = self._on_hand(self.prod_ml250)
            ml1000_before = self._on_hand(self.prod_ml1000)
            so_dr, pk_dr = self._make_order_and_picking(
                "QA-S10-DISC-REPL", [(self.prod_ml250, 1.0), (prod_disc, 1.0)]
            )
            orig_dr_line_ids = list(so_dr.order_line.ids)
            orig_dr_prods = list(so_dr.order_line.mapped("product_id").ids)
            pk_dr.action_push_to_monta()
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-ML1000W": 1})) if "/colli" in str(p) else (200, {"OrderId": "M-DR"})
            )
            self.assertFalse(pk_dr._monta_validate_on_shipped_confirmation(webshop_order_id=so_dr.name, meta={}))
            self.mock_http_handler = None
            self.assertNotEqual(pk_dr.state, "done")
            self.assertTrue(pk_dr.monta_order_changed)

            wiz_act = pk_dr.with_user(self.inv_manager).action_open_use_monta_products_wizard()
            wiz = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(wiz_act["res_id"])
            self.assertFalse(
                wiz.line_ids.filtered(lambda l: l.product_id.id == prod_disc.id),
                "DISC must NOT be shown as 'Not shipped by Monta' in the wizard",
            )
            wiz.action_confirm()
            self.assertEqual(pk_dr.state, "done")
            self.assertFalse(so_dr.picking_ids.filtered(lambda p: p.backorder_id.id == pk_dr.id), "No backorder created!")
            self.assertEqual(list(so_dr.order_line.ids), orig_dr_line_ids, "Sales order lines stay the same!")
            self.assertEqual(list(so_dr.order_line.mapped("product_id").ids), orig_dr_prods)
            self.assertEqual(self._on_hand(self.prod_ml250), ml250_before)
            self.assertEqual(self._on_hand(self.prod_ml1000), ml1000_before - 1.0)

            # 2. Normal order with a DISC line, Monta reports only the coffee -> closes, NO backorder
            so_dn, pk_dn = self._make_order_and_picking(
                "QA-S10-DISC-NORM", [(self.prod_tr1000, 2.0), (prod_disc, 1.0)]
            )
            pk_dn.action_push_to_monta()
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-TR1000W": 2})) if "/colli" in str(p) else (200, {"OrderId": "M-DN"})
            )
            self.assertTrue(pk_dn._monta_validate_on_shipped_confirmation(webshop_order_id=so_dn.name, meta={}))
            self.mock_http_handler = None
            self.assertEqual(pk_dn.state, "done")
            self.assertFalse(so_dn.picking_ids.filtered(lambda p: p.backorder_id.id == pk_dn.id), "No backorder for DISC!")

            # 3. Real short shipment with a DISC line -> ONE backorder with ONLY the missing coffee (no DISC!)
            so_ds, pk_ds = self._make_order_and_picking(
                "QA-S10-DISC-SHORT", [(self.prod_tr1000, 5.0), (prod_disc, 1.0)]
            )
            pk_ds.action_push_to_monta()
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-TR1000W": 3})) if "/colli" in str(p) else (200, {"OrderId": "M-DS"})
            )
            self.assertTrue(pk_ds._monta_validate_on_shipped_confirmation(webshop_order_id=so_ds.name, meta={}))
            self.mock_http_handler = None
            self.assertEqual(pk_ds.state, "done")
            ds_bos = so_ds.picking_ids.filtered(lambda p: p.backorder_id.id == pk_ds.id)
            self.assertEqual(len(ds_bos), 1)
            self.assertEqual(ds_bos.move_ids.mapped("product_id"), self.prod_tr1000)
            self.assertEqual(ds_bos.move_ids[0].product_uom_qty, 2.0)
            self.assertTrue(ds_bos.monta_block_auto_push_backorder)

            # 4. Old delivery without monta_sent_lines_json, with ML250W + DISC, Monta ships only ML1000W ->
            #    stays open, no changed flag, ML250W stock stays the same
            ml250_before_old = self._on_hand(self.prod_ml250)
            so_do, pk_do = self._make_order_and_picking(
                "QA-S10-DISC-OLD", [(self.prod_ml250, 1.0), (prod_disc, 1.0)]
            )
            pk_do.sudo().write({"monta_pushed": True, "monta_push_state": "sent", "monta_sent_lines_json": False})
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-ML1000W": 1})) if "/colli" in str(p) else (200, {})
            )
            self.assertFalse(pk_do._monta_validate_on_shipped_confirmation(webshop_order_id=so_do.name, meta={}))
            self.mock_http_handler = None
            self.assertNotEqual(pk_do.state, "done")
            self.assertFalse(pk_do.monta_order_changed)
            self.assertEqual(self._on_hand(self.prod_ml250), ml250_before_old)

            # 5. After "Use Monta's products" on a subscription: next renewal invoice & delivery have normal lines
            prod_sub_u = self._make_product("QA S10 Sub UMP 250g", "QA-S10-SUBUMP", weight=0.25, recurring=True)
            prod_sub_u.sudo().write({"invoice_policy": "order"})
            self.env["stock.quant"].sudo()._update_available_quantity(prod_sub_u, self.stock_loc, 50.0)
            so_su, pk_su1 = self._make_order_and_picking(
                "QA-S10-SUB-UMP", [(prod_sub_u, 1.0)], is_sub=True, is_renewal=True, inv_name="INV/SU1"
            )
            orig_su_line_ids = list(so_su.order_line.ids)
            self.assertTrue(pk_su1.with_context(monta_create_delivery=True).action_push_to_monta())
            self.mock_http_handler = lambda m, p, pl: (
                (200, self._colli_body({"QA-S10-ML1000W": 1})) if "/colli" in str(p) else (200, {"OrderId": "M-SU"})
            )
            self.assertFalse(pk_su1._monta_validate_on_shipped_confirmation(webshop_order_id=pk_su1.monta_webshop_order_id, meta={}))
            self.mock_http_handler = None
            self.assertTrue(pk_su1.monta_order_changed)

            wiz_su = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(
                pk_su1.with_user(self.inv_manager).action_open_use_monta_products_wizard()["res_id"]
            )
            wiz_su.action_confirm()
            self.assertEqual(pk_su1.state, "done")
            self.assertEqual(list(so_su.order_line.ids), orig_su_line_ids, "Subscription SO lines must not change")
            self.assertEqual(so_su.order_line.mapped("product_id"), prod_sub_u)

            # Next renewal invoice (from SO) & next renewal delivery have ONLY the normal subscription line
            # Post inv2 WITHOUT monta_skip_push (mock HTTP active) so _post() creates and pushes pk_su2 directly.
            inv2 = so_su.sudo()._create_invoices()
            inv2.sudo().action_post()
            inv2_prods = inv2.invoice_line_ids.filtered(lambda l: l.product_id).mapped("product_id")
            self.assertEqual(inv2_prods, prod_sub_u)
            pk_su2 = so_su.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing" and p.id != pk_su1.id
            )[:1]
            self.assertTrue(pk_su2)
            self.assertEqual(pk_su2.move_ids.mapped("product_id"), prod_sub_u)
            self.assertTrue(pk_su2.monta_pushed)

            # 6. A normal sales order line can still be created and removed as before
            so_draft = self.env["sale.order"].sudo().create({
                "name": "QA-S10-NORMAL-SOL",
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
            })
            sol_new = self.env["sale.order.line"].sudo().create({
                "order_id": so_draft.id,
                "product_id": self.prod_ml250.id,
                "product_uom_qty": 2.0,
                "price_unit": 15.0,
            })
            self.assertTrue(sol_new.exists())
            self.assertIn(sol_new.id, so_draft.order_line.ids)
            sol_new.sudo().unlink()
            self.assertFalse(sol_new.exists())
            self.assertFalse(so_draft.order_line)

            # 7. Operation type with create_backorder='always' stops before validating with UserError
            always_type = self.warehouse.out_type_id.sudo().copy({
                "name": "QA Step10 Always Backorder",
                "sequence_code": "QAS10ALW",
                "create_backorder": "always",
            })
            so_alw, pk_alw = self._make_order_and_picking("QA-S10-ALWAYS-BO", [(self.prod_ml250, 1.0)])
            pk_alw.sudo().write({
                "picking_type_id": always_type.id,
                "monta_order_changed": True,
                "monta_actual_lines_json": json.dumps({"QA-S10-ML1000W": 1.0}),
            })
            wiz_alw = self.env["monta.use.monta.products.wizard"].with_user(self.inv_manager).browse(
                pk_alw.with_user(self.inv_manager).action_open_use_monta_products_wizard()["res_id"]
            )
            with self.assertRaises(UserError):
                wiz_alw.action_confirm()
            self.assertNotEqual(pk_alw.state, "done")
