# -*- coding: utf-8 -*-
"""
Step 11 (Issues 5 & 12) Verification Suite — Stock Drift, Conflict Warning,
Default Settings Safety, Bundles Import, and Separate Jobs.

Runs BOTH:
  1. Local unit & static tests (`python3 -m unittest tests/test_step11_stock_and_bundles.py`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step11`)
"""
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
class _Step11StaticMixin:
    def test_static_01_commit1_views_and_defaults(self):
        for rel in (
            "views/monta_config_views.xml",
            "views/monta_stock_diff_views.xml",
            "data/monta_stock_diff_cron.xml",
            "data/monta_subscription_sync_cron.xml",
        ):
            ET.parse(os.path.join(ROOT_DIR, rel))

        with open(os.path.join(ROOT_DIR, "views/monta_config_views.xml"), "r", encoding="utf-8") as fh:
            cfg_xml = fh.read()
        self.assertIn("monta_stock_sync_conflict_warning", cfg_xml)
        self.assertIn("Stock sync and delivery booking are both ON. Stock can be counted twice.", cfg_xml)
        self.assertNotIn("stock_sync_enabled", cfg_xml, "Must never reference stock_sync_enabled in XML view")
        self.assertIn("stock_diff_enable", cfg_xml)

        with open(os.path.join(ROOT_DIR, "models/monta_config.py"), "r", encoding="utf-8") as fh:
            cfg_py = fh.read()
        self.assertIn('"stock_sync_enabled" in self._fields', cfg_py)
        # Ensure stock_sync_enabled is not listed inside @api.depends(...)
        depends_idx = cfg_py.find("def _compute_monta_stock_sync_conflict_warning")
        self.assertGreater(depends_idx, 0)
        depends_block = cfg_py[max(0, depends_idx - 250):depends_idx]
        self.assertNotIn("stock_sync_enabled", depends_block)
        self.assertIn('default="2026-11-30 23:00:00"', cfg_py)

        # Verify stock_diff_enable defaults to False and inbound_restrict_manual_edit defaults to False
        sd_idx = cfg_py.find("stock_diff_enable = fields.Boolean")
        self.assertGreater(sd_idx, 0)
        self.assertIn("default=False", cfg_py[sd_idx:sd_idx + 220])
        ir_idx = cfg_py.find("inbound_restrict_manual_edit = fields.Boolean")
        self.assertGreater(ir_idx, 0)
        self.assertIn("default=False", cfg_py[ir_idx:ir_idx + 220])

        with open(os.path.join(ROOT_DIR, "views/monta_stock_diff_views.xml"), "r", encoding="utf-8") as fh:
            sd_xml = fh.read()
        self.assertIn("explained_qty", sd_xml)
        self.assertIn("unexplained_diff_qty", sd_xml)
        self.assertIn("explained_detail", sd_xml)

    def test_static_02_stock_diff_never_writes_quant(self):
        with open(os.path.join(ROOT_DIR, "models/monta_stock_diff.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        for forbidden in (
            'env["stock.quant"].create',
            "env['stock.quant'].create",
            ".action_apply_inventory",
            "_update_available_quantity",
            ".button_validate(",
            "inventory_quantity",
        ):
            self.assertNotIn(forbidden, src)


# ==============================================================================
# Local Unit Tests (no real Odoo required)
# ==============================================================================
if not HAS_ODOO:
    class _MiniStockDiffSim:
        """Minimal pure-Python replica of monta.stock.diff explained calculation for local verification."""

        @staticmethod
        def compute_explained(
            odoo_qty,
            monta_qty,
            open_shipped_out=0.0,
            open_bun_out=0.0,
            done_unshipped_14d=0.0,
            done_unshipped_older=0.0,
            unbooked_in=0.0,
            std_cost=10.0,
            pct_thresh=5.0,
            eur_thresh=250.0,
        ):
            diff_qty = odoo_qty - monta_qty
            explained_qty = open_shipped_out + open_bun_out - done_unshipped_14d - unbooked_in
            unexplained_qty = diff_qty - explained_qty
            unexplained_eur = unexplained_qty * std_cost
            if abs(unexplained_qty) < 1e-6:
                unexplained_pct = 0.0
            elif abs(monta_qty) > 1e-6:
                unexplained_pct = round(abs(unexplained_qty) / abs(monta_qty) * 100.0, 2)
            else:
                unexplained_pct = 100.0
            exceeds = (abs(unexplained_qty) >= 1e-6) and (
                unexplained_pct > pct_thresh or abs(unexplained_eur) > eur_thresh
            )
            parts = []
            if open_shipped_out > 1e-6:
                parts.append(f"Open shipped deliveries: +{open_shipped_out:g}")
            if open_bun_out > 1e-6:
                parts.append(f"Open BUN/portal: +{open_bun_out:g}")
            if done_unshipped_14d > 1e-6:
                parts.append(f"Done unshipped (<=14d): -{done_unshipped_14d:g}")
            if unbooked_in > 1e-6:
                parts.append(f"Unbooked receipts: -{unbooked_in:g}")
            if done_unshipped_older > 1e-6:
                parts.append(f"Older done unshipped (>14d, not counted): -{done_unshipped_older:g}")
            return {
                "diff_qty": diff_qty,
                "explained_qty": explained_qty,
                "unexplained_diff_qty": unexplained_qty,
                "unexplained_diff_pct": unexplained_pct,
                "unexplained_diff_eur": unexplained_eur,
                "exceeds_threshold": exceeds,
                "explained_detail": " | ".join(parts) if parts else False,
            }

    class TestStep11Commit1Local(_Step11StaticMixin, unittest.TestCase):
        def test_local_conflict_banner_logic(self):
            def compute_banner(fields_dict, rec):
                has_field = "stock_sync_enabled" in fields_dict
                stock_on = bool(getattr(rec, "stock_sync_enabled", False)) if has_field else False
                booking_on = bool(
                    rec.validate_only_on_monta_shipped
                    or rec.bun_import_enable
                    or rec.portal_import_enable
                    or rec.inbound_receipt_sync_enable
                )
                return stock_on and booking_on

            base = SimpleNamespace(
                validate_only_on_monta_shipped=False,
                bun_import_enable=False,
                portal_import_enable=False,
                inbound_receipt_sync_enable=False,
                stock_sync_enabled=True,
            )
            # Without stock_sync_enabled in _fields -> always False
            base.validate_only_on_monta_shipped = True
            self.assertFalse(compute_banner({}, base))
            # With stock_sync_enabled in _fields and True -> True for each of the 4 switches
            for flag in (
                "validate_only_on_monta_shipped",
                "bun_import_enable",
                "portal_import_enable",
                "inbound_receipt_sync_enable",
            ):
                r = SimpleNamespace(
                    validate_only_on_monta_shipped=False,
                    bun_import_enable=False,
                    portal_import_enable=False,
                    inbound_receipt_sync_enable=False,
                    stock_sync_enabled=True,
                )
                setattr(r, flag, True)
                self.assertTrue(compute_banner({"stock_sync_enabled": True}, r), flag)
                r.stock_sync_enabled = False
                self.assertFalse(compute_banner({"stock_sync_enabled": True}, r), flag)

        def test_local_stock_diff_four_explained_cases(self):
            # Case 1 (Step 3 ON): open delivery shipped by Monta -> Odoo 100, Monta 98, explained +2
            c1 = _MiniStockDiffSim.compute_explained(odoo_qty=100, monta_qty=98, open_shipped_out=2)
            self.assertEqual(c1["diff_qty"], 2)
            self.assertEqual(c1["explained_qty"], 2)
            self.assertEqual(c1["unexplained_diff_qty"], 0)
            self.assertFalse(c1["exceeds_threshold"])

            # Case 2a (Step 3 OFF, <=14d): done delivery not shipped yet -> Odoo 98, Monta 100, explained -2
            c2a = _MiniStockDiffSim.compute_explained(odoo_qty=98, monta_qty=100, done_unshipped_14d=2)
            self.assertEqual(c2a["diff_qty"], -2)
            self.assertEqual(c2a["explained_qty"], -2)
            self.assertEqual(c2a["unexplained_diff_qty"], 0)
            self.assertFalse(c2a["exceeds_threshold"])

            # Case 2b (Step 3 OFF, >14d): NOT counted as explained, shown in detail -> alarms
            c2b = _MiniStockDiffSim.compute_explained(odoo_qty=90, monta_qty=100, done_unshipped_older=10)
            self.assertEqual(c2b["diff_qty"], -10)
            self.assertEqual(c2b["explained_qty"], 0)
            self.assertEqual(c2b["unexplained_diff_qty"], -10)
            self.assertTrue(c2b["exceeds_threshold"])
            self.assertIn("Older done unshipped (>14d, not counted): -10", c2b["explained_detail"])

            # Case 3 (Open BUN/Portal): Odoo 100, Monta 96, open BUN 4 -> explained +4
            c3 = _MiniStockDiffSim.compute_explained(odoo_qty=100, monta_qty=96, open_bun_out=4)
            self.assertEqual(c3["diff_qty"], 4)
            self.assertEqual(c3["explained_qty"], 4)
            self.assertEqual(c3["unexplained_diff_qty"], 0)
            self.assertFalse(c3["exceeds_threshold"])

            # Case 4 (Unbooked receipts): Odoo 100, Monta 150, unbooked receipt 50 -> explained -50
            c4 = _MiniStockDiffSim.compute_explained(odoo_qty=100, monta_qty=150, unbooked_in=50)
            self.assertEqual(c4["diff_qty"], -50)
            self.assertEqual(c4["explained_qty"], -50)
            self.assertEqual(c4["unexplained_diff_qty"], 0)
            self.assertFalse(c4["exceeds_threshold"])

            # Genuine drift after accounting for explained: Odoo 100, Monta 80, open shipped 2 -> unexplained +18 -> alarm
            c5 = _MiniStockDiffSim.compute_explained(odoo_qty=100, monta_qty=80, open_shipped_out=2)
            self.assertEqual(c5["diff_qty"], 20)
            self.assertEqual(c5["explained_qty"], 2)
            self.assertEqual(c5["unexplained_diff_qty"], 18)
            self.assertTrue(c5["exceeds_threshold"])


# ==============================================================================
# Real Odoo 18 TransactionCase Suite (tagged monta_step11)
# ==============================================================================
if HAS_ODOO:
    from odoo import Command, fields
    from odoo.exceptions import UserError
    from odoo.tests.common import TransactionCase, tagged

    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step11")
    class TestStep11StockConflictDiffAndDefaults(_Step11StaticMixin, TransactionCase):

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.cfg = self.env["monta.config"].sudo().get_singleton()
            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.monta_loc = self.env["stock.location"].sudo().create({
                "name": "Monta/Stock Test 11",
                "usage": "internal",
                "location_id": self.warehouse.view_location_id.id,
                "company_id": self.company.id,
            })
            self.cust_loc = self.env.ref("stock.stock_location_customers")
            self.supp_loc = self.env.ref("stock.stock_location_suppliers")

            self.bun_picking_type = self.env["stock.picking.type"].sudo().create({
                "name": "BUN Outgoing Test 11",
                "code": "outgoing",
                "sequence_code": "BUN11",
                "warehouse_id": self.warehouse.id,
                "default_location_src_id": self.monta_loc.id,
                "default_location_dest_id": self.cust_loc.id,
                "company_id": self.company.id,
            })
            self.partner = self.env["res.partner"].sudo().create({
                "name": "Test Customer 11",
                "company_id": self.company.id,
            })

            prod_vals = {
                "name": "Test Coffee 1kg Step11",
                "default_code": "TEST-S11-1KG",
                "monta_primary": True,
                "list_price": 25.0,
                "standard_price": 10.0,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                prod_vals.update({"type": "consu", "is_storable": True})
            else:
                prod_vals["type"] = "product"
            self.product = self.env["product.product"].sudo().create(prod_vals)

            # Reset config to safe defaults + route filter OFF
            self.cfg.write({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "test_user",
                "password": "test_password",
                "enable_route_filter": False,
                "allowed_company_ids": [Command.set([self.company.id])],
                "bun_company_id": self.company.id,
                "bun_location_id": self.monta_loc.id,
                "bun_picking_type_id": self.bun_picking_type.id,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "validate_only_on_monta_shipped": False,
                "use_fixed_renewal_order_id": False,
                "require_accepted_payment": False,
                "enable_error_classification_and_tickets": False,
                "enable_returned_parcel_tickets": False,
                "use_improved_address_split": False,
                "convert_uom_and_check_whole_qty": False,
                "home_delivery_only": False,
                "inbound_enable": False,
                "inbound_receipt_sync_enable": False,
                "inbound_restrict_manual_edit": False,
                "stock_diff_enable": False,
                "bun_import_enable": False,
                "portal_import_enable": False,
            })

        def _set_on_hand(self, product, qty):
            current = self.env["monta.outbound.import.service"].sudo()._get_on_hand_at_location(
                product, self.monta_loc
            )
            delta = qty - current
            if abs(delta) > 1e-6:
                q = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                    "product_id": product.id,
                    "location_id": self.monta_loc.id,
                    "inventory_quantity": qty,
                })
                q.action_apply_inventory()

        def _mock_monta_products(self, sku, stock_all):
            payload = {
                "Products": [
                    {
                        "Product": {
                            "Sku": sku,
                            "Stock": {
                                "StockAll": stock_all,
                                "StockInWarehouse": stock_all,
                                "StockReserved": 0,
                                "StockInTransit": 0,
                                "StockQuarantaine": 0,
                                "StockBlocked": 0,
                            },
                        }
                    }
                ]
            }

            def _fake(self_client, order, method, path, payload_arg=None, headers=None):
                if path.startswith("products?page=0"):
                    return 200, payload
                return 200, {"Products": []}

            return _fake

        # ------------------------------------------------------------------
        # A.2: Red warning banner logic
        # ------------------------------------------------------------------
        def test_01_stock_sync_conflict_warning_computed_safely(self):
            # When monta_stock_sync is not installed (or stock_sync_enabled is False), warning is False
            self.cfg.write({"validate_only_on_monta_shipped": True})
            self.cfg.invalidate_recordset(["monta_stock_sync_conflict_warning"])
            if "stock_sync_enabled" not in self.cfg._fields:
                self.assertFalse(self.cfg.monta_stock_sync_conflict_warning)
            else:
                self.cfg.write({"stock_sync_enabled": False})
                self.cfg.invalidate_recordset(["monta_stock_sync_conflict_warning"])
                self.assertFalse(self.cfg.monta_stock_sync_conflict_warning)

                self.cfg.write({"stock_sync_enabled": True})
                self.cfg.invalidate_recordset(["monta_stock_sync_conflict_warning"])
                self.assertTrue(self.cfg.monta_stock_sync_conflict_warning)
                # Never auto-disables any switch
                self.assertTrue(self.cfg.validate_only_on_monta_shipped)
                self.assertTrue(self.cfg.stock_sync_enabled)

        # ------------------------------------------------------------------
        # B.1 & B.3: Report-only, switch OFF, missing location skipped
        # ------------------------------------------------------------------
        def test_02_nightly_stock_diff_switch_off_and_missing_location(self):
            calls = []

            def _track(self_client, order, method, path, payload=None, headers=None):
                calls.append((method, path))
                return 200, {"Products": []}

            with patch.object(MontaClient, "request", autospec=True, side_effect=_track):
                # Cron does nothing while stock_diff_enable is OFF
                self.cfg.write({"stock_diff_enable": False})
                self.env["monta.stock.diff"].sudo()._cron_run_nightly_stock_diff()
                self.assertEqual(len(calls), 0)

                # When bun_location_id is empty, skips cleanly (no warehouse fallback, no HTTP)
                self.cfg.write({"stock_diff_enable": True, "bun_location_id": False})
                res = self.env["monta.stock.diff"].sudo().run_stock_diff_check()
                self.assertEqual(res["checked"], 0)
                self.assertEqual(len(calls), 0)

        # ------------------------------------------------------------------
        # B.2: All 4 explained cases + >14d done unshipped + zero quant write
        # ------------------------------------------------------------------
        def test_03_stock_diff_all_four_explained_cases_and_no_quant_write(self):
            Picking = self.env["stock.picking"].sudo()
            StockDiff = self.env["monta.stock.diff"].sudo()
            now = fields.Datetime.now()

            # Case 1 (Step 3 ON): Odoo=100, Monta=98, open shipped delivery=2 -> unexplained=0, no alarm
            self._set_on_hand(self.product, 100.0)
            p_open_shipped = Picking.with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "partner_id": self.partner.id,
                "location_id": self.monta_loc.id,
                "location_dest_id": self.cust_loc.id,
                "company_id": self.company.id,
                "monta_pushed": True,
                "monta_status_group": "in_transit",
                "monta_shipped_at": now - timedelta(hours=2),
                "move_ids": [Command.create({
                    "name": self.product.name,
                    "product_id": self.product.id,
                    "product_uom_qty": 2.0,
                    "product_uom": self.product.uom_id.id,
                    "location_id": self.monta_loc.id,
                    "location_dest_id": self.cust_loc.id,
                    "company_id": self.company.id,
                })],
            })
            p_open_shipped.with_context(monta_skip_push=True).action_confirm()

            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=self._mock_monta_products("TEST-S11-1KG", 98.0),
            ):
                s1 = StockDiff.run_stock_diff_check()
                self.assertEqual(s1["alerts"], 0)
                row1 = StockDiff.search([("sku", "=", "TEST-S11-1KG")], limit=1)
                self.assertAlmostEqual(row1.diff_qty, 2.0, places=2)
                self.assertAlmostEqual(row1.explained_qty, 2.0, places=2)
                self.assertAlmostEqual(row1.unexplained_diff_qty, 0.0, places=2)
                self.assertFalse(row1.exceeds_threshold)
                # Quant untouched
                after_q = self.env["monta.outbound.import.service"].sudo()._get_on_hand_at_location(
                    self.product, self.monta_loc
                )
                self.assertAlmostEqual(after_q, 100.0, places=2)

            p_open_shipped.with_context(monta_skip_cancel_api=True).action_cancel()

            # Case 2a (Step 3 OFF, <=14d): done outgoing pushed, NOT shipped -> Odoo=98, Monta=100, explained=-2
            p_done_recent = Picking.with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "partner_id": self.partner.id,
                "location_id": self.monta_loc.id,
                "location_dest_id": self.cust_loc.id,
                "company_id": self.company.id,
                "monta_pushed": True,
                "monta_status_group": "processing",
                "monta_shipped_at": False,
                "move_ids": [Command.create({
                    "name": self.product.name,
                    "product_id": self.product.id,
                    "product_uom_qty": 2.0,
                    "product_uom": self.product.uom_id.id,
                    "location_id": self.monta_loc.id,
                    "location_dest_id": self.cust_loc.id,
                    "company_id": self.company.id,
                })],
            })
            p_done_recent.with_context(monta_skip_push=True).action_confirm()
            p_done_recent.move_ids.write({"quantity": 2.0})
            p_done_recent.with_context(skip_backorder=True, monta_skip_push=True).button_validate()
            # Odoo on-hand is now 98
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=self._mock_monta_products("TEST-S11-1KG", 100.0),
            ):
                s2a = StockDiff.run_stock_diff_check()
                self.assertEqual(s2a["alerts"], 0)
                row2a = StockDiff.search([("sku", "=", "TEST-S11-1KG")], limit=1)
                self.assertAlmostEqual(row2a.diff_qty, -2.0, places=2)
                self.assertAlmostEqual(row2a.explained_qty, -2.0, places=2)
                self.assertAlmostEqual(row2a.unexplained_diff_qty, 0.0, places=2)
                self.assertFalse(row2a.exceeds_threshold)

            # Case 2b (Step 3 OFF, >14d): backdate done picking to 20 days ago -> NOT counted, shown in detail
            old_dt = now - timedelta(days=20)
            self.env.cr.execute(
                "UPDATE stock_picking SET date_done=%s, monta_last_push=%s WHERE id=%s",
                (old_dt, old_dt, p_done_recent.id),
            )
            p_done_recent.invalidate_recordset(["date_done", "monta_last_push"])
            # Make Monta=108 so unexplained=-10 (>5% threshold)
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=self._mock_monta_products("TEST-S11-1KG", 108.0),
            ):
                s2b = StockDiff.run_stock_diff_check()
                self.assertEqual(s2b["alerts"], 1)
                row2b = StockDiff.search([("sku", "=", "TEST-S11-1KG")], limit=1)
                self.assertAlmostEqual(row2b.explained_qty, 0.0, places=2)
                self.assertAlmostEqual(row2b.unexplained_diff_qty, -10.0, places=2)
                self.assertTrue(row2b.exceeds_threshold)
                self.assertIn("Older done unshipped (>14d, not counted): -2", row2b.explained_detail or "")

            # Clear p_done_recent from unshipped pool by marking delivered
            p_done_recent.write({"monta_status_group": "delivered"})

            # Case 3 (Open BUN/Portal): Odoo=98, Monta=94, open BUN=4 -> explained=+4, unexplained=0
            p_open_bun = Picking.with_context(monta_skip_push=True).create({
                "picking_type_id": self.bun_picking_type.id,
                "partner_id": self.partner.id,
                "location_id": self.monta_loc.id,
                "location_dest_id": self.cust_loc.id,
                "company_id": self.company.id,
                "monta_bun_import": True,
                "monta_webshop_order_id": "BUN-OPEN-S11",
                "move_ids": [Command.create({
                    "name": self.product.name,
                    "product_id": self.product.id,
                    "product_uom_qty": 4.0,
                    "product_uom": self.product.uom_id.id,
                    "location_id": self.monta_loc.id,
                    "location_dest_id": self.cust_loc.id,
                    "company_id": self.company.id,
                })],
            })
            p_open_bun.with_context(monta_skip_push=True).action_confirm()
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=self._mock_monta_products("TEST-S11-1KG", 94.0),
            ):
                s3 = StockDiff.run_stock_diff_check()
                self.assertEqual(s3["alerts"], 0)
                row3 = StockDiff.search([("sku", "=", "TEST-S11-1KG")], limit=1)
                self.assertAlmostEqual(row3.diff_qty, 4.0, places=2)
                self.assertAlmostEqual(row3.explained_qty, 4.0, places=2)
                self.assertAlmostEqual(row3.unexplained_diff_qty, 0.0, places=2)
                self.assertFalse(row3.exceeds_threshold)
            p_open_bun.with_context(monta_skip_cancel_api=True).action_cancel()

            # Case 4 (Unbooked Monta receipt): Odoo=98, Monta=148, unbooked receipt=50 -> explained=-50, unexplained=0
            self.env["monta.inbound.event"].sudo().create({
                "monta_inbound_id": 9911001,
                "inbound_type": "Inbound",
                "sku": "TEST-S11-1KG",
                "quantity": 50.0,
                "product_id": self.product.id,
                "quarantaine": False,
                "state": "needs_review",
            })
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=self._mock_monta_products("TEST-S11-1KG", 148.0),
            ):
                s4 = StockDiff.run_stock_diff_check()
                self.assertEqual(s4["alerts"], 0)
                row4 = StockDiff.search([("sku", "=", "TEST-S11-1KG")], limit=1)
                self.assertAlmostEqual(row4.diff_qty, -50.0, places=2)
                self.assertAlmostEqual(row4.explained_qty, -50.0, places=2)
                self.assertAlmostEqual(row4.unexplained_diff_qty, 0.0, places=2)
                self.assertFalse(row4.exceeds_threshold)

        # ------------------------------------------------------------------
        # inbound_restrict_manual_edit gated by inbound_receipt_sync_enable
        # ------------------------------------------------------------------
        def test_04_inbound_manual_edit_not_blocked_when_receipt_sync_off(self):
            basic_user = self.env["res.users"].sudo().create({
                "name": "Warehouse Clerk Step11",
                "login": "clerk_step11_test",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("stock.group_stock_user").id,
                ])],
            })
            in_pick = self.env["stock.picking"].sudo().with_context(monta_automated_inbound=True).create({
                "picking_type_id": self.warehouse.in_type_id.id,
                "partner_id": self.partner.id,
                "location_id": self.supp_loc.id,
                "location_dest_id": self.monta_loc.id,
                "company_id": self.company.id,
                "move_ids": [Command.create({
                    "name": self.product.name,
                    "product_id": self.product.id,
                    "product_uom_qty": 5.0,
                    "product_uom": self.product.uom_id.id,
                    "location_id": self.supp_loc.id,
                    "location_dest_id": self.monta_loc.id,
                    "company_id": self.company.id,
                })],
            })
            in_pick.action_confirm()

            # Even if inbound_restrict_manual_edit=True, when inbound_receipt_sync_enable=False
            # regular warehouse users must NOT be blocked
            self.cfg.write({
                "inbound_receipt_sync_enable": False,
                "inbound_restrict_manual_edit": True,
            })
            in_pick.move_ids.with_user(basic_user).write({"quantity": 5.0})
            in_pick.with_user(basic_user).with_context(skip_backorder=True).button_validate()
            self.assertEqual(in_pick.state, "done")

        # ------------------------------------------------------------------
        # E: Clean DB with all default settings -> every Monta cron is safe
        # ------------------------------------------------------------------
        def test_05_all_default_settings_every_monta_cron_clean_run(self):
            http_mutating = []

            def _fake_http(self_client, order, method, path, payload=None, headers=None):
                if (method or "").upper() in ("POST", "PUT", "DELETE"):
                    http_mutating.append((method, path))
                return 200, {}

            # Snapshot counts before running every Monta cron
            SO = self.env["sale.order"].sudo()
            PK = self.env["stock.picking"].sudo()
            Mail = self.env["mail.mail"].sudo()
            Quant = self.env["stock.quant"].sudo()
            has_ticket = "helpdesk.ticket" in self.env

            so_before = SO.search_count([])
            pk_before = PK.search_count([])
            mail_before = Mail.search_count([])
            quant_before = sum(Quant.search([]).mapped("quantity"))
            ticket_before = self.env["helpdesk.ticket"].sudo().search_count([]) if has_ticket else 0

            with patch.object(MontaClient, "request", autospec=True, side_effect=_fake_http):
                # Run every Monta cron method once (clean DB, no pending records, all switches OFF)
                SO.cron_monta_sync_status(batch_limit=200)
                PK._cron_monta_process_pending_pushes()
                PK._cron_monta_alert_unshipped_2d()
                self.env["monta.stock.diff"].sudo()._cron_run_nightly_stock_diff()
                self.env["monta.outbound.import.service"].sudo().run_outbound_import()
                self.env["monta.inbound.receipt.service"].sudo().run_inbound_receipt_sync()
                self.env["monta.confirmation.retry"].sudo().process_due_retries()

            self.assertEqual(http_mutating, [], "No POST/PUT/DELETE allowed with all default switches OFF")
            self.assertEqual(SO.search_count([]), so_before)
            self.assertEqual(PK.search_count([]), pk_before)
            self.assertEqual(Mail.search_count([]), mail_before)
            self.assertAlmostEqual(sum(Quant.search([]).mapped("quantity")), quant_before, places=4)
            if has_ticket:
                self.assertEqual(self.env["helpdesk.ticket"].sudo().search_count([]), ticket_before)

