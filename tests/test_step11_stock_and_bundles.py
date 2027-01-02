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
        self.assertIn("inbound_start_date", cfg_xml)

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

    def test_static_03_commit2_crons_views_and_acls(self):
        for rel in (
            "data/monta_jobs_cron.xml",
            "views/monta_outbound_import_views.xml",
            "views/sale_order_monta_sync_button.xml",
            "views/stock_picking_views.xml",
        ):
            ET.parse(os.path.join(ROOT_DIR, rel))

        with open(os.path.join(ROOT_DIR, "data/monta_jobs_cron.xml"), "r", encoding="utf-8") as fh:
            cron_xml = fh.read()
        self.assertIn("ir_config_param_monta_rate_limit_until", cron_xml)
        self.assertIn("<field name=\"key\">monta.rate_limit_until</field>", cron_xml)
        self.assertIn("ir_cron_monta_confirmation_retries", cron_xml)
        self.assertIn("ir_cron_monta_outbound_import", cron_xml)
        self.assertIn("ir_cron_monta_inbound_receipt_sync", cron_xml)
        self.assertIn("<field name=\"interval_number\">15</field>", cron_xml)
        self.assertIn("<field name=\"interval_number\">60</field>", cron_xml)

        with open(os.path.join(ROOT_DIR, "models/monta_config.py"), "r", encoding="utf-8") as fh:
            cfg_py = fh.read()
        rl_idx = cfg_py.find("rate_limit_until = fields.Datetime")
        self.assertGreater(rl_idx, 0)
        self.assertIn("store=False", cfg_py[rl_idx:rl_idx + 220])
        self.assertIn("SET LOCAL lock_timeout = '2s'", cfg_py)
        self.assertIn("def _monta_write_config_safe", cfg_py)

        with open(os.path.join(ROOT_DIR, "views/monta_outbound_import_views.xml"), "r", encoding="utf-8") as fh:
            out_xml = fh.read()
        self.assertIn("monta.outbound.import.failure", out_xml)
        self.assertIn("monta.bun.dry.run.wizard", out_xml)
        # Dry run screen must never show customer name or address
        for forbidden in ("partner_id", "customer", "street", "postal", "email", "phone"):
            self.assertNotIn(f'name="{forbidden}"', out_xml.lower())

        with open(os.path.join(ROOT_DIR, "views/sale_order_monta_sync_button.xml"), "r", encoding="utf-8") as fh:
            so_xml = fh.read()
        self.assertIn("action_monta_bun_import_again", so_xml)
        self.assertIn('groups="base.group_system"', so_xml)

        with open(os.path.join(ROOT_DIR, "views/stock_picking_views.xml"), "r", encoding="utf-8") as fh:
            pk_xml = fh.read()
        self.assertIn("action_monta_bun_import_again", pk_xml)

        with open(os.path.join(ROOT_DIR, "models/stock_picking.py"), "r", encoding="utf-8") as fh:
            pk_py = fh.read()
        self.assertIn("FOR NO KEY UPDATE SKIP LOCKED", pk_py)
        self.assertNotIn("FOR UPDATE SKIP LOCKED", pk_py)

        with open(os.path.join(ROOT_DIR, "security/ir.model.access.csv"), "r", encoding="utf-8") as fh:
            acl = fh.read()
        self.assertIn("model_monta_outbound_import_failure", acl)
        self.assertIn("model_monta_bun_dry_run_wizard", acl)
        self.assertIn("model_monta_bun_dry_run_line", acl)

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

    def test_static_04_qa11_prepare_monta_lines_skips_service_not_reward_flag(self):
        with open(os.path.join(ROOT_DIR, "models/sale_order.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        start = src.find("def _prepare_monta_lines(self):")
        self.assertGreater(start, 0)
        end = src.find("def _prepare_monta_lines_from_components", start)
        self.assertGreater(end, start)
        method_src = src[start:end]
        self.assertIn('!= "service"', method_src)
        self.assertIn("l.product_uom_qty > 0", method_src)
        self.assertIn("not l.is_delivery", method_src)
        self.assertIn("is_monta_surcharge", method_src)
        self.assertIn("is_monta_delivery_surcharge", method_src)
        self.assertNotIn("is_reward_line", method_src)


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

        def test_local_45_pages_3_runs_with_overlap_and_midpage_order_cap(self):
            # Simulate exact resumable round algorithm: 45 pages, limit=20 pages/run, 1-page overlap
            page_size = 30
            total_pages = 45
            pages_data = {
                p: [f"BUN-P{p:02d}-{i:02d}" for i in range(page_size)]
                for p in range(total_pages)
            }
            pages_data[total_pages] = []  # empty terminator page

            state = {
                "bun_last_sync": datetime(2026, 12, 1, 0, 0, 0),
                "round_started_at": None,
                "next_page": 0,
                "imported": [],
            }
            imported_set = set()
            pages_visited_per_run = []

            def run_once(max_pages=20, max_orders=1000, now_dt=None):
                if not state["round_started_at"]:
                    state["round_started_at"] = now_dt
                    state["next_page"] = 0
                visited = []
                pages_fetched = 0
                page = state["next_page"]
                created_now = 0
                hit_order_limit = False
                round_complete = False
                while pages_fetched < max_pages:
                    rows = pages_data.get(page, [])
                    visited.append(page)
                    if not rows:
                        round_complete = True
                        break
                    for wid in rows:
                        if wid in imported_set:
                            continue
                        if created_now >= max_orders:
                            hit_order_limit = True
                            state["next_page"] = page
                            break
                        imported_set.add(wid)
                        state["imported"].append(wid)
                        created_now += 1
                    if hit_order_limit:
                        break
                    pages_fetched += 1
                    if len(rows) < page_size:
                        round_complete = True
                        break
                    if pages_fetched >= max_pages:
                        state["next_page"] = page  # 1-page overlap
                        break
                    page += 1

                if round_complete and not hit_order_limit:
                    state["bun_last_sync"] = state["round_started_at"]
                    state["round_started_at"] = None
                    state["next_page"] = 0
                pages_visited_per_run.append(visited)
                return round_complete

            t1 = datetime(2026, 12, 15, 10, 0, 0)
            t2 = datetime(2026, 12, 15, 11, 0, 0)
            t3 = datetime(2026, 12, 15, 12, 0, 0)

            self.assertFalse(run_once(max_pages=20, now_dt=t1))
            self.assertEqual(state["next_page"], 19)
            self.assertEqual(state["bun_last_sync"], datetime(2026, 12, 1, 0, 0, 0))

            self.assertFalse(run_once(max_pages=20, now_dt=t2))
            self.assertEqual(state["next_page"], 38)
            self.assertEqual(state["bun_last_sync"], datetime(2026, 12, 1, 0, 0, 0))

            self.assertTrue(run_once(max_pages=20, now_dt=t3))
            # Finished in exactly 3 runs, bun_last_sync set to round START time (t1), position cleared
            self.assertEqual(len(pages_visited_per_run), 3)
            self.assertEqual(pages_visited_per_run[0], list(range(0, 20)))
            self.assertEqual(pages_visited_per_run[1], list(range(19, 39)))
            self.assertEqual(pages_visited_per_run[2], list(range(38, 46)))
            self.assertEqual(state["bun_last_sync"], t1)
            self.assertIsNone(state["round_started_at"])
            self.assertEqual(state["next_page"], 0)
            self.assertEqual(len(state["imported"]), total_pages * page_size)
            self.assertEqual(len(set(state["imported"])), total_pages * page_size)

        def test_local_pii_sanitizer_and_dec1_cet_cutoff(self):
            from datetime import timezone
            # Verify Dec 1 00:30 CET (UTC+1) converts to Nov 30 23:30 UTC >= default start Nov 30 23:00 UTC
            cet = timezone(timedelta(hours=1))
            start_utc = datetime(2026, 11, 30, 23, 0, 0)
            dec1_0030_utc = datetime(2026, 12, 1, 0, 30, 0, tzinfo=cet).astimezone(timezone.utc).replace(tzinfo=None)
            nov30_2359_utc = datetime(2026, 11, 30, 23, 59, 0, tzinfo=cet).astimezone(timezone.utc).replace(tzinfo=None)
            self.assertGreaterEqual(dec1_0030_utc, start_utc)
            self.assertLess(nov30_2359_utc, start_utc)

            # Verify PII keys are listed in monta_outbound_import.py
            with open(os.path.join(ROOT_DIR, "services/monta_outbound_import.py"), "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("_sanitize_order_payload_for_log", src)
            self.assertIn('"consumerdetails"', src)
            self.assertIn('"deliveryaddress"', src)
            self.assertIn('"emailaddress"', src)
            self.assertIn('"phonenumber"', src)
            self.assertIn("class MontaColliFetchError", src)
            self.assertIn("Could not read the quantities", src)

        def test_local_safe_config_write_serialization_retry(self):
            class _FakeSerErr(Exception):
                pgcode = "40001"

            state = {"commits": 0, "rollbacks": 0, "writes": 0, "saved": None}

            def safe_write(vals, fail_times=2, max_retries=3):
                state["commits"] += 1  # commit before write
                for attempt in range(1, max_retries + 1):
                    try:
                        state["writes"] += 1
                        if state["writes"] <= fail_times:
                            raise _FakeSerErr("could not serialize access due to concurrent update")
                        state["saved"] = dict(vals)
                        state["commits"] += 1
                        return True
                    except Exception as exc:
                        state["rollbacks"] += 1
                        if getattr(exc, "pgcode", None) == "40001" and attempt < max_retries:
                            continue
                        raise
                return False

            ok = safe_write({"bun_round_next_page": 19}, fail_times=2, max_retries=3)
            self.assertTrue(ok)
            self.assertEqual(state["writes"], 3)
            self.assertEqual(state["rollbacks"], 2)
            self.assertEqual(state["commits"], 2)
            self.assertEqual(state["saved"], {"bun_round_next_page": 19})

        def test_local_inbound_start_date_filter_and_autofill(self):
            from datetime import timezone
            # Verify static wiring in monta_config.py and monta_inbound_receipt.py
            with open(os.path.join(ROOT_DIR, "models/monta_config.py"), "r", encoding="utf-8") as fh:
                cfg_py = fh.read()
            self.assertIn("inbound_start_date = fields.Datetime", cfg_py)
            self.assertIn('vals.get("inbound_receipt_sync_enable") and "inbound_start_date" not in vals', cfg_py)

            with open(os.path.join(ROOT_DIR, "models/monta_inbound_receipt.py"), "r", encoding="utf-8") as fh:
                inb_py = fh.read()
            self.assertIn("before_start_date", inb_py)
            self.assertIn("before start date=", inb_py)

            # Fix 1 static check: partner.name removed from Mollie mandate server logs
            with open(os.path.join(ROOT_DIR, "models/account_move.py"), "r", encoding="utf-8") as fh:
                am_py = fh.read()
            self.assertNotIn("SO %s [%s]: No Mollie", am_py)
            self.assertNotIn("SO %s [%s]: Mandate status", am_py)
            with open(os.path.join(ROOT_DIR, "models/monta_subscription_sync.py"), "r", encoding="utf-8") as fh:
                sub_py = fh.read()
            self.assertNotIn("SO %s [%s]: ⛔ No Mollie", sub_py)
            self.assertNotIn("SO %s [%s]: ⛔ Mollie mandate", sub_py)

            # Pure-Python check of start-date comparison & cursor advance
            start_dt = datetime(2026, 12, 15, 10, 0, 0)
            rows = [
                {"Id": 94001, "Created": "2026-12-15T09:30:00+00:00"},
                {"Id": 94002, "Created": "2026-12-15T10:30:00+00:00"},
            ]
            highest_seen = 94000
            before_count = 0
            booked_ids = []
            for r in rows:
                highest_seen = max(highest_seen, r["Id"])
                parsed = datetime.fromisoformat(r["Created"]).astimezone(timezone.utc).replace(tzinfo=None)
                if parsed < start_dt:
                    before_count += 1
                    continue
                booked_ids.append(r["Id"])
            self.assertEqual(highest_seen, 94002)
            self.assertEqual(before_count, 1)
            self.assertEqual(booked_ids, [94002])

        def test_local_qa11_service_filter_keeps_physical_rewards(self):
            def filter_lines(order_lines):
                return [
                    (l.product_id, l.product_uom_qty)
                    for l in order_lines
                    if (
                        l.product_id
                        and getattr(l.product_id, "type", False) != "service"
                        and l.product_uom_qty > 0
                        and not l.is_delivery
                        and not getattr(l, "is_monta_surcharge", False)
                        and not getattr(l, "is_monta_delivery_surcharge", False)
                    )
                ]

            coffee = SimpleNamespace(name="Coffee", type="consu", default_code="COFFEE-1KG")
            free_coffee = SimpleNamespace(name="Free Coffee", type="consu", default_code="FREE-COFFEE")
            disc_no_sku = SimpleNamespace(name="Discount", type="service", default_code=False)
            disc_sku = SimpleNamespace(name="Discount DISC", type="service", default_code="DISC")
            gift_card = SimpleNamespace(name="Gift Card", type="service", default_code=False)
            delivery = SimpleNamespace(name="Delivery", type="service", default_code=False)
            phys_no_sku = SimpleNamespace(name="Physical No SKU", type="consu", default_code=False)

            def mk_line(prod, qty=1.0, is_delivery=False, is_reward_line=False, price_unit=10.0):
                return SimpleNamespace(
                    product_id=prod,
                    product_uom_qty=qty,
                    is_delivery=is_delivery,
                    is_reward_line=is_reward_line,
                    is_monta_surcharge=False,
                    is_monta_delivery_surcharge=False,
                    price_unit=price_unit,
                )

            # 1. Coffee + discount without SKU + delivery (+ gift card): only coffee kept
            res1 = filter_lines([
                mk_line(coffee, 1.0, price_unit=25.0),
                mk_line(disc_no_sku, 1.0, is_reward_line=True, price_unit=-5.0),
                mk_line(gift_card, 1.0, price_unit=-10.0),
                mk_line(delivery, 1.0, is_delivery=True, price_unit=4.95),
            ])
            self.assertEqual(res1, [(coffee, 1.0)])

            # 2. Same with discount product that has SKU DISC: identical
            res2 = filter_lines([
                mk_line(coffee, 1.0, price_unit=25.0),
                mk_line(disc_sku, 1.0, is_reward_line=True, price_unit=-5.0),
                mk_line(delivery, 1.0, is_delivery=True, price_unit=4.95),
            ])
            self.assertEqual(res2, [(coffee, 1.0)])

            # 3. Coffee + free coffee reward (physical, price 0, is_reward_line=True): both kept
            res3 = filter_lines([
                mk_line(coffee, 1.0, price_unit=25.0),
                mk_line(free_coffee, 1.0, is_reward_line=True, price_unit=0.0),
            ])
            self.assertEqual(res3, [(coffee, 1.0), (free_coffee, 1.0)])

            # 4. Physical product without SKU is NOT skipped (so Fix 2 still applies)
            res4 = filter_lines([mk_line(phys_no_sku, 1.0, price_unit=15.0)])
            self.assertEqual(res4, [(phys_no_sku, 1.0)])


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
                "is_staging_mode": False,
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
                self.env["monta.outbound.import.service"].sudo()._cron_run_outbound_import()
                self.env["monta.inbound.receipt.service"].sudo()._cron_run_inbound_receipt_sync()
                self.env["monta.confirmation.retry"].sudo()._cron_process_due_retries()

            self.assertEqual(http_mutating, [], "No POST/PUT/DELETE allowed with all default switches OFF")
            self.assertEqual(SO.search_count([]), so_before)
            self.assertEqual(PK.search_count([]), pk_before)
            self.assertEqual(Mail.search_count([]), mail_before)
            self.assertAlmostEqual(sum(Quant.search([]).mapped("quantity")), quant_before, places=4)
            if has_ticket:
                self.assertEqual(self.env["helpdesk.ticket"].sudo().search_count([]), ticket_before)

    # ==========================================================================
    # Commit 2: Bundles Import (C1-C8) & Separate Jobs (D) — Real Odoo Suite
    # ==========================================================================
    @tagged("post_install", "-at_install", "monta_step11")
    class TestStep11BundlesAndSeparateJobs(TransactionCase):

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.cfg = self.env["monta.config"].sudo().get_singleton()
            self.cfg.clear_rate_limit_until()

            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.monta_loc = self.env["stock.location"].sudo().create({
                "name": "Monta/Stock BUN Test 11",
                "usage": "internal",
                "location_id": self.warehouse.view_location_id.id,
                "company_id": self.company.id,
            })
            self.cust_loc = self.env.ref("stock.stock_location_customers")
            self.supp_loc = self.env.ref("stock.stock_location_suppliers")

            # Dedicated BUN picking type (separate from normal warehouse out_type_id)
            self.bun_picking_type = self.env["stock.picking.type"].sudo().create({
                "name": "BUN Outgoing Dedicated 11",
                "code": "outgoing",
                "sequence_code": "BUNOUT11",
                "warehouse_id": self.warehouse.id,
                "default_location_src_id": self.monta_loc.id,
                "default_location_dest_id": self.cust_loc.id,
                "company_id": self.company.id,
            })

            self.bun_partner = self.env["res.partner"].sudo().create({
                "name": "Test Bundles Partner",
                "street": "Test Street 10",
                "zip": "1000AA",
                "city": "Test City",
                "company_id": self.company.id,
            })
            self.other_partner = self.env["res.partner"].sudo().create({
                "name": "Test Other Address",
                "street": "Other Lane 20",
                "zip": "2000BB",
                "city": "Other City",
                "company_id": self.company.id,
            })
            self.payment_term = self.env["account.payment.term"].sudo().create({
                "name": "Test 30 Days Net S11",
                "company_id": self.company.id,
            })

            prod_vals = {
                "name": "Test Coffee Bag 1kg S11",
                "default_code": "TEST-BUN-1KG",
                "monta_primary": True,
                "list_price": 25.0,
                "standard_price": 10.0,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                prod_vals.update({"type": "consu", "is_storable": True})
            else:
                prod_vals["type"] = "product"
            self.coffee = self.env["product.product"].sudo().create(prod_vals)

            self.vervoer = self.env["product.product"].sudo().create({
                "name": "VERVOER",
                "default_code": "VERVOER-S11",
                "type": "service",
                "list_price": 7.70,
                "company_id": self.company.id,
            })

            self.pricelist = self.env["product.pricelist"].sudo().create({
                "name": "Test Bundles Pricelist S11",
                "currency_id": self.company.currency_id.id,
                "company_id": self.company.id,
                "item_ids": [
                    Command.create({
                        "applied_on": "0_product_variant",
                        "product_id": self.coffee.id,
                        "compute_price": "fixed",
                        "fixed_price": 20.00,
                    }),
                    Command.create({
                        "applied_on": "0_product_variant",
                        "product_id": self.vervoer.id,
                        "compute_price": "fixed",
                        "fixed_price": 5.00,
                    }),
                ],
            })

            self.coffee_tax = self.env["account.tax"].sudo().create({
                "name": "Test 9% Coffee S11",
                "amount": 9.0,
                "amount_type": "percent",
                "type_tax_use": "sale",
                "company_id": self.company.id,
            })
            self.transport_tax = self.env["account.tax"].sudo().create({
                "name": "Test 9% Transport S11",
                "amount": 9.0,
                "amount_type": "percent",
                "type_tax_use": "sale",
                "company_id": self.company.id,
            })

            # Seed plenty of stock in Monta/Stock
            q = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                "product_id": self.coffee.id,
                "location_id": self.monta_loc.id,
                "inventory_quantity": 5000.0,
            })
            q.action_apply_inventory()

            self.cfg.write({
                "enabled": True,
                "is_staging_mode": False,
                "base_url": "https://api-v6.monta.nl",
                "username": "test_user",
                "password": "test_password",
                "enable_route_filter": False,
                "allowed_company_ids": [Command.set([self.company.id])],
                "bun_import_enable": True,
                "bun_booking_mode": "sale_order_per_bun",
                "bun_prefix": "BUN",
                "bun_company_id": self.company.id,
                "bun_partner_id": self.bun_partner.id,
                "bun_pricelist_id": self.pricelist.id,
                "bun_payment_term_id": self.payment_term.id,
                "bun_transport_product_id": self.vervoer.id,
                "bun_coffee_tax_id": self.coffee_tax.id,
                "bun_transport_tax_id": self.transport_tax.id,
                "bun_location_id": self.monta_loc.id,
                "bun_warehouse_id": self.warehouse.id,
                "bun_picking_type_id": self.bun_picking_type.id,
                "bun_auto_validate_delivery": True,
                "bun_start_date": "2026-11-30 23:00:00",
                "bun_last_sync": False,
                "bun_round_started_at": False,
                "bun_round_created_since": False,
                "bun_round_next_page": 0,
                "bun_round_updated_since_done": False,
                "bun_first_raw_logged": False,
                "portal_import_enable": False,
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
            })

        def _make_bun_order(self, wid, shipped="2026-12-05T12:00:00+01:00", sku="TEST-BUN-1KG", qty=2, with_pii=False):
            ord_obj = {
                "WebshopOrderId": wid,
                "MontaEorderGuid": f"guid-{wid}",
                "Shipped": shipped,
                "Deleted": False,
                "Lines": [{"Sku": sku, "OrderedQuantity": qty}],
            }
            if with_pii:
                ord_obj["ConsumerDetails"] = {
                    "DeliveryAddress": {
                        "FirstName": "PrivateFirst",
                        "LastName": "PrivateLast",
                        "Street": "Secret Street",
                        "HouseNumber": "42",
                        "PostalCode": "9999ZZ",
                        "City": "PrivateCity",
                        "EmailAddress": "private@example.invalid",
                        "PhoneNumber": "0612345678",
                    }
                }
            return {"Order": ord_obj}

        def _colli(self, sku="TEST-BUN-1KG", qty=2):
            return {
                "ShippedBoxesNotOnPallets": [
                    {"ShippedProduct": [{"Sku": sku, "Quantity": qty}]}
                ]
            }

        # ------------------------------------------------------------------
        # C1 + Correction 4: Cancelled BUN stays imported; "Import again"
        # ------------------------------------------------------------------
        def test_06_c1_cancelled_bun_not_reimported_and_admin_import_again(self):
            from odoo.exceptions import AccessError
            ord_payload = {"Orders": [self._make_bun_order("BUN-C1-001", qty=2)]}
            colli_payload = self._colli(qty=2)

            def fake_req(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, ord_payload
                if path.startswith("order?created_since="):
                    return 200, []
                if path.endswith("/colli"):
                    return 200, colli_payload
                if path == "order/BUN-C1-001":
                    return 200, ord_payload["Orders"][0]
                return 404, {}

            svc = self.env["monta.outbound.import.service"].sudo()
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                # Import with auto_validate OFF first so we can cancel both SO & picking cleanly,
                # and also test blocking when a delivery is done
                self.cfg.write({"bun_auto_validate_delivery": True})
                r1 = svc.run_outbound_import()
                self.assertEqual(r1["created"], 1)
                so1 = self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-C1-001")], limit=1)
                self.assertEqual(so1.picking_ids[:1].state, "done")

                # Cancel SO while delivery is DONE -> "Import again" must be BLOCKED
                if getattr(so1, "locked", False):
                    so1.action_unlock()
                so1.with_context(skip_monta_write_hook=True).write({"state": "cancel"})
                with self.assertRaises(UserError):
                    so1.action_monta_bun_import_again()

                # Second import run must STILL treat cancelled order as already imported
                r2 = svc.run_outbound_import()
                self.assertEqual(r2["created"], 0)
                self.assertEqual(r2["skipped_existing"], 1)

                # Now create a cancelled order whose deliveries are ALSO cancelled
                self.cfg.write({"bun_auto_validate_delivery": False})
                ord2_payload = {"Orders": [self._make_bun_order("BUN-C1-002", qty=2)]}

                def fake_req2(self_client, order, method, path, payload=None, headers=None):
                    if "updated_since" in path:
                        return 200, ord2_payload
                    if path.startswith("order?created_since="):
                        return 200, []
                    if path.endswith("/colli"):
                        return 200, colli_payload
                    if path == "order/BUN-C1-002":
                        return 200, ord2_payload["Orders"][0]
                    return 404, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req2):
                r3 = svc.run_outbound_import()
                self.assertEqual(r3["created"], 1)
                so2 = self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-C1-002")], limit=1)
                so2.picking_ids.with_context(monta_skip_cancel_api=True).action_cancel()
                if getattr(so2, "locked", False):
                    so2.action_unlock()
                so2.with_context(disable_cancel_warning=True, skip_monta_write_hook=True).action_cancel()
                self.assertEqual(so2.state, "cancel")
                self.assertTrue(all(p.state == "cancel" for p in so2.picking_ids))

                # Automatic run still skips cancelled order
                r4 = svc.run_outbound_import()
                self.assertEqual(r4["created"], 0)

                # Non-admin cannot click "Import again"
                regular_user = self.env["res.users"].sudo().create({
                    "name": "Regular User S11",
                    "login": "regular_s11_test",
                    "groups_id": [Command.set([self.env.ref("base.group_user").id])],
                })
                with self.assertRaises(AccessError):
                    so2.with_user(regular_user).action_monta_bun_import_again()

                # Monta Admin clicks "Import again" -> succeeds and resets monta_allow_reimport to False
                act = so2.action_monta_bun_import_again()
                self.assertEqual(act["res_model"], "sale.order")
                self.assertNotEqual(act["res_id"], so2.id)
                self.assertFalse(so2.monta_allow_reimport, "monta_allow_reimport must reset to False after re-import")
                self.assertTrue(all(not p.monta_allow_reimport for p in so2.picking_ids))

        # ------------------------------------------------------------------
        # C2: Incomplete fetch imports page 0 but does NOT move bun_last_sync
        # ------------------------------------------------------------------
        def test_07_c2_incomplete_fetch_does_not_move_bun_last_sync(self):
            old_sync = datetime(2026, 12, 2, 0, 0, 0)
            self.cfg.write({"bun_last_sync": old_sync})
            page0 = [self._make_bun_order(f"BUN-C2-{i:02d}", qty=1) for i in range(30)]

            def fake_req(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": []}
                if "page=0&" in path:
                    return 200, page0
                if "page=1&" in path:
                    return 500, {"error": "Server boom"}
                if path.endswith("/colli"):
                    return 200, self._colli(qty=1)
                return 404, {}

            svc = self.env["monta.outbound.import.service"].sudo()
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                res = svc.run_outbound_import()
                self.assertEqual(res["created"], 30)
                self.assertFalse(res["round_complete"])
                self.assertEqual(self.cfg.bun_last_sync, old_sync, "bun_last_sync must NOT move on incomplete fetch")

        # ------------------------------------------------------------------
        # C3 + Correction 3: Two failure kinds, retry checks _is_already_imported, 14d persistence
        # ------------------------------------------------------------------
        def test_08_c3_failed_orders_both_kinds_retry_and_14d_attention(self):
            Failure = self.env["monta.outbound.import.failure"].sudo()
            svc = self.env["monta.outbound.import.service"].sudo()

            # Kind (a): empty shipped lines -> not_created, pending
            # Kind (b): unknown SKU -> created_with_problem, needs_attention with SO/picking link
            ord_empty = {"Order": {
                "WebshopOrderId": "BUN-FAIL-EMPTY",
                "MontaEorderGuid": "guid-fail-empty",
                "Shipped": "2026-12-06T12:00:00+01:00",
                "Deleted": False,
                "Lines": [],
            }}
            ord_bad_sku = {"Order": {
                "WebshopOrderId": "BUN-FAIL-BADSKU",
                "MontaEorderGuid": "guid-fail-badsku",
                "Shipped": "2026-12-06T12:00:00+01:00",
                "Deleted": False,
                "Lines": [
                    {"Sku": "TEST-BUN-1KG", "OrderedQuantity": 1},
                    {"Sku": "UNKNOWN-SKU-S11", "OrderedQuantity": 1},
                ],
            }}

            def fake_req_initial(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": [ord_empty, ord_bad_sku]}
                if path.startswith("order?created_since="):
                    return 200, []
                return 404, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req_initial):
                svc.run_outbound_import()

            f_empty = Failure.search([("webshop_order_id", "=", "BUN-FAIL-EMPTY")], limit=1)
            f_bad = Failure.search([("webshop_order_id", "=", "BUN-FAIL-BADSKU")], limit=1)
            self.assertEqual(f_empty.failure_kind, "not_created")
            self.assertEqual(f_empty.state, "pending")
            self.assertEqual(f_bad.failure_kind, "created_with_problem")
            self.assertEqual(f_bad.state, "needs_attention")
            self.assertTrue(f_bad.sale_order_id)
            self.assertTrue(f_bad.picking_id)

            # Clicking Retry on created_with_problem NEVER creates a second order
            so_count_before = self.env["sale.order"].sudo().search_count([("client_order_ref", "=", "BUN-FAIL-BADSKU")])
            f_bad.action_retry_now()
            self.assertEqual(
                self.env["sale.order"].sudo().search_count([("client_order_ref", "=", "BUN-FAIL-BADSKU")]),
                so_count_before,
            )

            # Age f_empty past 14 days and fail again -> stays visible as needs_attention (not deleted)
            f_empty.write({"first_failed_at": fields.Datetime.now() - timedelta(days=15)})
            Failure.record_not_created("BUN-FAIL-EMPTY", "Still empty after 15 days", is_bun=True)
            self.assertEqual(f_empty.state, "needs_attention")
            self.assertTrue(f_empty.alert_sent_14d)

            # Now Monta returns valid lines -> manual retry imports it and resolves!
            def fake_req_retry(self_client, order, method, path, payload=None, headers=None):
                if path == "order/BUN-FAIL-EMPTY":
                    return 200, self._make_bun_order("BUN-FAIL-EMPTY", qty=2)
                if path.endswith("/colli"):
                    return 200, self._colli(qty=2)
                return 404, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req_retry):
                f_empty.action_retry_now()
            self.assertEqual(f_empty.state, "resolved")
            self.assertEqual(
                self.env["sale.order"].sudo().search_count([("client_order_ref", "=", "BUN-FAIL-EMPTY")]), 1
            )

        # ------------------------------------------------------------------
        # C4: Dec 1 00:30 Dutch time IS imported; Nov 30 23:59 Dutch time skipped
        # ------------------------------------------------------------------
        def test_09_c4_dec1_0030_dutch_time_imported_nov30_skipped(self):
            payload = {
                "Orders": [
                    self._make_bun_order("BUN-NOV30-2359", shipped="2026-11-30T23:59:00", qty=1),
                    self._make_bun_order("BUN-DEC01-0030", shipped="2026-12-01T00:30:00", qty=1),
                ]
            }

            def fake_req(self_client, order, method, path, payload_arg=None, headers=None):
                if "updated_since" in path:
                    return 200, payload
                if path.startswith("order?created_since="):
                    return 200, []
                if path.endswith("/colli"):
                    return 200, self._colli(qty=1)
                return 404, {}

            svc = self.env["monta.outbound.import.service"].sudo()
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                res = svc.run_outbound_import()
                self.assertEqual(res["created"], 1)
                self.assertFalse(self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-NOV30-2359")]))
                self.assertTrue(self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-DEC01-0030")]))

        # ------------------------------------------------------------------
        # C5 + Correction 1: 45 pages with limit 20 complete in 3 runs,
        # each order imported once, mid-page order cap stays on same page
        # ------------------------------------------------------------------
        def test_10_c5_45_pages_3_runs_and_midpage_cap(self):
            old_sync = datetime(2026, 12, 1, 0, 0, 0)
            self.cfg.write({"bun_last_sync": old_sync})
            # 45 pages: each page has 1 BUN order + 29 non-BUN orders (so 30 rows/page = full page!)
            pages = {}
            for p in range(45):
                rows = [self._make_bun_order(f"BUN-45P-{p:02d}", qty=1)]
                for j in range(29):
                    rows.append({"Order": {
                        "WebshopOrderId": f"OTHER-P{p:02d}-{j:02d}",
                        "Shipped": "2026-12-05T12:00:00+01:00",
                        "Deleted": False,
                    }})
                pages[p] = rows
            pages[45] = []

            updated_since_urls = []

            def fake_req(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    updated_since_urls.append(path)
                    return 200, {"Orders": []}
                if path.startswith("order?created_since="):
                    import re as _re
                    m = _re.search(r"page=(\d+)", path)
                    pno = int(m.group(1))
                    return 200, pages.get(pno, [])
                if path.endswith("/colli"):
                    return 200, self._colli(qty=1)
                return 404, {}

            svc = self.env["monta.outbound.import.service"].sudo()
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                r1 = svc.run_outbound_import(max_pages_per_run=20, max_orders_per_run=100)
                self.assertFalse(r1["round_complete"])
                self.assertEqual(r1["created"], 20)
                self.assertEqual(self.cfg.bun_round_next_page, 19)
                self.assertEqual(self.cfg.bun_last_sync, old_sync)
                saved_round_start = self.cfg.bun_round_started_at

                r2 = svc.run_outbound_import(max_pages_per_run=20, max_orders_per_run=100)
                self.assertFalse(r2["round_complete"])
                self.assertEqual(r2["created"], 19)  # page 19 overlapped + 19 new (20..38)
                self.assertEqual(self.cfg.bun_round_next_page, 38)
                self.assertEqual(self.cfg.bun_last_sync, old_sync)

                r3 = svc.run_outbound_import(max_pages_per_run=20, max_orders_per_run=100)
                self.assertTrue(r3["round_complete"])
                self.assertEqual(r3["created"], 6)  # pages 39..44
                self.assertEqual(self.cfg.bun_last_sync, saved_round_start)
                self.assertFalse(self.cfg.bun_round_started_at)
                self.assertEqual(self.cfg.bun_round_next_page, 0)

            # Verify all 45 BUN orders exist exactly once
            all_45 = self.env["sale.order"].sudo().search([("client_order_ref", "like", "BUN-45P-%")])
            self.assertEqual(len(all_45), 45)
            self.assertEqual(len(set(all_45.mapped("client_order_ref"))), 45)

            # Mid-page order cap stays on the same page and imports remaining orders next run
            page0_five = [self._make_bun_order(f"BUN-CAP-{i}", qty=1) for i in range(5)]

            def fake_req_cap(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": []}
                if "page=0&" in path:
                    return 200, page0_five
                if path.endswith("/colli"):
                    return 200, self._colli(qty=1)
                return 404, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req_cap):
                rc1 = svc.run_outbound_import(max_pages_per_run=20, max_orders_per_run=2)
                self.assertFalse(rc1["round_complete"])
                self.assertEqual(rc1["created"], 2)
                self.assertEqual(self.cfg.bun_round_next_page, 0, "Must stay on page 0 when order cap hit mid-page")

                rc2 = svc.run_outbound_import(max_pages_per_run=20, max_orders_per_run=10)
                self.assertTrue(rc2["round_complete"])
                self.assertEqual(rc2["created"], 3)
            self.assertEqual(self.env["sale.order"].sudo().search_count([("client_order_ref", "like", "BUN-CAP-%")]), 5)

        # ------------------------------------------------------------------
        # C6: Zero PII in Monta logs ("First raw response" & "Empty Shipped Lines")
        # ------------------------------------------------------------------
        def test_11_c6_no_pii_in_outbound_logs(self):
            ord_with_pii = self._make_bun_order("BUN-PII-001", qty=1, with_pii=True)
            ord_empty_pii = {"Order": {
                "WebshopOrderId": "BUN-PII-EMPTY",
                "Shipped": "2026-12-06T12:00:00+01:00",
                "Deleted": False,
                "Lines": [],
                "ConsumerDetails": {
                    "DeliveryAddress": {
                        "FirstName": "PrivateFirst",
                        "LastName": "PrivateLast",
                        "Street": "Secret Street",
                        "PostalCode": "9999ZZ",
                        "EmailAddress": "private@example.invalid",
                    }
                },
            }}

            def fake_req(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": [ord_with_pii, ord_empty_pii]}
                if path.startswith("order?created_since="):
                    return 200, []
                if path == "order/BUN-PII-001/colli":
                    return 200, self._colli(qty=1)
                return 404, {}

            Log = self.env["monta.sale.log"].sudo()
            before_ids = set(Log.search([]).ids)
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                self.env["monta.outbound.import.service"].sudo().run_outbound_import()
            new_logs = Log.search([("id", "not in", list(before_ids))])
            self.assertTrue(new_logs)
            combined = "\n".join(l.log_data or "" for l in new_logs)
            for secret in ("PrivateFirst", "PrivateLast", "Secret Street", "9999ZZ", "private@example.invalid", "0612345678"):
                self.assertNotIn(secret, combined)

        # ------------------------------------------------------------------
        # C7 + C7(rest): BUN never pushed to Monta via ANY path + concurrent lock
        # ------------------------------------------------------------------
        def test_12_c7_bun_never_sent_to_monta_and_concurrent_lock(self):
            post_or_delete_calls = []
            bun_so_ids = set()

            def fake_req(self_client, order, method, path, payload=None, headers=None):
                if (method or "").upper() in ("POST", "DELETE"):
                    is_our_bun = (
                        (order and getattr(order, "id", None) in bun_so_ids)
                        or "BUN-NOPUSH-01" in str(path or "")
                        or "BUN-NOPUSH-01" in str(payload or "")
                    )
                    if is_our_bun:
                        post_or_delete_calls.append((method, path))
                    return 200, {}
                if "updated_since" in path:
                    return 200, {"Orders": [self._make_bun_order("BUN-NOPUSH-01", qty=4)]}
                if path.startswith("order?created_since="):
                    return 200, []
                if path.endswith("/colli"):
                    return 200, self._colli(qty=4)
                return 404, {}

            svc = self.env["monta.outbound.import.service"].sudo()
            self.cfg.write({"bun_auto_validate_delivery": False})

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                svc.run_outbound_import()
                so = self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-NOPUSH-01")], limit=1)
                bun_so_ids.add(so.id)
                picking = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                self.assertTrue(so.monta_bun_import)
                self.assertTrue(picking.monta_bun_import)

                # 1. Partial validation creating a backorder -> backorder inherits monta_bun_import=True, never pushed
                picking.move_ids[:1].write({"quantity": 1.0})
                res_val = picking.with_context(skip_backorder=False).button_validate()
                if isinstance(res_val, dict) and res_val.get("res_model") == "stock.backorder.confirmation":
                    wiz = self.env["stock.backorder.confirmation"].sudo().with_context(
                        **(res_val.get("context") or {})
                    ).create({"pick_ids": [(4, picking.id)]})
                    wiz.process()
                backorders = so.picking_ids.filtered(lambda p: p.id != picking.id)
                for bo in backorders:
                    self.assertTrue(bo.monta_bun_import, "Backorder of BUN delivery must inherit monta_bun_import=True")
                    self.assertFalse(bo._is_monta_push_eligible())

                # 2. "Send to Monta" on picking, SO, and monta.order.status
                target_pick = backorders[:1] or picking
                target_pick.action_send_renewal_to_monta()
                target_pick.action_push_to_monta()
                so.action_manual_send_to_monta()
                so._monta_create()
                snap = self.env["monta.order.status"].sudo().create({
                    "sale_order_id": so.id,
                    "picking_id": target_pick.id,
                    "order_name": "BUN-NOPUSH-01",
                    "order_kind": "sale",
                })
                snap.action_manual_send_to_monta()

                # 3. 5-minute pending-push job (even if monta_push_state='pending' were forced)
                target_pick.sudo().write({"monta_push_state": "pending"})
                self.env["stock.picking"].sudo()._cron_monta_process_pending_pushes()

                # 4. Retry job (even if outbound_push & outbound_cancel rows existed)
                Retry = self.env["monta.confirmation.retry"].sudo()
                r_bun_push = Retry.create({
                    "picking_id": target_pick.id,
                    "operation_type": "outbound_push",
                    "monta_ref": "BUN-NOPUSH-01",
                    "state": "pending",
                })
                r_bun_cancel = Retry.create({
                    "picking_id": target_pick.id,
                    "operation_type": "outbound_cancel",
                    "monta_ref": "BUN-NOPUSH-01",
                    "state": "pending",
                })
                r_bun_push._execute_single_retry()
                r_bun_cancel._execute_single_retry()
                self.assertEqual(r_bun_push.state, "resolved")
                self.assertEqual(r_bun_cancel.state, "resolved")
                self.assertFalse(target_pick.monta_pushed)

                # 5. Price change & address change on BUN SO
                if getattr(so, "locked", False):
                    so.action_unlock()
                so.order_line[:1].write({"price_unit": 99.0})
                so.write({"partner_shipping_id": self.other_partner.id})
                self.assertFalse(so.monta_needs_sync, "Price/address change must not mark BUN SO as monta_needs_sync")

            self.assertEqual(post_or_delete_calls, [], "BUN order must NEVER send POST/DELETE to Monta")

            # 6. Concurrent import lock: when advisory lock is held by another worker, second skips cleanly
            with patch.object(
                type(svc), "_try_lock_webshop_order_id", return_value=False
            ), patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                res_locked = svc._import_single_order_locked(
                    cfg=self.cfg,
                    client=MontaClient(self.env, company=self.company),
                    ord_dict=self._make_bun_order("BUN-LOCK-01", qty=1)["Order"],
                    shipped_dt=datetime(2026, 12, 5, 11, 0, 0),
                    is_bun=True,
                )
                self.assertEqual(res_locked["outcome"], "skipped_locked")
                self.assertFalse(self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-LOCK-01")]))

        # ------------------------------------------------------------------
        # C8: Dry run (works while bun_import_enable is OFF, creates nothing,
        #     max 3 pages + has_more, exact price, zero PII, log has counts only)
        # ------------------------------------------------------------------
        def test_13_c8_dry_run_works_when_off_creates_nothing_and_3_page_cap(self):
            self.cfg.write({"bun_import_enable": False})
            pages = {}
            for p in range(5):
                rows = [self._make_bun_order(f"BUN-DRY-P{p}", qty=2, with_pii=True)]
                for j in range(29):
                    rows.append({"Order": {
                        "WebshopOrderId": f"OTHER-DRY-{p}-{j}",
                        "Shipped": "2026-12-05T12:00:00+01:00",
                        "Deleted": False,
                    }})
                pages[p] = rows

            def fake_req(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": [self._make_bun_order("BUN-DRY-UNK", sku="NO-SUCH-SKU", qty=1, with_pii=True)]}
                if path.startswith("order?created_since="):
                    import re as _re
                    m = _re.search(r"page=(\d+)", path)
                    return 200, pages.get(int(m.group(1)), [])
                if path == "order/BUN-DRY-UNK/colli":
                    return 200, self._colli(sku="NO-SUCH-SKU", qty=1)
                if path.endswith("/colli"):
                    return 200, self._colli(qty=2)
                return 404, {}

            SO = self.env["sale.order"].sudo()
            PK = self.env["stock.picking"].sudo()
            Partner = self.env["res.partner"].sudo()
            Failure = self.env["monta.outbound.import.failure"].sudo()
            Log = self.env["monta.sale.log"].sudo()

            so_before = SO.search_count([])
            pk_before = PK.search_count([])
            partner_before = Partner.search_count([])
            fail_before = Failure.search_count([])
            log_before_ids = set(Log.search([]).ids)

            svc = self.env["monta.outbound.import.service"].sudo()
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_req):
                res = svc.run_outbound_import_dry_run()

            # Max 3 pages + has_more=True
            self.assertEqual(res["pages_scanned"], 3)
            self.assertTrue(res["has_more"])
            self.assertEqual(res["checked"], 4)  # 1 from updated_since + 3 from pages 0..2
            self.assertEqual(res["unknown_sku_orders"], 1)

            # Check exact Odoo price calculation: 2 * 20.00 + 1 * 5.00 = 45.00 + 9% tax = 49.05
            p0_line = next(l for l in res["lines"] if l["webshop_order_id"] == "BUN-DRY-P0")
            self.assertAlmostEqual(p0_line["estimated_total"], 49.05, places=2)
            self.assertFalse(p0_line["already_imported"])

            # Nothing created, no config cursor changed
            self.assertEqual(SO.search_count([]), so_before)
            self.assertEqual(PK.search_count([]), pk_before)
            self.assertEqual(Partner.search_count([]), partner_before)
            self.assertEqual(Failure.search_count([]), fail_before)
            self.assertFalse(self.cfg.bun_last_sync)
            self.assertFalse(self.cfg.bun_round_started_at)
            self.assertFalse(self.cfg.bun_first_raw_logged)

            # Log has counts only, zero PII
            new_logs = Log.search([("id", "not in", list(log_before_ids))])
            self.assertEqual(len(new_logs), 1)
            for secret in ("PrivateFirst", "PrivateLast", "Secret Street", "BUN-DRY-P0"):
                self.assertNotIn(secret, new_logs[0].log_data or "")

        # ------------------------------------------------------------------
        # D1, D2, D3: Row lock skip, shared HTTP 429 cooldown (user send allowed),
        #             and error isolation between jobs
        # ------------------------------------------------------------------
        def test_14_d_separate_jobs_429_shared_cooldown_and_isolation(self):
            # D2: Setting shared rate_limit_until stops all background jobs cleanly
            self.cfg.set_rate_limit_until(seconds=60)
            self.assertTrue(self.cfg.is_rate_limited())

            http_calls = []

            def _track(self_client, order, method, path, payload=None, headers=None):
                http_calls.append((method, path))
                return 200, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=_track):
                self.env["sale.order"].sudo().cron_monta_sync_status(batch_limit=50)
                self.env["stock.picking"].sudo()._cron_monta_process_pending_pushes()
                self.env["monta.outbound.import.service"].sudo()._cron_run_outbound_import()
                self.env["monta.inbound.receipt.service"].sudo()._cron_run_inbound_receipt_sync()
                self.env["monta.confirmation.retry"].sudo()._cron_process_due_retries()
                self.cfg.write({"stock_diff_enable": True})
                self.env["monta.stock.diff"].sudo()._cron_run_nightly_stock_diff()

            self.assertEqual(http_calls, [], "All background jobs must skip cleanly while shared 429 cooldown is active")

            # Manual user send (action_push_to_monta) must NOT be blocked by shared 429 cooldown
            so_manual = self.env["sale.order"].sudo().create({
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so_manual.with_context(monta_skip_push=True).action_confirm()
            p_manual = so_manual.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            with patch.object(MontaClient, "request", autospec=True, side_effect=_track):
                ok = p_manual.action_push_to_monta()
            self.assertTrue(ok)
            self.assertTrue(any(m == "POST" for m, _p in http_calls), "Manual user send must not be blocked by 429 cooldown")

            self.cfg.clear_rate_limit_until()

            # D3: Error in outbound import cron does not affect status sync or retry job
            # Use our own retry record (do not count pre-existing retries in the database).
            Retry = self.env["monta.confirmation.retry"].sudo()
            r_own = Retry.create({
                "picking_id": p_manual.id,
                "operation_type": "outbound_push",
                "monta_ref": so_manual.name,
                "state": "pending",
                "next_retry_at": fields.Datetime.now() - timedelta(minutes=5),
            })
            with patch.object(
                type(self.env["monta.outbound.import.service"]),
                "run_outbound_import",
                side_effect=RuntimeError("Simulated outbound crash"),
            ), patch.object(MontaClient, "request", autospec=True, side_effect=_track):
                res_err = self.env["monta.outbound.import.service"].sudo()._cron_run_outbound_import()
                self.assertEqual(res_err["errors"], 1)
                # Independent jobs still succeed cleanly
                self.assertTrue(self.env["sale.order"].sudo().cron_monta_sync_status(batch_limit=10))
                processed = Retry._cron_process_due_retries()
                self.assertGreaterEqual(processed, 1)
                self.assertEqual(r_own.state, "resolved")

            # D1: Locked delivery row is skipped without incrementing retry attempts
            r_lock = Retry.create({
                "picking_id": p_manual.id,
                "operation_type": "shipment_confirm",
                "monta_ref": so_manual.name,
                "state": "pending",
                "attempt_count": 1,
            })
            with patch.object(type(p_manual), "_monta_try_lock_picking_skip_locked", return_value=False):
                ok_locked = r_lock._execute_single_retry()
            self.assertFalse(ok_locked)
            self.assertEqual(r_lock.attempt_count, 1, "Locked delivery must be skipped without incrementing attempts")

        # ------------------------------------------------------------------
        # Staging Fix 1 & 2: 429 uses ir.config_parameter ONLY (never writes monta.config)
        #                    and safe cursor write retries SerializationFailure
        # ------------------------------------------------------------------
        def test_15_fix1_fix2_rate_limit_icp_only_and_safe_config_retry(self):
            # rate_limit_until must be a non-stored computed field
            rl_field = self.cfg._fields["rate_limit_until"]
            self.assertFalse(rl_field.store, "rate_limit_until must not be stored on monta.config")

            # Setting rate_limit_until must NEVER call monta.config.write()
            with patch.object(type(self.cfg), "write", side_effect=AssertionError("Must not write monta.config on 429")):
                self.cfg.set_rate_limit_until(seconds=45)
                self.assertTrue(self.cfg.is_rate_limited())
                self.cfg.clear_rate_limit_until()
                self.assertFalse(self.cfg.is_rate_limited())

            # Outside test mode: when the second cursor raises lock_timeout, it must log and return False
            # WITHOUT falling back to writing in the main transaction
            class _FailingCursorCtx:
                def __enter__(self):
                    raise RuntimeError("canceling statement due to lock timeout")
                def __exit__(self, *args):
                    return False

            icp_before = self.env["ir.config_parameter"].sudo().get_param("monta.rate_limit_until")
            with patch.object(type(self.cfg), "_monta_in_test_mode", return_value=False), \
                 patch.object(self.env.registry, "cursor", return_value=_FailingCursorCtx()):
                res_rl = self.cfg.set_rate_limit_until(seconds=30)
            self.assertFalse(res_rl)
            self.assertEqual(
                self.env["ir.config_parameter"].sudo().get_param("monta.rate_limit_until"),
                icp_before,
                "Must never fall back to writing ir.config_parameter in the main transaction",
            )

            # Fix 2: _monta_write_config_safe retries SerializationFailure up to 3 times
            class _FakeSerErr(Exception):
                pgcode = "40001"

            orig_write = type(self.cfg).write
            write_calls = {"n": 0}
            commits = {"n": 0}
            rollbacks = {"n": 0}

            def flaky_write(rec_self, vals):
                write_calls["n"] += 1
                if write_calls["n"] <= 2:
                    raise _FakeSerErr("could not serialize access due to concurrent update")
                return orig_write(rec_self, vals)

            with patch.object(type(self.cfg), "_monta_in_test_mode", return_value=False), \
                 patch.object(type(self.cfg), "write", flaky_write), \
                 patch.object(self.env.cr, "commit", side_effect=lambda: commits.__setitem__("n", commits["n"] + 1)), \
                 patch.object(self.env.cr, "rollback", side_effect=lambda: rollbacks.__setitem__("n", rollbacks["n"] + 1)):
                ok = self.cfg._monta_write_config_safe({"bun_round_next_page": 7}, allow_commit=True, max_retries=3)
            self.assertTrue(ok)
            self.assertEqual(write_calls["n"], 3)
            self.assertEqual(rollbacks["n"], 2)
            self.assertEqual(commits["n"], 2)
            self.assertEqual(self.cfg.bun_round_next_page, 7)

        # ------------------------------------------------------------------
        # Staging Fix 3: /colli failures never fall back to ordered quantities
        # ------------------------------------------------------------------
        def test_16_fix3_colli_failures_in_import_step3_and_dry_run(self):
            from ..services.monta_outbound_import import MontaColliFetchError
            svc = self.env["monta.outbound.import.service"].sudo()
            Failure = self.env["monta.outbound.import.failure"].sudo()

            # 3a. Direct extract_shipped_sku_quantities:
            #     200 empty & 404 -> fall back to Order.Lines
            #     429, 500, 401, 403, 0 (timeout) -> raise MontaColliFetchError
            ord_sample = self._make_bun_order("BUN-COLLI-CHK", qty=5)["Order"]
            client = MontaClient(self.env, company=self.company)

            for ok_status, ok_body in ((200, {"ShippedBoxesNotOnPallets": []}), (404, {})):
                with patch.object(MontaClient, "request", autospec=True, return_value=(ok_status, ok_body)):
                    qty_map = svc.extract_shipped_sku_quantities(client, ord_sample, cfg=self.cfg)
                    self.assertEqual(qty_map, {"TEST-BUN-1KG": 5.0})

            for err_status in (429, 500, 401, 403, 0):
                with patch.object(MontaClient, "request", autospec=True, return_value=(err_status, {"error": "fail"})):
                    with self.assertRaises(MontaColliFetchError) as cm:
                        svc.extract_shipped_sku_quantities(client, ord_sample, cfg=self.cfg, wait_on_rate_limit=False)
                    self.assertEqual(cm.exception.status_code, err_status)
                    self.assertEqual(cm.exception.rate_limited, err_status == 429)
            self.cfg.clear_rate_limit_until()

            # 3b. Import with 429 on /colli -> stops cleanly, stays on page 0, does NOT create failure row
            old_sync = datetime(2026, 12, 2, 0, 0, 0)
            self.cfg.write({"bun_last_sync": old_sync, "bun_round_started_at": False, "bun_round_next_page": 0})
            page0 = [self._make_bun_order("BUN-COLLI-429", qty=3)]

            def fake_429_colli(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": []}
                if "page=0&" in path:
                    return 200, page0
                if path == "order/BUN-COLLI-429/colli":
                    return 429, {"error": "Too Many Requests"}
                return 404, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_429_colli):
                res_429 = svc.run_outbound_import(wait_on_rate_limit=False)
            self.assertFalse(res_429["round_complete"])
            self.assertEqual(res_429["created"], 0)
            self.assertEqual(res_429["errors"], 0, "429 on /colli must not count as a failed order")
            self.assertEqual(self.cfg.bun_round_next_page, 0)
            self.assertEqual(self.cfg.bun_last_sync, old_sync)
            self.assertFalse(Failure.search([("webshop_order_id", "=", "BUN-COLLI-429")]))
            self.assertFalse(self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-COLLI-429")]))
            self.cfg.clear_rate_limit_until()

            # 3c. Import with 500 on /colli -> goes to failed list kind='not_created', NO order created
            self.cfg.write({"bun_round_started_at": False, "bun_round_next_page": 0})
            page0_500 = [self._make_bun_order("BUN-COLLI-500", qty=3)]

            def fake_500_colli(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": []}
                if "page=0&" in path:
                    return 200, page0_500
                if path == "order/BUN-COLLI-500/colli":
                    return 500, {"error": "Internal Server Error"}
                return 404, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_500_colli):
                res_500 = svc.run_outbound_import(wait_on_rate_limit=False)
            self.assertEqual(res_500["created"], 0)
            self.assertFalse(self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN-COLLI-500")]))
            f_500 = Failure.search([("webshop_order_id", "=", "BUN-COLLI-500")], limit=1)
            self.assertTrue(f_500)
            self.assertEqual(f_500.failure_kind, "not_created")
            self.assertEqual(f_500.state, "pending")

            # 3d. Dry run with 500 on /colli -> shows "Could not read the quantities"
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_500_colli):
                dry = svc.run_outbound_import_dry_run()
            dry_line = next(l for l in dry["lines"] if l["webshop_order_id"] == "BUN-COLLI-500")
            self.assertEqual(dry_line["products_summary"], "Could not read the quantities")
            self.assertEqual(dry_line["total_qty"], 0.0)
            self.assertEqual(dry_line["estimated_total"], 0.0)

            # 3e. Step 3 (_monta_validate_on_shipped_confirmation) with 500 on /colli ->
            #     leaves delivery open and records normal shipment_confirm retry
            so_s3 = self.env["sale.order"].sudo().create({
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 3.0,
                })],
            })
            so_s3.with_context(monta_skip_push=True).action_confirm()
            p_s3 = so_s3.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            p_s3.sudo().write({
                "location_id": self.monta_loc.id,
                "monta_pushed": True,
                "monta_webshop_order_id": so_s3.name,
            })
            p_s3.move_ids.sudo().write({"location_id": self.monta_loc.id})

            with patch.object(MontaClient, "request", autospec=True, return_value=(500, {"error": "Server error"})):
                ok_s3 = p_s3._monta_validate_on_shipped_confirmation(webshop_order_id=so_s3.name, meta={})
            self.assertFalse(ok_s3)
            self.assertNotEqual(p_s3.state, "done", "Delivery must stay open when /colli fails")
            self.assertTrue(p_s3.monta_confirm_error)
            retry_s3 = self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", p_s3.id),
                ("operation_type", "=", "shipment_confirm"),
                ("state", "=", "pending"),
            ], limit=1)
            self.assertTrue(retry_s3, "Step 3 must queue normal shipment_confirm retry when /colli fails")

        # ------------------------------------------------------------------
        # Staging Fix 4: Locked receipt queues +5m receipt_confirm retry
        #                (no alert, attempt_count=0) and retry later books it
        # ------------------------------------------------------------------
        def test_17_fix4_locked_receipt_queues_retry_5m_no_alert_no_attempt(self):
            self.cfg.write({
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "inbound_last_id": 0,
            })
            po = self.env["purchase.order"].sudo().create({
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "picking_type_id": self.warehouse.in_type_id.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "name": self.coffee.name,
                    "product_qty": 10.0,
                    "product_uom": self.coffee.uom_id.id,
                    "price_unit": 8.0,
                })],
            })
            po.button_confirm()
            in_pick = po.picking_ids[:1]
            in_pick.sudo().with_context(monta_automated_inbound=True).write({
                "location_dest_id": self.monta_loc.id,
            })

            inbounds_payload = [{
                "Id": 88001,
                "Sku": "TEST-BUN-1KG",
                "Quantity": 10,
                "Created": "2026-12-10T10:00:00+01:00",
                "Type": "Inbound",
                "Quarantaine": False,
                "InboundForecastReference": po.name,
            }]

            def fake_inb(self_client, order, method, path, payload=None, headers=None):
                if path == "inbounds?sinceid=0":
                    return 200, inbounds_payload
                return 200, []

            mail_before = self.env["mail.mail"].sudo().search_count([])
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_inb), \
                 patch.object(type(in_pick), "_monta_try_lock_picking_skip_locked", return_value=False):
                self.env["monta.inbound.receipt.service"].sudo().run_inbound_receipt_sync()

            # Receipt still open, NO alert email, retry created with attempt_count=0 and next_retry_at ~ +5m
            self.assertNotEqual(in_pick.state, "done")
            self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mail_before)
            retry = self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", in_pick.id),
                ("operation_type", "=", "receipt_confirm"),
                ("state", "=", "pending"),
            ], limit=1)
            self.assertTrue(retry)
            self.assertEqual(retry.attempt_count, 0)
            self.assertTrue(retry.next_retry_at)
            delta_s = (retry.next_retry_at - fields.Datetime.now()).total_seconds()
            self.assertGreater(delta_s, 180)
            self.assertLess(delta_s, 420)

            # Once unlocked, executing the retry validates the receipt and resolves the event!
            ok_retry = retry._execute_single_retry()
            self.assertTrue(ok_retry)
            self.assertEqual(in_pick.state, "done")
            self.assertEqual(retry.state, "resolved")

        # ------------------------------------------------------------------
        # Staging Fix 5: Page scan skips open failure rows (never tried early
        #                or twice in one run); round still completes; >14d Retry Now works
        # ------------------------------------------------------------------
        def test_18_fix5_failed_orders_skipped_by_page_scan_and_retry_once(self):
            Failure = self.env["monta.outbound.import.failure"].sudo()
            svc = self.env["monta.outbound.import.service"].sudo()

            ord_fail = self._make_bun_order("BUN-SKIPFAIL-01", qty=2)
            colli_calls = {"n": 0}

            def fake_fail_req(self_client, order, method, path, payload=None, headers=None):
                if "updated_since" in path:
                    return 200, {"Orders": []}
                if "page=0&" in path:
                    return 200, [ord_fail]
                if path == "order/BUN-SKIPFAIL-01":
                    return 200, ord_fail
                if path == "order/BUN-SKIPFAIL-01/colli":
                    colli_calls["n"] += 1
                    return 500, {"error": "Temp error"}
                return 404, {}

            # Run 1: order fails -> recorded with attempt_count=1, next_retry_at in future; round completes
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_fail_req):
                r1 = svc.run_outbound_import()
            self.assertTrue(r1["round_complete"])
            f_rec = Failure.search([("webshop_order_id", "=", "BUN-SKIPFAIL-01")], limit=1)
            self.assertEqual(f_rec.attempt_count, 1)
            self.assertEqual(colli_calls["n"], 1)

            # Run 2 (next_retry_at STILL in the future): page scan MUST skip it -> 0 extra attempts!
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_fail_req):
                r2 = svc.run_outbound_import()
            self.assertTrue(r2["round_complete"])
            self.assertEqual(f_rec.attempt_count, 1, "Future next_retry_at must NOT be retried by page scan")
            self.assertEqual(colli_calls["n"], 1)

            # Run 3 (make next_retry_at DUE now): tried ONCE by retry_failed_order, NOT twice!
            f_rec.write({"next_retry_at": fields.Datetime.now() - timedelta(minutes=1)})
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_fail_req):
                r3 = svc.run_outbound_import()
            self.assertTrue(r3["round_complete"])
            self.assertEqual(f_rec.attempt_count, 2, "Due failure must be tried ONCE per run, not twice")
            self.assertEqual(colli_calls["n"], 2)

            # Age >14 days -> needs_attention; automatic run skips it, but manual "Retry Now" still works!
            f_rec.write({"first_failed_at": fields.Datetime.now() - timedelta(days=15), "state": "needs_attention"})

            def fake_fixed_req(self_client, order, method, path, payload=None, headers=None):
                if path == "order/BUN-SKIPFAIL-01":
                    return 200, ord_fail
                if path == "order/BUN-SKIPFAIL-01/colli":
                    return 200, self._colli(qty=2)
                return 404, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_fixed_req):
                f_rec.action_retry_now()
            self.assertEqual(f_rec.state, "resolved")
            self.assertEqual(
                self.env["sale.order"].sudo().search_count([("client_order_ref", "=", "BUN-SKIPFAIL-01")]), 1
            )

        # ------------------------------------------------------------------
        # Staging Fix 6: 3-tuple return signatures preserved for existing callers
        # ------------------------------------------------------------------
        def test_19_fix6_three_tuple_signatures_preserved(self):
            svc = self.env["monta.outbound.import.service"].sudo()
            ord_so = self._make_bun_order("BUN-SIG-SO", qty=1)["Order"]
            so, ok_so, err_so = svc._import_bun_as_sale_order(
                self.cfg, ord_so, {"TEST-BUN-1KG": 1.0}, datetime(2026, 12, 5, 11, 0, 0)
            )
            self.assertTrue(so)
            self.assertTrue(ok_so)
            self.assertIsNone(err_so)

            ord_pk = self._make_bun_order("BUN-SIG-PK", qty=1)["Order"]
            pk, ok_pk, err_pk = svc._import_as_standalone_picking(
                self.cfg, ord_pk, {"TEST-BUN-1KG": 1.0}, datetime(2026, 12, 5, 11, 0, 0), is_bun=True
            )
            self.assertTrue(pk)
            self.assertTrue(ok_pk)
            self.assertIsNone(err_pk)

        # ------------------------------------------------------------------
        # Staging Follow-up: to_book receipt recovery, merge with new event,
        #                    done-receipt needs_review, and draft-failure event
        # ------------------------------------------------------------------
        def _make_open_po_receipt(self, qty):
            po = self.env["purchase.order"].sudo().create({
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "picking_type_id": self.warehouse.in_type_id.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "name": self.coffee.name,
                    "product_qty": qty,
                    "product_uom": self.coffee.uom_id.id,
                    "price_unit": 8.0,
                })],
            })
            po.button_confirm()
            pick = po.picking_ids[:1]
            pick.sudo().with_context(monta_automated_inbound=True).write({
                "location_dest_id": self.monta_loc.id,
            })
            return po, pick

        def test_20_two_receipts_stopped_at_second_resumes_and_books_once(self):
            self.cfg.write({
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "inbound_last_id": 0,
            })
            po1, pick1 = self._make_open_po_receipt(10.0)
            po2, pick2 = self._make_open_po_receipt(15.0)
            OutboundSvc = self.env["monta.outbound.import.service"].sudo()
            InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
            Event = self.env["monta.inbound.event"].sudo()
            on_hand_before = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)

            inbounds_run1 = [
                {
                    "Id": 91001,
                    "Sku": "TEST-BUN-1KG",
                    "Quantity": 10,
                    "Created": "2026-12-11T09:00:00+01:00",
                    "Type": "Inbound",
                    "Quarantaine": False,
                    "InboundForecastReference": po1.name,
                },
                {
                    "Id": 91002,
                    "Sku": "TEST-BUN-1KG",
                    "Quantity": 15,
                    "Created": "2026-12-11T09:05:00+01:00",
                    "Type": "Inbound",
                    "Quarantaine": False,
                    "InboundForecastReference": po2.name,
                },
            ]

            def fake_run1(self_client, order, method, path, payload=None, headers=None):
                if path == "inbounds?sinceid=0":
                    return 200, inbounds_run1
                return 200, []

            orig_apply = type(InboundSvc)._apply_grouped_picking_receipt

            class _SimulatedWorkerKill(BaseException):
                pass

            def stop_on_second(svc_self, cfg, company, dest_loc, po, picking, items):
                if picking.id == pick2.id:
                    raise _SimulatedWorkerKill("Job stopped at receipt 2")
                return orig_apply(svc_self, cfg, company, dest_loc, po, picking, items)

            # Run 1: receipt 1 is booked, job stops before receipt 2 -> event 2 stays 'to_book'
            # Use try/except + flag (not assertRaises, which rolls back Odoo's savepoint on exception).
            stopped = False
            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_run1), \
                 patch.object(type(InboundSvc), "_apply_grouped_picking_receipt", stop_on_second):
                try:
                    InboundSvc.run_inbound_receipt_sync()
                except _SimulatedWorkerKill:
                    stopped = True
            self.assertTrue(stopped, "Run 1 must have raised _SimulatedWorkerKill on receipt 2")

            ev1 = Event.search([("monta_inbound_id", "=", 91001)], limit=1)
            ev2 = Event.search([("monta_inbound_id", "=", 91002)], limit=1)
            self.assertEqual(pick1.state, "done")
            self.assertEqual(ev1.state, "booked")
            self.assertNotEqual(pick2.state, "done")
            self.assertEqual(ev2.state, "to_book", "Event 2 must stay to_book when job stopped before booking it")

            # Advance cursor past 91002 to prove Run 2 resumes from to_book even when Monta returns []
            self.cfg.write({"inbound_last_id": 91002})

            # Nightly stock check counts ev2 ('to_book') as an unbooked receipt (-15)
            explained = self.env["monta.stock.diff"].sudo()._compute_explained_stock_by_product(
                company=self.company,
                location=self.monta_loc,
                primary_by_sku={"TEST-BUN-1KG": self.coffee},
            )
            self.assertAlmostEqual(explained.get(self.coffee.id, {}).get("unbooked_in", 0.0), 15.0, places=2)

            # Run 2: Monta returns [], picks up ev2 ('to_book') and books pick2 exactly once
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, [])):
                res2 = InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(res2["booked"], 1)
            self.assertEqual(pick2.state, "done")
            self.assertEqual(ev2.state, "booked")
            on_hand_after = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)
            self.assertAlmostEqual(on_hand_after - on_hand_before, 25.0, places=2)

            # Run 3: idempotent — nothing booked again
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, [])):
                res3 = InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(res3["booked"], 0)
            self.assertAlmostEqual(
                OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc) - on_hand_before,
                25.0,
                places=2,
            )

        def test_21_to_book_merged_with_new_event_and_done_receipt_needs_review(self):
            self.cfg.write({
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "inbound_last_id": 92001,
            })
            po3, pick3 = self._make_open_po_receipt(10.0)
            OutboundSvc = self.env["monta.outbound.import.service"].sudo()
            InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
            Event = self.env["monta.inbound.event"].sudo()
            on_hand_before = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)

            # Existing 'to_book' event (qty 4) + new event in Monta (qty 6) for the same receipt -> total 10
            ev_old = Event.create({
                "monta_inbound_id": 92001,
                "inbound_type": "Inbound",
                "sku": "TEST-BUN-1KG",
                "quantity": 4.0,
                "received_at": datetime(2026, 12, 12, 8, 0, 0),
                "forecast_reference": po3.name,
                "product_id": self.coffee.id,
                "purchase_order_id": po3.id,
                "picking_id": pick3.id,
                "state": "to_book",
            })

            inbounds_new = [{
                "Id": 92002,
                "Sku": "TEST-BUN-1KG",
                "Quantity": 6,
                "Created": "2026-12-12T09:00:00+01:00",
                "Type": "Inbound",
                "Quarantaine": False,
                "InboundForecastReference": po3.name,
            }]

            def fake_merge(self_client, order, method, path, payload=None, headers=None):
                if path == "inbounds?sinceid=92001":
                    return 200, inbounds_new
                return 200, []

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_merge):
                InboundSvc.run_inbound_receipt_sync()

            ev_new = Event.search([("monta_inbound_id", "=", 92002)], limit=1)
            self.assertEqual(pick3.state, "done")
            self.assertEqual(ev_old.state, "booked")
            self.assertEqual(ev_new.state, "booked")
            on_hand_after = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)
            self.assertAlmostEqual(on_hand_after - on_hand_before, 10.0, places=2)

            # A 'to_book' event whose receipt is ALREADY done -> moved to needs_review with note, no stock change
            ev_done_pick = Event.create({
                "monta_inbound_id": 92003,
                "inbound_type": "Inbound",
                "sku": "TEST-BUN-1KG",
                "quantity": 5.0,
                "received_at": datetime(2026, 12, 12, 10, 0, 0),
                "forecast_reference": po3.name,
                "product_id": self.coffee.id,
                "purchase_order_id": po3.id,
                "picking_id": pick3.id,
                "state": "to_book",
            })
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, [])):
                InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(ev_done_pick.state, "needs_review")
            self.assertTrue(ev_done_pick.note)
            self.assertAlmostEqual(
                OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc),
                on_hand_after,
                places=2,
            )

        def test_22_draft_receipt_creation_failure_saves_error_event(self):
            self.cfg.write({
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "inbound_last_id": 93000,
            })
            InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
            Event = self.env["monta.inbound.event"].sudo()

            unforecasted = [{
                "Id": 93001,
                "Sku": "TEST-BUN-1KG",
                "Quantity": 7,
                "Created": "2026-12-13T10:00:00+01:00",
                "Type": "Inbound",
                "Quarantaine": False,
                "InboundForecastReference": "PO-DOES-NOT-EXIST",
            }]

            def fake_unforecasted(self_client, order, method, path, payload=None, headers=None):
                if path == "inbounds?sinceid=93000":
                    return 200, unforecasted
                return 200, []

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_unforecasted), \
                 patch.object(
                     type(InboundSvc),
                     "_create_unforecasted_draft_receipt",
                     side_effect=RuntimeError("Simulated draft receipt failure"),
                 ):
                res = InboundSvc.run_inbound_receipt_sync()

            self.assertEqual(res["errors"], 1)
            ev_err = Event.search([("monta_inbound_id", "=", 93001)], limit=1)
            self.assertTrue(ev_err, "Failed draft receipt creation must still save an inbound event")
            self.assertEqual(ev_err.state, "error")
            self.assertIn("Simulated draft receipt failure", ev_err.note or "")

        # ------------------------------------------------------------------
        # Step 12: inbound_start_date auto-fill and filtering
        # ------------------------------------------------------------------
        def test_23_inbound_start_date_skips_older_rows_and_books_newer(self):
            InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
            Event = self.env["monta.inbound.event"].sudo()
            Picking = self.env["stock.picking"].sudo()
            Log = self.env["monta.sale.log"].sudo()

            # Turning receipt sync ON while inbound_start_date is empty fills it with current time
            self.cfg.write({
                "inbound_receipt_sync_enable": False,
                "inbound_start_date": False,
            })
            self.assertFalse(self.cfg.inbound_start_date)
            before_on = fields.Datetime.now() - timedelta(seconds=5)
            self.cfg.write({"inbound_receipt_sync_enable": True})
            after_on = fields.Datetime.now() + timedelta(seconds=5)
            self.assertTrue(self.cfg.inbound_start_date)
            self.assertGreaterEqual(self.cfg.inbound_start_date, before_on)
            self.assertLessEqual(self.cfg.inbound_start_date, after_on)

            # Explicit start date: 2026-12-15 10:00:00 UTC
            self.cfg.write({
                "inbound_start_date": datetime(2026, 12, 15, 10, 0, 0),
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "inbound_last_id": 94000,
            })
            po_after, pick_after = self._make_open_po_receipt(8.0)
            pickings_before = Picking.search_count([])

            inbounds_payload = [
                # Before start date (even with unknown PO -> must NOT create event or draft receipt)
                {
                    "Id": 94001,
                    "Sku": "TEST-BUN-1KG",
                    "Quantity": 5,
                    "Created": "2026-12-15T09:30:00+00:00",
                    "Type": "Inbound",
                    "Quarantaine": False,
                    "InboundForecastReference": "PO-HAND-BOOKED-OLD",
                },
                # After start date -> must be booked normally
                {
                    "Id": 94002,
                    "Sku": "TEST-BUN-1KG",
                    "Quantity": 8,
                    "Created": "2026-12-15T10:30:00+00:00",
                    "Type": "Inbound",
                    "Quarantaine": False,
                    "InboundForecastReference": po_after.name,
                },
            ]

            def fake_start_date(self_client, order, method, path, payload=None, headers=None):
                if path == "inbounds?sinceid=94000":
                    return 200, inbounds_payload
                return 200, []

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_start_date):
                res = InboundSvc.run_inbound_receipt_sync()

            self.assertEqual(res["before_start_date"], 1)
            self.assertEqual(res["fetched"], 1)
            self.assertEqual(res["booked"], 1)
            self.assertEqual(res["draft_unforecasted"], 0)
            self.assertEqual(self.cfg.inbound_last_id, 94002)

            # Row before start date: no event, no draft receipt created
            self.assertFalse(Event.search([("monta_inbound_id", "=", 94001)]))
            self.assertEqual(Picking.search_count([]), pickings_before)

            # Row after start date: event booked, receipt done
            ev_after = Event.search([("monta_inbound_id", "=", 94002)], limit=1)
            self.assertTrue(ev_after)
            self.assertEqual(ev_after.state, "booked")
            self.assertEqual(pick_after.state, "done")

            # Summary log counts "before start date=1"
            summary_log = Log.search([
                ("category", "=", "inbound_receipt"),
                ("name", "ilike", "before start date=1"),
            ], limit=1)
            self.assertTrue(summary_log)

        # ------------------------------------------------------------------
        # Step 12 Audit Fixes (Points 1-5) — tagged monta_step11
        # ------------------------------------------------------------------
        def _get_or_make_recurring_coffee_s12(self):
            if getattr(self, "_recurring_coffee_s12", False) and self._recurring_coffee_s12.exists():
                return self._recurring_coffee_s12
            vals = {
                "name": "Test Recurring Coffee S12",
                "default_code": "TEST-REC-S12-1KG",
                "monta_primary": True,
                "list_price": 20.0,
                "standard_price": 10.0,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                vals.update({"type": "consu", "is_storable": True})
            else:
                vals["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals["recurring_invoice"] = True
            prod = self.env["product.product"].sudo().create(vals)
            q = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                "product_id": prod.id,
                "location_id": self.monta_loc.id,
                "inventory_quantity": 500.0,
            })
            q.action_apply_inventory()
            self._recurring_coffee_s12 = prod
            return prod

        def _make_sub_so_s12(self, name, partner=None, sub_state="3_progress", with_plan=True):
            partner = partner or self.bun_partner
            prod = self._get_or_make_recurring_coffee_s12() if with_plan else self.coffee
            so_vals = {
                "name": name,
                "partner_id": partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod.id,
                    "product_uom_qty": 1.0,
                    "price_unit": 20.0,
                })],
            }
            if with_plan and "plan_id" in self.env["sale.order"]._fields and "sale.subscription.plan" in self.env:
                plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if not plan:
                    plan = self.env["sale.subscription.plan"].sudo().create({
                        "name": "Step12 Monthly Plan",
                        "billing_period_value": 1,
                        "billing_period_unit": "month",
                    })
                so_vals["plan_id"] = plan.id
            so = self.env["sale.order"].sudo().create(so_vals)
            wvals = {"state": "sale"}
            if "subscription_state" in so._fields:
                wvals["subscription_state"] = sub_state
            if "is_subscription" in so._fields:
                wvals["is_subscription"] = bool(with_plan)
            so.sudo().with_context(monta_skip_push=True).write(wvals)
            return so

        def _make_invoice_s12(self, so, post=False, ctx=None, deferred_start=None):
            sale_journal = self.env["account.journal"].sudo().search(
                [("type", "=", "sale"), ("company_id", "=", self.company.id)], limit=1
            )
            prod = so.order_line[:1].product_id or self.coffee
            line_vals = {
                "product_id": prod.id,
                "name": prod.name,
                "quantity": 1.0,
                "price_unit": 20.0,
                "sale_line_ids": [Command.set(so.order_line[:1].ids)],
            }
            if deferred_start and "deferred_start_date" in self.env["account.move.line"]._fields:
                line_vals["deferred_start_date"] = deferred_start
                if "deferred_end_date" in self.env["account.move.line"]._fields:
                    line_vals["deferred_end_date"] = deferred_start + timedelta(days=30)
            inv = self.env["account.move"].sudo().create({
                "move_type": "out_invoice",
                "partner_id": so.partner_id.id,
                "company_id": self.company.id,
                "journal_id": sale_journal.id,
                "invoice_origin": so.name,
                "invoice_date": fields.Date.today(),
                "invoice_line_ids": [Command.create(line_vals)],
            })
            if post:
                inv.with_context(**(ctx or {})).action_post()
            return inv

        def test_24_fix1_mollie_mandate_off_and_inactive_sub_log(self):
            partner_vals = {
                "name": "No Mandate Customer S12",
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.env.ref("base.nl").id,
                "company_id": self.company.id,
            }
            for mf in ("mollie_customer_id", "mollie_mandate_id", "mollie_mandate_status"):
                if mf in self.env["res.partner"]._fields:
                    partner_vals[mf] = False
            no_mandate_partner = self.env["res.partner"].sudo().create(partner_vals)

            self.cfg.write({
                "require_accepted_payment": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
            })

            post_calls = []

            def fake_ok_post(self_client, order, method, path, payload=None, headers=None):
                if method == "POST":
                    post_calls.append((path, payload))
                return 200, {"OrderId": 55500 + len(post_calls)}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_ok_post):
                # 1. Switch OFF + first invoice of a new subscription without mandate -> 1 delivery made & sent
                so_first = self._make_sub_so_s12("S12-OFF-FIRST", partner=no_mandate_partner)
                inv_first = self._make_invoice_s12(so_first, post=True)
                p_first = so_first.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
                self.assertEqual(len(p_first), 1)
                self.assertTrue(p_first[0].monta_pushed)
                self.assertEqual(len(post_calls), 1)
                self.assertFalse(inv_first.monta_coffee_skipped)

                # 2. Switch OFF + renewal invoice without mandate -> 1 delivery made & sent
                inv_ren = self._make_invoice_s12(so_first, post=True, deferred_start=date(2027, 2, 15))
                p_all = so_first.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
                self.assertEqual(len(p_all), 2)
                self.assertTrue(all(p.monta_pushed for p in p_all))
                self.assertEqual(len(post_calls), 2)
                self.assertFalse(inv_ren.monta_coffee_skipped)

                # 3. Switch ON + no mandate -> skipped with a reason
                self.cfg.write({"require_accepted_payment": True, "require_accepted_payment_since": False})
                inv_on = self._make_invoice_s12(
                    so_first,
                    post=True,
                    ctx={"monta_renewal_run": True},
                    deferred_start=date(2027, 3, 15),
                )
                self.assertEqual(len(so_first.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")), 2)
                self.assertTrue(inv_on.monta_coffee_skipped)
                self.assertTrue(inv_on.monta_coffee_skip_reason)
                if "mollie_customer_id" in self.env["res.partner"]._fields:
                    self.assertIn("mandate", (inv_on.monta_coffee_skip_reason or "").lower())

                # 4. Subscription with plan & physical product skipped for state != '3_progress' -> 1 Monta log line
                if "subscription_state" in self.env["sale.order"]._fields and "plan_id" in self.env["sale.order"]._fields:
                    Log = self.env["monta.sale.log"].sudo()
                    so_paused = self._make_sub_so_s12(
                        "S12-PAUSED-SUB", partner=no_mandate_partner, sub_state="4_paused", with_plan=True
                    )
                    inv_paused = self._make_invoice_s12(so_paused, post=True)
                    paused_logs = Log.search([
                        ("category", "=", "subscription_renewal"),
                        ("sale_order_id", "=", so_paused.id),
                    ])
                    self.assertEqual(len(paused_logs), 1)
                    self.assertIn(so_paused.name, paused_logs.name)
                    self.assertIn(inv_paused.name, paused_logs.name)
                    self.assertIn("4_paused", paused_logs.name)

                    # 5. Order WITHOUT a subscription plan -> 0 Monta log lines
                    so_normal = self._make_sub_so_s12(
                        "S12-NO-PLAN", partner=no_mandate_partner, sub_state=False, with_plan=False
                    )
                    self._make_invoice_s12(so_normal, post=True)
                    normal_logs = Log.search([
                        ("category", "=", "subscription_renewal"),
                        ("sale_order_id", "=", so_normal.id),
                    ])
                    self.assertEqual(len(normal_logs), 0)

        def test_25_fix2_locked_push_queues_5m_retry_no_write_and_resolves_when_sent(self):
            Retry = self.env["monta.confirmation.retry"].sudo()
            Mail = self.env["mail.mail"].sudo()
            self.cfg.write({
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
            })

            so = self.env["sale.order"].sudo().create({
                "name": "S12-LOCK-1",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so.with_context(monta_skip_push=True).action_confirm()
            pk = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            self.assertTrue(pk)

            # 1. Row lock busy -> no write on picking, queues +5m retry, attempt_count=0, no alert
            mail_before = Mail.search_count([])
            with patch.object(
                type(pk),
                "_monta_acquire_picking_row_lock",
                return_value=(False, None, False, None, None, None),
            ), patch.object(
                type(pk),
                "write",
                side_effect=AssertionError("Must never write on a locked delivery row"),
            ):
                res_lock = pk.action_push_to_monta()
            self.assertFalse(res_lock)
            self.assertEqual(Mail.search_count([]), mail_before)
            retry_row = Retry.search([
                ("picking_id", "=", pk.id),
                ("operation_type", "=", "outbound_push"),
                ("state", "=", "pending"),
            ], limit=1)
            self.assertTrue(retry_row)
            self.assertEqual(retry_row.attempt_count, 0)
            delta_s = (retry_row.next_retry_at - fields.Datetime.now()).total_seconds()
            self.assertGreater(delta_s, 180)
            self.assertLess(delta_s, 420)
            retry_row.unlink()

            # 2. monta_push_wid advisory lock busy -> queues +5m retry, attempt_count=0, no alert
            with patch.object(type(pk), "_monta_try_advisory_xact_lock", return_value=False):
                res_wid = pk.action_push_to_monta()
            self.assertFalse(res_wid)
            self.assertEqual(Mail.search_count([]), mail_before)
            retry_wid = Retry.search([
                ("picking_id", "=", pk.id),
                ("operation_type", "=", "outbound_push"),
                ("state", "=", "pending"),
            ], limit=1)
            self.assertTrue(retry_wid)
            self.assertEqual(retry_wid.attempt_count, 0)
            delta_wid = (retry_wid.next_retry_at - fields.Datetime.now()).total_seconds()
            self.assertGreater(delta_wid, 180)
            self.assertLess(delta_wid, 420)

            # 3. Delivery already sent when retry runs -> resolves retry, sends NOTHING
            pk.sudo().write({"monta_pushed": True})
            with patch.object(
                MontaClient,
                "request",
                autospec=True,
                side_effect=AssertionError("Must not call Monta when delivery is already sent"),
            ):
                ok_res = retry_wid._execute_single_retry()
            self.assertTrue(ok_res)
            self.assertEqual(retry_wid.state, "resolved")

        def test_26_fix3_retry_no_endless_loop_permanent_stops_and_changed_in_monta_resolves(self):
            Retry = self.env["monta.confirmation.retry"].sudo()
            self.cfg.write({
                "use_fixed_renewal_order_id": False,
                "enable_error_classification_and_tickets": False,
                "validate_only_on_monta_shipped": True,
                "alert_emails": "ops-test-s12@moyeecoffee.com",
            })

            so = self.env["sale.order"].sudo().create({
                "name": "S12-RETRY-1",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so.with_context(monta_skip_push=True).action_confirm()
            pk = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]

            # 1. outbound_push returning False without updating retry row -> counts attempts -> failed_permanent + alert
            pk.sudo().write({"monta_block_auto_push_backorder": True})
            past = fields.Datetime.now() - timedelta(minutes=20)
            r_push = Retry.create({
                "picking_id": pk.id,
                "operation_type": "outbound_push",
                "monta_ref": so.name,
                "state": "pending",
                "attempt_count": 1,
                "max_attempts": 3,
                "next_retry_at": past,
                "last_error": "Blocked",
            })
            alerts = []
            with patch.object(type(self.cfg), "notify_alert", side_effect=lambda *a, **kw: alerts.append(a) or True):
                r_push._execute_single_retry()
                self.assertEqual(r_push.attempt_count, 2)
                self.assertEqual(r_push.state, "pending")
                self.assertGreater(r_push.next_retry_at, fields.Datetime.now())
                self.assertEqual(len(alerts), 0)

                r_push.write({"next_retry_at": past})
                r_push._execute_single_retry()
                self.assertEqual(r_push.attempt_count, 3)
                self.assertEqual(r_push.state, "failed_permanent")
                self.assertFalse(r_push.next_retry_at)
                self.assertEqual(len(alerts), 1)
            r_push.unlink()

            # 2. shipment_confirm returning False without updating retry row -> counts attempts -> failed_permanent + alert
            r_ship = Retry.create({
                "picking_id": pk.id,
                "operation_type": "shipment_confirm",
                "monta_ref": so.name,
                "state": "pending",
                "attempt_count": 1,
                "max_attempts": 3,
                "next_retry_at": past,
                "last_error": "Could not validate",
                "waiting_for_lot": False,
            })
            alerts_ship = []
            with patch.object(type(pk), "_monta_validate_on_shipped_confirmation", return_value=False), \
                 patch.object(type(self.cfg), "notify_alert", side_effect=lambda *a, **kw: alerts_ship.append(a) or True):
                r_ship._execute_single_retry()
                self.assertEqual(r_ship.attempt_count, 2)
                self.assertEqual(r_ship.state, "pending")
                self.assertGreater(r_ship.next_retry_at, fields.Datetime.now())
                self.assertEqual(len(alerts_ship), 0)

                r_ship.write({"next_retry_at": past})
                r_ship._execute_single_retry()
                self.assertEqual(r_ship.attempt_count, 3)
                self.assertEqual(r_ship.state, "failed_permanent")
                self.assertEqual(len(alerts_ship), 1)
            r_ship.unlink()

            # 3. Permanent error (missing address with improved split ON) -> stops trying immediately
            bad_addr_partner = self.env["res.partner"].sudo().create({
                "name": "Missing Zip S12",
                "street": "Keizersgracht 12",
                "zip": False,
                "city": "Amsterdam",
                "company_id": self.company.id,
            })
            so_perm = self.env["sale.order"].sudo().create({
                "name": "S12-PERM-ADDR",
                "partner_id": bad_addr_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so_perm.with_context(monta_skip_push=True).action_confirm()
            pk_perm = so_perm.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            self.cfg.write({"use_improved_address_split": True})
            r_perm = Retry.create({
                "picking_id": pk_perm.id,
                "operation_type": "outbound_push",
                "monta_ref": so_perm.name,
                "state": "pending",
                "attempt_count": 1,
                "max_attempts": 6,
                "next_retry_at": past,
            })
            with patch.object(
                MontaClient,
                "request",
                autospec=True,
                side_effect=AssertionError("Must not call Monta on missing delivery postcode"),
            ):
                r_perm._execute_single_retry()
            self.assertEqual(r_perm.state, "resolved")

            # 4. "Changed in Monta" -> resolves shipment_confirm retry, delivery stays in Changed in Monta
            pk.sudo().write({"monta_block_auto_push_backorder": False, "monta_order_changed": True})
            r_chg = Retry.create({
                "picking_id": pk.id,
                "operation_type": "shipment_confirm",
                "monta_ref": so.name,
                "state": "pending",
                "attempt_count": 1,
                "next_retry_at": past,
                "waiting_for_lot": False,
            })
            ok_chg = r_chg._execute_single_retry()
            self.assertTrue(ok_chg)
            self.assertEqual(r_chg.state, "resolved")
            self.assertTrue(pk.monta_order_changed)
            self.assertNotEqual(pk.state, "done")

        def test_27_fix4_cancel_after_timeout_sends_delete_and_unsent_sends_none(self):
            Retry = self.env["monta.confirmation.retry"].sudo()
            self.cfg.write({
                "use_fixed_renewal_order_id": False,
                "enable_error_classification_and_tickets": False,
                "validate_only_on_monta_shipped": True,
            })

            # 1. Timeout on push -> monta_pushed is False -> cancel sends ONE DELETE; 404 cancels in Odoo
            so_t = self.env["sale.order"].sudo().create({
                "name": "S12-TIMEOUT-CANCEL",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so_t.with_context(monta_skip_push=True).action_confirm()
            pk_t = so_t.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]

            with patch.object(
                MontaClient, "request", autospec=True,
                return_value=(0, {"error": "Read timed out"}),
            ):
                pushed = pk_t.action_push_to_monta()
            self.assertFalse(pushed)
            self.assertFalse(pk_t.monta_pushed)
            self.assertTrue(Retry.search([
                ("picking_id", "=", pk_t.id),
                ("operation_type", "=", "outbound_push"),
                ("state", "=", "pending"),
            ], limit=1))

            delete_calls = []

            def fake_delete_404(self_client, order, method, path, payload=None, headers=None):
                if method == "DELETE":
                    delete_calls.append(path)
                    return 404, {"Message": "Order not found"}
                return 200, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_delete_404):
                pk_t.action_cancel()
            self.assertEqual(len(delete_calls), 1, "Cancel after timeout must send exactly one DELETE")
            self.assertEqual(pk_t.state, "cancel")
            self.assertFalse(Retry.search([
                ("picking_id", "=", pk_t.id),
                ("operation_type", "=", "outbound_push"),
                ("state", "=", "pending"),
            ]))

            # 2. Order that was NEVER sent -> cancel sends ZERO DELETE calls
            so_u = self.env["sale.order"].sudo().create({
                "name": "S12-NEVER-SENT",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so_u.with_context(monta_skip_push=True).action_confirm()
            pk_u = so_u.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            self.assertFalse(pk_u.monta_pushed)

            delete_calls_u = []

            def fake_delete_unsent(self_client, order, method, path, payload=None, headers=None):
                if method == "DELETE":
                    delete_calls_u.append(path)
                return 200, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_delete_unsent):
                pk_u.action_cancel()
            self.assertEqual(len(delete_calls_u), 0, "Never-sent order must make 0 DELETE calls on cancel")
            self.assertEqual(pk_u.state, "cancel")

        def test_28_fix5_send_coffee_first_invoice_unlinked_delivery_guard(self):
            self.cfg.write({
                "require_accepted_payment": True,
                "require_accepted_payment_since": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
            })

            so = self._make_sub_so_s12("S12-SEND-COFFEE-1", partner=self.bun_partner)
            rec_prod = so.order_line[:1].product_id
            # Create one native-style outgoing delivery WITHOUT monta_renewal_invoice_id
            pk_first = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "sale_id": so.id,
                "partner_id": self.bun_partner.id,
                "location_id": self.monta_loc.id,
                "location_dest_id": self.cust_loc.id,
                "company_id": self.company.id,
                "origin": so.name,
                "move_ids": [Command.create({
                    "name": rec_prod.name,
                    "product_id": rec_prod.id,
                    "product_uom_qty": 1.0,
                    "product_uom": rec_prod.uom_id.id,
                    "location_id": self.monta_loc.id,
                    "location_dest_id": self.cust_loc.id,
                    "company_id": self.company.id,
                })],
            })
            pk_first.with_context(monta_skip_push=True).action_confirm()
            self.assertFalse(pk_first.monta_renewal_invoice_id)

            # First posted invoice (not paid, so _post does not create a second picking)
            inv1 = self._make_invoice_s12(so, post=True, deferred_start=date(2027, 1, 15))

            # 1a. Unlinked delivery is SENT -> hide button + refuse with delivery number
            pk_first.sudo().write({"monta_pushed": True, "monta_push_state": "sent"})
            inv1.invalidate_recordset(["monta_can_send_coffee"])
            self.assertFalse(inv1.monta_can_send_coffee)
            with self.assertRaises(UserError) as cm_sent:
                inv1.action_monta_send_coffee()
            self.assertIn(pk_first.name, str(cm_sent.exception))

            # 1b. Unlinked delivery is PENDING -> hide button + refuse with delivery number
            pk_first.sudo().write({"monta_pushed": False, "monta_push_state": "pending"})
            inv1.invalidate_recordset(["monta_can_send_coffee"])
            self.assertFalse(inv1.monta_can_send_coffee)
            with self.assertRaises(UserError) as cm_pend:
                inv1.action_monta_send_coffee()
            self.assertIn(pk_first.name, str(cm_pend.exception))

            # 1c. Unlinked delivery is DONE -> hide button + refuse with delivery number
            pk_first.sudo().write({"monta_pushed": False, "monta_push_state": "none"})
            pk_first.move_ids.sudo().write({"quantity": 1.0})
            pk_first.with_context(skip_backorder=True, monta_skip_push=True).button_validate()
            self.assertEqual(pk_first.state, "done")
            inv1.invalidate_recordset(["monta_can_send_coffee"])
            self.assertFalse(inv1.monta_can_send_coffee)
            with self.assertRaises(UserError) as cm_done:
                inv1.action_monta_send_coffee()
            self.assertIn(pk_first.name, str(cm_done.exception))

            # 2. Second (later) posted invoice -> NOT blocked by the first unlinked delivery
            inv2 = self._make_invoice_s12(so, post=True, deferred_start=date(2027, 2, 15))
            inv2.invalidate_recordset(["monta_can_send_coffee"])
            self.assertTrue(inv2.monta_can_send_coffee)

        # ------------------------------------------------------------------
        # Final QA Fixes (1-9) — real Odoo tests tagged monta_step11
        # ------------------------------------------------------------------
        def test_29_qa1_inbound_short_receipt_backorder_and_second_batch(self):
            OutboundSvc = self.env["monta.outbound.import.service"].sudo()
            InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
            on_hand_before = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)

            self.cfg.write({
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "inbound_last_id": 95000,
            })
            po, pick1 = self._make_open_po_receipt(10.0)

            batch1 = [{
                "Id": 95001,
                "Sku": "TEST-BUN-1KG",
                "Quantity": 4,
                "Created": "2026-12-16T09:00:00+00:00",
                "Type": "Inbound",
                "Quarantaine": False,
                "InboundForecastReference": po.name,
            }]
            batch2 = [{
                "Id": 95002,
                "Sku": "TEST-BUN-1KG",
                "Quantity": 6,
                "Created": "2026-12-16T11:00:00+00:00",
                "Type": "Inbound",
                "Quarantaine": False,
                "InboundForecastReference": po.name,
            }]

            def fake_b1(self_client, order, method, path, payload=None, headers=None):
                if path == "inbounds?sinceid=95000":
                    return 200, batch1
                return 200, []

            def fake_b2(self_client, order, method, path, payload=None, headers=None):
                if path == "inbounds?sinceid=95001":
                    return 200, batch2
                return 200, []

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_b1):
                r1 = InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(r1["booked"], 1)
            self.assertEqual(pick1.state, "done")
            backorders = po.picking_ids.filtered(lambda p: p.id != pick1.id and p.state != "cancel")
            self.assertEqual(len(backorders), 1, "Short receipt 4/10 must create exactly one backorder")
            self.assertAlmostEqual(backorders[0].move_ids[:1].product_uom_qty, 6.0, places=2)

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_b2):
                r2 = InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(r2["booked"], 1)
            self.assertEqual(backorders[0].state, "done")
            self.assertEqual(len(po.picking_ids.filtered(lambda p: p.state != "cancel")), 2)
            on_hand_after = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)
            self.assertAlmostEqual(on_hand_after - on_hand_before, 10.0, places=2)

        def test_30_qa2_missing_sku_never_blocks_action_confirm(self):
            from odoo.exceptions import ValidationError
            Log = self.env["monta.sale.log"].sudo()
            no_sku_vals = {
                "name": "Coffee Without SKU QA2",
                "default_code": False,
                "monta_sku": False,
                "barcode": False,
                "list_price": 15.0,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                no_sku_vals.update({"type": "consu", "is_storable": True})
            else:
                no_sku_vals["type"] = "product"
            prod_no_sku = self.env["product.product"].sudo().create(no_sku_vals)

            # 1. Switch OFF (enable_error_classification_and_tickets=False, use_fixed_renewal_order_id=False)
            self.cfg.write({
                "enable_error_classification_and_tickets": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
            })
            so_off = self.env["sale.order"].sudo().create({
                "name": "QA2-NOSKU-OFF",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod_no_sku.id,
                    "product_uom_qty": 1.0,
                })],
            })
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=AssertionError("Must not call Monta for missing SKU"),
            ):
                so_off.action_confirm()

            self.assertEqual(so_off.state, "sale")
            pk_off = so_off.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            self.assertTrue(pk_off)
            self.assertFalse(pk_off.monta_pushed)
            self.assertTrue(pk_off.monta_push_error)
            self.assertTrue(Log.search([("picking_id", "=", pk_off.id), ("level", "=", "error")], limit=1))
            notes = pk_off.message_ids.filtered(lambda m: "not sent to Monta" in (m.body or ""))
            self.assertEqual(len(notes), 1)

            # Manual Send button (without monta_from_action_confirm) may still raise ValidationError
            with self.assertRaises(ValidationError):
                pk_off.action_push_to_monta()

            # 2. Switch ON (enable_error_classification_and_tickets=True)
            self.cfg.write({"enable_error_classification_and_tickets": True})
            so_on = self.env["sale.order"].sudo().create({
                "name": "QA2-NOSKU-ON",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod_no_sku.id,
                    "product_uom_qty": 1.0,
                })],
            })
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=AssertionError("Must not call Monta for missing SKU"),
            ):
                so_on.action_confirm()
            self.assertEqual(so_on.state, "sale")
            pk_on = so_on.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            self.assertFalse(pk_on.monta_pushed)
            self.assertTrue(pk_on.monta_push_error)

            # 3. use_fixed_renewal_order_id=True -> action_confirm also never blocked
            self.cfg.write({
                "enable_error_classification_and_tickets": False,
                "use_fixed_renewal_order_id": True,
            })
            so_s2 = self.env["sale.order"].sudo().create({
                "name": "QA2-NOSKU-S2",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod_no_sku.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so_s2.action_confirm()
            self.assertEqual(so_s2.state, "sale")
            pk_s2 = so_s2.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=AssertionError("Must not call Monta for missing SKU"),
            ):
                pk_s2.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
            self.assertFalse(pk_s2.monta_pushed)
            self.assertTrue(pk_s2.monta_push_error)

        def test_31_qa3_timeout_cancel_verify_cancels_late_order_switch_off(self):
            Retry = self.env["monta.confirmation.retry"].sudo()
            self.cfg.write({
                "use_fixed_renewal_order_id": False,
                "enable_error_classification_and_tickets": False,
                "validate_only_on_monta_shipped": True,
            })
            so = self.env["sale.order"].sudo().create({
                "name": "QA3-TIMEOUT-LATE",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so.with_context(monta_skip_push=True).action_confirm()
            pk = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]

            # 1. POST times out -> monta_pushed=False, monta_push_needs_get_check=True
            with patch.object(
                MontaClient, "request", autospec=True,
                return_value=(0, {"error": "Read timed out"}),
            ):
                self.assertFalse(pk.action_push_to_monta())
            self.assertFalse(pk.monta_pushed)
            self.assertTrue(pk._monta_had_timeout_push(db_pushed=False, db_push_state=pk.monta_push_state))

            # 2. User cancels -> DELETE returns 404 -> cancels in Odoo AND queues outbound_cancel_verify!
            with patch.object(
                MontaClient, "request", autospec=True,
                return_value=(404, {"Message": "Not found"}),
            ):
                pk.action_cancel()
            self.assertEqual(pk.state, "cancel")
            verify_retry = Retry.search([
                ("picking_id", "=", pk.id),
                ("operation_type", "=", "outbound_cancel_verify"),
                ("state", "=", "pending"),
            ], limit=1)
            self.assertTrue(verify_retry, "outbound_cancel_verify must be queued even with use_fixed_renewal_order_id OFF")

            # 3. Later, order appears in Monta -> verify retry finds it (GET 200) and cancels it (DELETE 204)
            late_calls = []

            def fake_late_order(self_client, order, method, path, payload=None, headers=None):
                late_calls.append((method, path))
                if method == "GET":
                    return 200, {"WebshopOrderId": so.name, "Deleted": False, "IsCancelled": False}
                if method == "DELETE":
                    return 204, {}
                return 200, {}

            with patch.object(MontaClient, "request", autospec=True, side_effect=fake_late_order):
                ok_v = verify_retry._execute_single_retry()
            self.assertTrue(ok_v)
            self.assertEqual(verify_retry.state, "resolved")
            self.assertTrue(any(m == "GET" for m, _p in late_calls))
            self.assertTrue(any(m == "DELETE" for m, _p in late_calls))

        def test_32_qa4_changes_after_sending_switch_on_and_off(self):
            OutboundSvc = self.env["monta.outbound.import.service"].sudo()
            prod2_vals = {
                "name": "Test Coffee B QA4",
                "default_code": "TEST-QA4-B",
                "monta_primary": True,
                "list_price": 18.0,
                "standard_price": 9.0,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                prod2_vals.update({"type": "consu", "is_storable": True})
            else:
                prod2_vals["type"] = "product"
            prod_b = self.env["product.product"].sudo().create(prod2_vals)
            q_b = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                "product_id": prod_b.id,
                "location_id": self.warehouse.lot_stock_id.id,
                "inventory_quantity": 500.0,
            })
            q_b.action_apply_inventory()
            q_a = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                "product_id": self.coffee.id,
                "location_id": self.warehouse.lot_stock_id.id,
                "inventory_quantity": 500.0,
            })
            q_a.action_apply_inventory()

            for switch_on in (True, False):
                tag = "ON" if switch_on else "OFF"
                self.cfg.write({
                    "is_staging_mode": False,
                    "validate_only_on_monta_shipped": switch_on,
                    "use_fixed_renewal_order_id": False,
                    "enable_error_classification_and_tickets": False,
                })

                # --- Case 1: 1 to 3 pieces ---
                posts_1 = []

                def fake_post_1(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        posts_1.append(payload)
                    return 200, {"OrderId": 71000 + len(posts_1)}

                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_post_1):
                    so1 = self.env["sale.order"].sudo().create({
                        "name": f"QA4-1TO3-{tag}",
                        "partner_id": self.bun_partner.id,
                        "company_id": self.company.id,
                        "warehouse_id": self.warehouse.id,
                        "order_line": [Command.create({
                            "product_id": self.coffee.id,
                            "product_uom_qty": 1.0,
                        })],
                    })
                    so1.action_confirm()
                    self.assertEqual(len(posts_1), 1)
                    pk1 = so1.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                    self.assertTrue(pk1.monta_pushed)
                    self.assertEqual(pk1.monta_webshop_order_id, so1.name)

                    # Increase 1 -> 3
                    if getattr(so1, "locked", False):
                        so1.action_unlock()
                    so1.order_line[:1].write({"product_uom_qty": 3.0})
                    self.assertEqual(len(posts_1), 2, f"1->3 ({tag}) must send extra exactly once, no double send")
                    out1 = so1.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing").sorted("id")
                    self.assertEqual(len(out1), 2, f"1->3 ({tag}) must put extra into its own delivery")
                    pk1_new = out1[1]
                    self.assertEqual(pk1_new.monta_webshop_order_id, f"{so1.name}-PICK{pk1_new.id}")
                    self.assertAlmostEqual(pk1_new.move_ids[:1].product_uom_qty, 2.0, places=2)
                    self.assertAlmostEqual(pk1.move_ids[:1].product_uom_qty, 1.0, places=2)
                    self.assertFalse(so1.picking_ids.filtered(lambda p: p.picking_type_code == "incoming"))

                # --- Case 2: New product added ---
                posts_2 = []

                def fake_post_2(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        posts_2.append(payload)
                    return 200, {"OrderId": 72000 + len(posts_2)}

                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_post_2):
                    so2 = self.env["sale.order"].sudo().create({
                        "name": f"QA4-NEWPROD-{tag}",
                        "partner_id": self.bun_partner.id,
                        "company_id": self.company.id,
                        "warehouse_id": self.warehouse.id,
                        "order_line": [Command.create({
                            "product_id": self.coffee.id,
                            "product_uom_qty": 1.0,
                        })],
                    })
                    so2.action_confirm()
                    self.assertEqual(len(posts_2), 1)

                    if getattr(so2, "locked", False):
                        so2.action_unlock()
                    self.env["sale.order.line"].sudo().create({
                        "order_id": so2.id,
                        "product_id": prod_b.id,
                        "product_uom_qty": 1.0,
                    })
                    self.assertEqual(len(posts_2), 2, f"New product ({tag}) must send once, no double send")
                    out2 = so2.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing").sorted("id")
                    self.assertEqual(len(out2), 2)
                    self.assertEqual(out2[1].monta_webshop_order_id, f"{so2.name}-PICK{out2[1].id}")
                    self.assertEqual(out2[1].move_ids.mapped("product_id"), prod_b)

                # --- Case 3: 3 to 1 pieces ---
                posts_3 = []
                alerts_3 = []

                def fake_post_3(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        posts_3.append(payload)
                    if "/colli" in str(path):
                        return 200, {"ShippedBoxesNotOnPallets": []}  # empty /colli -> fallback monta_sent_lines_json!
                    return 200, {"OrderId": 73000 + len(posts_3)}

                stock_before_3 = OutboundSvc._get_on_hand_at_location(self.coffee, self.warehouse.lot_stock_id)
                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_post_3), \
                     patch.object(type(self.cfg), "notify_alert", side_effect=lambda *a, **kw: alerts_3.append((a, kw)) or True):
                    so3 = self.env["sale.order"].sudo().create({
                        "name": f"QA4-3TO1-{tag}",
                        "partner_id": self.bun_partner.id,
                        "company_id": self.company.id,
                        "warehouse_id": self.warehouse.id,
                        "order_line": [Command.create({
                            "product_id": self.coffee.id,
                            "product_uom_qty": 3.0,
                        })],
                    })
                    so3.action_confirm()
                    self.assertEqual(len(posts_3), 1)
                    pk3 = so3.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]

                    if getattr(so3, "locked", False):
                        so3.action_unlock()
                    so3.order_line[:1].write({"product_uom_qty": 1.0})
                    self.assertEqual(len(posts_3), 1, f"3->1 ({tag}) must never send again")
                    self.assertFalse(
                        so3.picking_ids.filtered(lambda p: p.picking_type_code == "incoming"),
                        f"3->1 ({tag}) must never create a return picking",
                    )
                    if switch_on:
                        self.assertEqual(len(alerts_3), 1)
                        self.assertIn("Monta still has the old quantity", str(alerts_3[0]))
                        self.assertTrue(
                            so3.message_ids.filtered(lambda m: "Monta still has the old quantity" in (m.body or ""))
                        )
                        # When Monta ships (empty /colli -> monta_sent_lines_json = 3): stock must go down by 3!
                        ok_s3 = pk3._monta_validate_on_shipped_confirmation(webshop_order_id=so3.name, meta={})
                        self.assertTrue(ok_s3)
                        self.assertEqual(pk3.state, "done")
                    stock_after_3 = OutboundSvc._get_on_hand_at_location(self.coffee, self.warehouse.lot_stock_id)
                    self.assertAlmostEqual(stock_before_3 - stock_after_3, 3.0, places=2)

                # --- Case 4: Removed line ---
                posts_4 = []
                alerts_4 = []

                def fake_post_4(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        posts_4.append(payload)
                    if "/colli" in str(path):
                        return 200, {"ShippedBoxesNotOnPallets": []}  # empty /colli -> fallback monta_sent_lines_json
                    return 200, {"OrderId": 74000 + len(posts_4)}

                stock_a_before_4 = OutboundSvc._get_on_hand_at_location(self.coffee, self.warehouse.lot_stock_id)
                stock_b_before_4 = OutboundSvc._get_on_hand_at_location(prod_b, self.warehouse.lot_stock_id)
                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_post_4), \
                     patch.object(type(self.cfg), "notify_alert", side_effect=lambda *a, **kw: alerts_4.append((a, kw)) or True):
                    so4 = self.env["sale.order"].sudo().create({
                        "name": f"QA4-REMOVE-{tag}",
                        "partner_id": self.bun_partner.id,
                        "company_id": self.company.id,
                        "warehouse_id": self.warehouse.id,
                        "order_line": [
                            Command.create({"product_id": self.coffee.id, "product_uom_qty": 1.0}),
                            Command.create({"product_id": prod_b.id, "product_uom_qty": 1.0}),
                        ],
                    })
                    so4.action_confirm()
                    self.assertEqual(len(posts_4), 1)
                    pk4 = so4.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]

                    if getattr(so4, "locked", False):
                        so4.action_unlock()
                    line_b = so4.order_line.filtered(lambda l: l.product_id.id == prod_b.id)[:1]
                    line_b.write({"product_uom_qty": 0.0})
                    self.assertEqual(len(posts_4), 1, f"Removed line ({tag}) must never send again")
                    self.assertFalse(
                        so4.picking_ids.filtered(lambda p: p.picking_type_code == "incoming"),
                        f"Removed line ({tag}) must never create a return picking",
                    )
                    if switch_on:
                        self.assertEqual(len(alerts_4), 1)
                        self.assertIn("Monta still has the old quantity", str(alerts_4[0]))
                        self.assertTrue(
                            so4.message_ids.filtered(lambda m: "Monta still has the old quantity" in (m.body or ""))
                        )
                        ok_s4 = pk4._monta_validate_on_shipped_confirmation(webshop_order_id=so4.name, meta={})
                        self.assertTrue(ok_s4)
                        self.assertEqual(pk4.state, "done")
                    self.assertAlmostEqual(
                        stock_a_before_4 - OutboundSvc._get_on_hand_at_location(self.coffee, self.warehouse.lot_stock_id),
                        1.0,
                        places=2,
                    )
                    self.assertAlmostEqual(
                        stock_b_before_4 - OutboundSvc._get_on_hand_at_location(prod_b, self.warehouse.lot_stock_id),
                        1.0,
                        places=2,
                    )

        def test_33_qa5_no_key_update_skip_locked_allows_fk_retry_insert(self):
            so = self.env["sale.order"].sudo().create({
                "name": "QA5-LOCK-FK",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so.with_context(monta_skip_push=True).action_confirm()
            pk = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]

            self.assertTrue(pk._monta_try_lock_picking_skip_locked())
            retry = self.env["monta.confirmation.retry"].sudo().create({
                "picking_id": pk.id,
                "operation_type": "outbound_push",
                "monta_ref": so.name,
                "state": "pending",
            })
            self.assertTrue(retry.exists())

        def test_34_qa6_config_credentials_admin_only_users_can_still_push(self):
            from odoo.exceptions import AccessError
            other_sales = self.env["res.users"].sudo().create({
                "name": "QA6 Other Salesperson",
                "login": "qa6_other_sales",
                "email": "qa6.other@example.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_salesman").id,
                ])],
            })
            stock_user = self.env["res.users"].sudo().create({
                "name": "QA6 Stock User",
                "login": "qa6_stock_user",
                "email": "qa6.stock@example.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("stock.group_stock_user").id,
                ])],
            })
            sales_user = self.env["res.users"].sudo().create({
                "name": "QA6 Sales User",
                "login": "qa6_sales_user",
                "email": "qa6.sales@example.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_salesman").id,
                    self.env.ref("stock.group_stock_user").id,
                ])],
            })

            for u in (stock_user, sales_user):
                with self.assertRaises(AccessError):
                    self.cfg.with_user(u).read(["username"])
                with self.assertRaises(AccessError):
                    self.cfg.with_user(u).read(["password"])

            self.cfg.write({"validate_only_on_monta_shipped": True, "use_fixed_renewal_order_id": False})
            for idx, u in enumerate((stock_user, sales_user), start=1):
                so = self.env["sale.order"].sudo().create({
                    "name": f"QA6-PUSH-{idx}",
                    "partner_id": self.bun_partner.id,
                    "user_id": other_sales.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [Command.create({
                        "product_id": self.coffee.id,
                        "product_uom_qty": 1.0,
                    })],
                })
                so.with_context(monta_skip_push=True).action_confirm()
                pk = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                self.assertNotEqual(so.user_id, u)
                with patch.object(
                    MontaClient, "request", autospec=True,
                    return_value=(200, {"OrderId": 86000 + idx}),
                ):
                    ok = pk.with_user(u).action_push_to_monta()
                self.assertTrue(ok)
                self.assertTrue(pk.sudo().monta_pushed)
                so_notes = so.sudo().message_ids.filtered(
                    lambda m: "sent to Monta" in (m.body or "")
                )
                self.assertTrue(so_notes, f"Internal note must be posted on SO for {u.login}")
                self.assertEqual(
                    so_notes[0].author_id,
                    u.partner_id,
                    f"Internal note author must remain {u.login}",
                )

        def test_35_qa7_surcharge_creation_dutch_lang_and_controller_savepoint(self):
            from ..controllers import monta_pickup as mp_mod
            from ..controllers.monta_pickup import MontaPickupController

            Product = self.env["product.product"].sudo()
            # Ensure no pre-existing surcharge products
            existing_surcharges = Product.with_context(active_test=False).search([
                "|",
                ("default_code", "in", ("monta_single_use_surcharge", "next_day_delivery")),
                ("name", "ilike", "Next-day Delivery Monta"),
            ])
            if existing_surcharges:
                existing_surcharges.write({"default_code": False, "name": "Archived Old Surcharge QA7", "active": False})

            so = self.env["sale.order"].sudo().with_context(lang="nl_NL").create({
                "name": "QA7-NL-SURCHARGE",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "monta_packaging_type": "single_use",
                "monta_delivery_type": "next_day",
            })
            so.with_context(lang="nl_NL")._update_monta_packaging_surcharge()
            so.with_context(lang="nl_NL")._update_monta_delivery_speed_surcharge()

            uom_unit = self.env.ref("uom.product_uom_unit")
            p_pack = Product.search([("default_code", "=", "monta_single_use_surcharge")], limit=1)
            p_deliv = Product.search([("default_code", "=", "next_day_delivery")], limit=1)
            self.assertTrue(p_pack)
            self.assertEqual(p_pack.uom_id.id, uom_unit.id)
            self.assertTrue(p_deliv)
            self.assertEqual(p_deliv.uom_id.id, uom_unit.id)

            # Controller savepoint keeps transaction healthy and returns a short general message
            ctrl = MontaPickupController()
            fake_req = SimpleNamespace(
                env=self.env,
                website=SimpleNamespace(sale_get_order=lambda: so),
            )
            with patch.object(mp_mod, "request", fake_req), \
                 patch.object(
                     type(so),
                     "_update_monta_packaging_surcharge",
                     side_effect=RuntimeError("SECRET_SQL_ERROR_DETAIL"),
                 ):
                res_err = ctrl.select_packaging_type(packaging_type="single_use")
            self.assertEqual(res_err["status"], "error")
            self.assertNotIn("SECRET_SQL_ERROR_DETAIL", res_err["message"])
            # Transaction must still be usable after savepoint rollback
            self.assertEqual(self.env["sale.order"].sudo().search_count([("id", "=", so.id)]), 1)

        def test_36_qa8_uom_conversion_shipment_receipt_and_use_monta_products(self):
            OutboundSvc = self.env["monta.outbound.import.service"].sudo()
            InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
            uom_unit = self.env.ref("uom.product_uom_unit")
            box_of_6 = self.env["uom.uom"].sudo().create({
                "name": "Box of 6 QA8",
                "category_id": uom_unit.category_id.id,
                "uom_type": "bigger",
                "factor_inv": 6.0,
                "rounding": 0.01,
            })

            # 1. Outbound: 2 boxes of 6 shipped (Monta reports 12 units) -> stock -12, no backorder
            self.cfg.write({
                "validate_only_on_monta_shipped": True,
                "use_fixed_renewal_order_id": False,
                "convert_uom_and_check_whole_qty": True,
            })
            on_hand_before_out = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)
            so_box = self.env["sale.order"].sudo().create({
                "name": "QA8-BOX-OUT",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom": box_of_6.id,
                    "product_uom_qty": 2.0,
                })],
            })
            so_box.with_context(monta_skip_push=True).action_confirm()
            pk_box = so_box.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            pk_box.sudo().write({"location_id": self.monta_loc.id})
            pk_box.move_ids.sudo().write({"location_id": self.monta_loc.id})

            with patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 88001})):
                self.assertTrue(pk_box.action_push_to_monta())

            with patch.object(
                MontaClient, "request", autospec=True,
                return_value=(200, self._colli(sku="TEST-BUN-1KG", qty=12)),
            ):
                ok_out = pk_box._monta_validate_on_shipped_confirmation(webshop_order_id=so_box.name, meta={})
            self.assertTrue(ok_out)
            self.assertEqual(pk_box.state, "done")
            self.assertFalse(so_box.picking_ids.filtered(lambda p: p.id != pk_box.id), "No backorder expected")
            on_hand_after_out = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)
            self.assertAlmostEqual(on_hand_before_out - on_hand_after_out, 12.0, places=2)

            # 2. Inbound: PO of 2 boxes of 6 with 12 received -> stock +12, no backorder, no over-delivery
            self.cfg.write({
                "inbound_receipt_sync_enable": True,
                "inbound_start_date": False,
                "inbound_picking_type_id": self.warehouse.in_type_id.id,
                "inbound_last_id": 96000,
            })
            po_box = self.env["purchase.order"].sudo().create({
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "picking_type_id": self.warehouse.in_type_id.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "name": self.coffee.name,
                    "product_qty": 2.0,
                    "product_uom": box_of_6.id,
                    "price_unit": 48.0,
                })],
            })
            po_box.button_confirm()
            in_box = po_box.picking_ids[:1]
            in_box.sudo().with_context(monta_automated_inbound=True).write({"location_dest_id": self.monta_loc.id})

            on_hand_before_in = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)
            inb_rows = [{
                "Id": 96001,
                "Sku": "TEST-BUN-1KG",
                "Quantity": 12,
                "Created": "2026-12-17T10:00:00+00:00",
                "Type": "Inbound",
                "Quarantaine": False,
                "InboundForecastReference": po_box.name,
            }]
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=lambda c, o, m, p, pl=None, h=None: (200, inb_rows) if p == "inbounds?sinceid=96000" else (200, []),
            ):
                res_in = InboundSvc.run_inbound_receipt_sync()
            self.assertEqual(res_in["booked"], 1)
            self.assertEqual(in_box.state, "done")
            self.assertFalse(in_box.monta_over_delivery)
            self.assertEqual(len(po_box.picking_ids), 1, "No backorder expected when 12 units = 2 boxes of 6")
            on_hand_after_in = OutboundSvc._get_on_hand_at_location(self.coffee, self.monta_loc)
            self.assertAlmostEqual(on_hand_after_in - on_hand_before_in, 12.0, places=2)

            # 3. Shortage comparison in product unit: 5 units on hand (< 12 units, even though 5 > 2 boxes) -> waits open!
            low_loc = self.env["stock.location"].sudo().create({
                "name": "Monta Low Stock QA8",
                "usage": "internal",
                "location_id": self.warehouse.view_location_id.id,
                "company_id": self.company.id,
            })
            q_low = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                "product_id": self.coffee.id,
                "location_id": low_loc.id,
                "inventory_quantity": 5.0,
            })
            q_low.action_apply_inventory()
            so_low = self.env["sale.order"].sudo().create({
                "name": "QA8-BOX-LOW",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom": box_of_6.id,
                    "product_uom_qty": 2.0,
                })],
            })
            so_low.with_context(monta_skip_push=True).action_confirm()
            pk_low = so_low.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            pk_low.sudo().write({"location_id": low_loc.id, "monta_pushed": True, "monta_webshop_order_id": so_low.name})
            pk_low.move_ids.sudo().write({"location_id": low_loc.id})
            with patch.object(
                MontaClient, "request", autospec=True,
                return_value=(200, self._colli(sku="TEST-BUN-1KG", qty=12)),
            ):
                ok_low = pk_low._monta_validate_on_shipped_confirmation(webshop_order_id=so_low.name, meta={})
            self.assertFalse(ok_low, "5 units on hand must be treated as short for 12 units (2 boxes of 6)")
            self.assertNotEqual(pk_low.state, "done")

        def test_37_qa9_mandate_and_pickup_menus_sales_groups_only(self):
            menu_mandate = self.env.ref("Monta-Odoo-Integration.menu_monta_subscriptions_without_mandate")
            menu_pickup = self.env.ref("Monta-Odoo-Integration.menu_monta_pickup_subscriptions")
            base_user_grp = self.env.ref("base.group_user")
            sales_grp = self.env.ref("sales_team.group_sale_salesman")

            stock_only = self.env["res.users"].sudo().create({
                "name": "QA9 Stock Only",
                "login": "qa9_stock_only",
                "email": "qa9.stock@example.com",
                "groups_id": [Command.set([
                    base_user_grp.id,
                    self.env.ref("stock.group_stock_user").id,
                ])],
            })
            sales_user = self.env["res.users"].sudo().create({
                "name": "QA9 Sales User",
                "login": "qa9_sales_user",
                "email": "qa9.sales@example.com",
                "groups_id": [Command.set([
                    base_user_grp.id,
                    sales_grp.id,
                ])],
            })

            with open(os.path.join(ROOT_DIR, "views/sale_order_monta_sync_button.xml"), "r", encoding="utf-8") as fh:
                menu_xml = fh.read()
            self.assertEqual(
                menu_xml.count('groups="-base.group_user,sales_team.group_sale_salesman'),
                2,
                "Both menus must start groups with -base.group_user, so module updates unlink base.group_user",
            )

            for menu in (menu_mandate, menu_pickup):
                self.assertNotIn(base_user_grp, menu.groups_id)
                self.assertIn(sales_grp, menu.groups_id)
                self.assertFalse(bool(menu.groups_id & stock_only.groups_id))
                self.assertTrue(bool(menu.groups_id & sales_user.groups_id))

        def test_38_qa11_service_lines_skipped_free_physical_rewards_sent(self):
            import json as _json

            def _make_phys(name, sku=False, price=25.0):
                vals = {
                    "name": name,
                    "default_code": sku,
                    "monta_sku": sku,
                    "barcode": False,
                    "list_price": price,
                    "company_id": self.company.id,
                }
                if "is_storable" in self.env["product.product"]._fields:
                    vals.update({"type": "consu", "is_storable": True})
                else:
                    vals["type"] = "product"
                return self.env["product.product"].sudo().create(vals)

            free_coffee = _make_phys("Test Free Coffee Reward QA11", sku="TEST-FREE-COFFEE", price=0.0)
            phys_no_sku = _make_phys("Test Physical Without SKU QA11", sku=False, price=15.0)
            disc_no_sku = self.env["product.product"].sudo().create({
                "name": "Test Discount Without SKU QA11",
                "type": "service",
                "default_code": False,
                "monta_sku": False,
                "barcode": False,
                "list_price": -5.0,
                "company_id": self.company.id,
            })
            disc_with_sku = self.env["product.product"].sudo().create({
                "name": "Test Discount DISC QA11",
                "type": "service",
                "default_code": "DISC",
                "monta_sku": "DISC",
                "barcode": False,
                "list_price": -5.0,
                "company_id": self.company.id,
            })
            delivery_prod = self.env["product.product"].sudo().create({
                "name": "Test Delivery Service QA11",
                "type": "service",
                "default_code": False,
                "monta_sku": False,
                "barcode": False,
                "list_price": 4.95,
                "company_id": self.company.id,
            })

            # Seed stock in warehouse stock location so immediate validation works with switches OFF
            for prod in (self.coffee, free_coffee):
                q = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                    "product_id": prod.id,
                    "location_id": self.warehouse.lot_stock_id.id,
                    "inventory_quantity": 500.0,
                })
                q.action_apply_inventory()

            has_tax_id = "tax_id" in self.env["sale.order.line"]._fields
            has_reward_field = "is_reward_line" in self.env["sale.order.line"]._fields

            def _line(prod, qty=1.0, price=None, is_delivery=False):
                vals = {
                    "product_id": prod.id,
                    "product_uom_qty": qty,
                    "is_delivery": is_delivery,
                }
                if price is not None:
                    vals["price_unit"] = price
                if has_tax_id:
                    vals["tax_id"] = [Command.clear()]
                return Command.create(vals)

            def _normalize_payload(payload):
                out = _json.loads(_json.dumps(payload))
                out.pop("WebshopOrderId", None)
                out.pop("Reference", None)
                if isinstance(out.get("Invoice"), dict):
                    out["Invoice"].pop("WebshopFactuurID", None)
                return out

            def _confirm_and_push(so, switches_on):
                posts = []

                def fake_post(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        posts.append(payload)
                    return 200, {"OrderId": 88000 + len(posts)}

                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_post):
                    so.action_confirm()
                    self.assertEqual(so.state, "sale")
                    pk = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                    self.assertTrue(pk)
                    if switches_on:
                        self.assertEqual(pk.monta_push_state, "pending")
                        pk.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
                return pk, posts

            expected_coffee_only = [{
                "Sku": "TEST-BUN-1KG",
                "OrderedQuantity": 1,
                "Description": "TEST-BUN-1KG",
            }]

            for switches_on in (False, True):
                tag = "ON" if switches_on else "OFF"
                self.cfg.write({
                    "enabled": True,
                    "enable_route_filter": False,
                    "home_delivery_only": switches_on,
                    "use_improved_address_split": switches_on,
                    "convert_uom_and_check_whole_qty": switches_on,
                    "use_fixed_renewal_order_id": switches_on,
                    "enable_error_classification_and_tickets": switches_on,
                    "enable_returned_parcel_tickets": switches_on,
                    "validate_only_on_monta_shipped": switches_on,
                    "require_accepted_payment": switches_on,
                    "inbound_receipt_sync_enable": switches_on,
                    "inbound_restrict_manual_edit": switches_on,
                    "bun_import_enable": switches_on,
                    "portal_import_enable": switches_on,
                    "stock_diff_enable": switches_on,
                })

                # 1. Coffee + discount without SKU + delivery line:
                #    order confirms AND is sent, payload has only the coffee.
                so1 = self.env["sale.order"].sudo().create({
                    "name": f"QA11-DISC-NOSKU-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [
                        _line(self.coffee, qty=1.0, price=25.0),
                        _line(disc_no_sku, qty=1.0, price=-5.0),
                        _line(delivery_prod, qty=1.0, price=4.95, is_delivery=True),
                    ],
                })
                pk1, posts1 = _confirm_and_push(so1, switches_on)
                self.assertTrue(pk1.monta_pushed, f"Case 1 ({tag}): order must be sent to Monta")
                self.assertFalse(pk1.monta_push_error, f"Case 1 ({tag}): no push error expected")
                self.assertEqual(len(posts1), 1, f"Case 1 ({tag}): expected 1 POST /order")
                self.assertEqual(posts1[0]["Lines"], expected_coffee_only)
                self.assertEqual(so1._prepare_monta_lines(), expected_coffee_only)
                self.assertFalse(disc_no_sku.default_code)
                self.assertFalse(disc_no_sku.monta_sku)
                self.assertFalse(disc_no_sku.barcode)

                # 2. Same with a discount product that has SKU DISC: same payload.
                so2 = self.env["sale.order"].sudo().create({
                    "name": f"QA11-DISC-SKU-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [
                        _line(self.coffee, qty=1.0, price=25.0),
                        _line(disc_with_sku, qty=1.0, price=-5.0),
                        _line(delivery_prod, qty=1.0, price=4.95, is_delivery=True),
                    ],
                })
                pk2, posts2 = _confirm_and_push(so2, switches_on)
                self.assertTrue(pk2.monta_pushed, f"Case 2 ({tag}): order must be sent to Monta")
                self.assertFalse(pk2.monta_push_error, f"Case 2 ({tag}): no push error expected")
                self.assertEqual(len(posts2), 1, f"Case 2 ({tag}): expected 1 POST /order")
                self.assertEqual(posts2[0]["Lines"], expected_coffee_only)
                self.assertEqual(so2._prepare_monta_lines(), expected_coffee_only)
                self.assertEqual(
                    _normalize_payload(posts2[0]),
                    _normalize_payload(posts1[0]),
                    f"Case 2 ({tag}): payload with SKU DISC must match Case 1",
                )

                # 3. Coffee + free coffee reward (physical, price 0): both are in the payload.
                so3 = self.env["sale.order"].sudo().create({
                    "name": f"QA11-FREE-REWARD-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [
                        _line(self.coffee, qty=1.0, price=25.0),
                        _line(free_coffee, qty=1.0, price=0.0),
                    ],
                })
                pk3, posts3 = _confirm_and_push(so3, switches_on)
                self.assertTrue(pk3.monta_pushed, f"Case 3 ({tag}): order must be sent to Monta")
                self.assertFalse(pk3.monta_push_error, f"Case 3 ({tag}): no push error expected")
                self.assertEqual(len(posts3), 1, f"Case 3 ({tag}): expected 1 POST /order")
                sent_by_sku = {row["Sku"]: row["OrderedQuantity"] for row in posts3[0]["Lines"]}
                self.assertEqual(
                    sent_by_sku,
                    {"TEST-BUN-1KG": 1, "TEST-FREE-COFFEE": 1},
                    f"Case 3 ({tag}): both coffee and free coffee reward must be in payload",
                )
                so3_by_sku = {row["Sku"]: row["OrderedQuantity"] for row in so3._prepare_monta_lines()}
                self.assertEqual(so3_by_sku, {"TEST-BUN-1KG": 1, "TEST-FREE-COFFEE": 1})

                if has_reward_field:
                    free_line = so3.order_line.filtered(lambda l: l.product_id.id == free_coffee.id)[:1]
                    _ = free_line.is_reward_line
                    self.env.cache.set(free_line, free_line._fields["is_reward_line"], True)
                    self.assertTrue(free_line.is_reward_line)
                    so3_reward_by_sku = {
                        row["Sku"]: row["OrderedQuantity"] for row in so3._prepare_monta_lines()
                    }
                    self.assertEqual(
                        so3_reward_by_sku,
                        {"TEST-BUN-1KG": 1, "TEST-FREE-COFFEE": 1},
                        f"Case 3 ({tag}): physical line with is_reward_line=True must still be sent",
                    )

                # 4. Coffee without discount: payload same as before.
                so4 = self.env["sale.order"].sudo().create({
                    "name": f"QA11-COFFEE-ONLY-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [
                        _line(self.coffee, qty=1.0, price=25.0),
                    ],
                })
                pk4, posts4 = _confirm_and_push(so4, switches_on)
                self.assertTrue(pk4.monta_pushed, f"Case 4 ({tag}): order must be sent to Monta")
                self.assertFalse(pk4.monta_push_error, f"Case 4 ({tag}): no push error expected")
                self.assertEqual(len(posts4), 1, f"Case 4 ({tag}): expected 1 POST /order")
                p4 = posts4[0]
                self.assertEqual(p4["WebshopOrderId"], so4.name)
                self.assertEqual(p4["Reference"], pk4.name)
                self.assertEqual(p4["Lines"], expected_coffee_only)
                self.assertEqual(p4["Lines"], posts1[0]["Lines"])
                self.assertEqual(p4["Lines"], posts2[0]["Lines"])
                self.assertEqual(p4["ConsumerDetails"], posts1[0]["ConsumerDetails"])
                self.assertEqual(p4["Invoice"]["PaymentMethodDescription"], "Odoo Order")
                self.assertAlmostEqual(p4["Invoice"]["AmountInclTax"], float(so4.amount_total), places=2)
                self.assertAlmostEqual(p4["Invoice"]["TotalTax"], 0.0, places=2)
                self.assertEqual(p4["Invoice"]["WebshopFactuurID"], pk4.id)
                self.assertEqual(p4["Invoice"]["Currency"], so4.currency_id.name or "EUR")
                if switches_on:
                    self.assertNotIn("PhoneNumber", p4["ConsumerDetails"]["DeliveryAddress"])
                    self.assertNotIn("EmailAddress", p4["ConsumerDetails"]["DeliveryAddress"])
                else:
                    self.assertEqual(p4["ConsumerDetails"]["DeliveryAddress"]["PhoneNumber"], "0000000000")
                    self.assertEqual(p4["ConsumerDetails"]["DeliveryAddress"]["EmailAddress"], "test@example.com")

                # Fix 2 guard: physical product without SKU still confirms without calling Monta
                so_phys = self.env["sale.order"].sudo().create({
                    "name": f"QA11-PHYS-NOSKU-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [
                        _line(phys_no_sku, qty=1.0, price=15.0),
                    ],
                })
                with patch.object(
                    MontaClient, "request", autospec=True,
                    side_effect=AssertionError("Must not call Monta for physical product without SKU"),
                ):
                    so_phys.action_confirm()
                    self.assertEqual(so_phys.state, "sale")
                    pk_phys = so_phys.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                    self.assertTrue(pk_phys)
                    if switches_on:
                        pk_phys.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
                self.assertFalse(pk_phys.monta_pushed, f"Fix 2 ({tag}): physical product without SKU must not send")
                self.assertTrue(pk_phys.monta_push_error, f"Fix 2 ({tag}): missing SKU error must be recorded")

        # ------------------------------------------------------------------
        # Last Fixes A & B — real Odoo tests tagged monta_step11
        # ------------------------------------------------------------------
        def test_39_last_a_timeout_at_confirm_one_post_and_extra_once(self):
            prod2_vals = {
                "name": "Test Coffee B LastA",
                "default_code": "TEST-LASTA-B",
                "monta_primary": True,
                "list_price": 18.0,
                "standard_price": 9.0,
                "company_id": self.company.id,
            }
            if "is_storable" in self.env["product.product"]._fields:
                prod2_vals.update({"type": "consu", "is_storable": True})
            else:
                prod2_vals["type"] = "product"
            prod_b = self.env["product.product"].sudo().create(prod2_vals)
            for prod in (self.coffee, prod_b):
                q = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                    "product_id": prod.id,
                    "location_id": self.warehouse.lot_stock_id.id,
                    "inventory_quantity": 500.0,
                })
                q.action_apply_inventory()

            for switches_on in (False, True):
                tag = "ON" if switches_on else "OFF"
                self.cfg.write({
                    "is_staging_mode": False,
                    "use_fixed_renewal_order_id": switches_on,
                    "validate_only_on_monta_shipped": switches_on,
                    "enable_error_classification_and_tickets": switches_on,
                })

                # 1. POST times out at order confirmation -> exactly ONE POST (no duplicate POST!)
                timeout_posts = []

                def fake_timeout(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        timeout_posts.append(payload)
                        return 0, {"error": "Read timed out"}
                    return 404, {}

                so_to = self.env["sale.order"].sudo().create({
                    "name": f"LASTA-TIMEOUT-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [Command.create({
                        "product_id": self.coffee.id,
                        "product_uom_qty": 1.0,
                    })],
                })
                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_timeout):
                    so_to.action_confirm()
                    pk_to = so_to.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                    self.assertTrue(pk_to)
                    if switches_on:
                        self.assertEqual(len(timeout_posts), 0, "Step 2 ON must queue post-commit without POST during confirm")
                        self.assertEqual(pk_to.monta_push_state, "pending")
                        pk_to.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
                    self.assertEqual(len(timeout_posts), 1, f"Timeout at confirm ({tag}) must produce exactly 1 POST")
                    self.assertFalse(pk_to.monta_pushed)

                # 2. Extra quantity (1 -> 3) after sending is still sent exactly once
                ok_posts_qty = []

                def fake_ok_qty(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        ok_posts_qty.append(payload)
                    return 200, {"OrderId": 91100 + len(ok_posts_qty)}

                so_qty = self.env["sale.order"].sudo().create({
                    "name": f"LASTA-QTY-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [Command.create({
                        "product_id": self.coffee.id,
                        "product_uom_qty": 1.0,
                    })],
                })
                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_ok_qty):
                    so_qty.action_confirm()
                    pk_q1 = so_qty.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                    if switches_on:
                        pk_q1.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
                    self.assertEqual(len(ok_posts_qty), 1)
                    self.assertTrue(pk_q1.monta_pushed)

                    if getattr(so_qty, "locked", False):
                        so_qty.action_unlock()
                    so_qty.order_line[:1].write({"product_uom_qty": 3.0})
                    out_q = so_qty.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing").sorted("id")
                    self.assertEqual(len(out_q), 2)
                    pk_q2 = out_q[1]
                    if switches_on:
                        self.assertEqual(pk_q2.monta_push_state, "pending")
                        pk_q2.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
                    self.assertEqual(len(ok_posts_qty), 2, f"Extra qty ({tag}) must send exactly once")
                    self.assertEqual(pk_q2.monta_webshop_order_id, f"{so_qty.name}-PICK{pk_q2.id}")
                    self.assertTrue(pk_q2.monta_pushed)

                # 3. New product after sending is still sent exactly once
                ok_posts_new = []

                def fake_ok_new(self_client, order, method, path, payload=None, headers=None):
                    if method == "POST":
                        ok_posts_new.append(payload)
                    return 200, {"OrderId": 91200 + len(ok_posts_new)}

                so_np = self.env["sale.order"].sudo().create({
                    "name": f"LASTA-NEWP-{tag}",
                    "partner_id": self.bun_partner.id,
                    "company_id": self.company.id,
                    "warehouse_id": self.warehouse.id,
                    "order_line": [Command.create({
                        "product_id": self.coffee.id,
                        "product_uom_qty": 1.0,
                    })],
                })
                with patch.object(MontaClient, "request", autospec=True, side_effect=fake_ok_new):
                    so_np.action_confirm()
                    pk_n1 = so_np.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
                    if switches_on:
                        pk_n1.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
                    self.assertEqual(len(ok_posts_new), 1)
                    self.assertTrue(pk_n1.monta_pushed)

                    if getattr(so_np, "locked", False):
                        so_np.action_unlock()
                    self.env["sale.order.line"].sudo().create({
                        "order_id": so_np.id,
                        "product_id": prod_b.id,
                        "product_uom_qty": 1.0,
                    })
                    out_n = so_np.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing").sorted("id")
                    self.assertEqual(len(out_n), 2)
                    pk_n2 = out_n[1]
                    if switches_on:
                        self.assertEqual(pk_n2.monta_push_state, "pending")
                        pk_n2.with_context(monta_push_now=True, monta_finish_pending=True).action_push_to_monta()
                    self.assertEqual(len(ok_posts_new), 2, f"New product ({tag}) must send exactly once")
                    self.assertEqual(pk_n2.monta_webshop_order_id, f"{so_np.name}-PICK{pk_n2.id}")
                    self.assertTrue(pk_n2.monta_pushed)

        def test_40_last_b_lock_flush_error_raises_lock_query_error_returns_false(self):
            class _SimulatedSerializationError(Exception):
                pgcode = "40001"

            class _SimulatedLockNotAvailable(Exception):
                pgcode = "55P03"

            so = self.env["sale.order"].sudo().create({
                "name": "LASTB-LOCK-FLUSH",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": self.coffee.id,
                    "product_uom_qty": 1.0,
                })],
            })
            so.with_context(monta_skip_push=True).action_confirm()
            pk = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]

            # 1. Error from env.flush_all() MUST be raised (NOT caught as "locked")
            with patch.object(
                type(self.env),
                "flush_all",
                side_effect=_SimulatedSerializationError("could not serialize access due to concurrent update"),
            ):
                raised_acquire = False
                try:
                    pk._monta_acquire_picking_row_lock()
                except _SimulatedSerializationError:
                    raised_acquire = True
                self.assertTrue(
                    raised_acquire,
                    "_monta_acquire_picking_row_lock must raise flush_all errors instead of returning locked",
                )

                raised_skip = False
                try:
                    pk._monta_try_lock_picking_skip_locked()
                except _SimulatedSerializationError:
                    raised_skip = True
                self.assertTrue(
                    raised_skip,
                    "_monta_try_lock_picking_skip_locked must raise flush_all errors instead of returning locked",
                )

            # 2. Error from the lock query itself MUST be caught as "locked"
            orig_execute = self.env.cr.execute

            def fail_only_on_lock_sql(query, params=None, *args, **kwargs):
                if isinstance(query, str) and "FOR NO KEY UPDATE" in query:
                    raise _SimulatedLockNotAvailable("could not obtain lock on row in relation stock_picking")
                return orig_execute(query, params, *args, **kwargs)

            with patch.object(self.env.cr, "execute", side_effect=fail_only_on_lock_sql):
                acq_res = pk._monta_acquire_picking_row_lock()
                self.assertEqual(acq_res, (False, None, None, None, None, None))
                self.assertFalse(pk._monta_try_lock_picking_skip_locked())

            # 3. Normal path: flush_all() runs BEFORE the lock query and lock succeeds
            #    (cr.savepoint() in Odoo also invokes flush_all(), so check each call separately)
            events = []
            orig_flush = type(self.env).flush_all

            def track_flush(env_self):
                events.append("flush")
                return orig_flush(env_self)

            def track_exec(query, params=None, *args, **kwargs):
                if isinstance(query, str) and "FOR NO KEY UPDATE" in query:
                    events.append("lock_sql")
                return orig_execute(query, params, *args, **kwargs)

            with patch.object(type(self.env), "flush_all", track_flush), \
                 patch.object(self.env.cr, "execute", side_effect=track_exec):
                events.clear()
                acq_ok = pk._monta_acquire_picking_row_lock()
                self.assertTrue(acq_ok[0])
                self.assertIn("flush", events)
                self.assertIn("lock_sql", events)
                self.assertLess(events.index("flush"), events.index("lock_sql"))

                events.clear()
                self.assertTrue(pk._monta_try_lock_picking_skip_locked())
                self.assertIn("flush", events)
                self.assertIn("lock_sql", events)
                self.assertLess(events.index("flush"), events.index("lock_sql"))

        # ------------------------------------------------------------------
        # 1.4.01 — Block removed products & pre-send invoice checks
        # ------------------------------------------------------------------
        def _v1401_make_product(self, name, sku, price=15.0, uom=None):
            vals = {
                "name": name,
                "default_code": sku,
                "monta_sku": sku,
                "monta_primary": True,
                "list_price": price,
                "standard_price": 5.0,
                "company_id": self.company.id,
            }
            if uom:
                vals["uom_id"] = uom.id
                if "uom_po_id" in self.env["product.product"]._fields:
                    vals["uom_po_id"] = uom.id
            if "is_storable" in self.env["product.product"]._fields:
                vals.update({"type": "consu", "is_storable": True})
            else:
                vals["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals["recurring_invoice"] = True
            return self.env["product.product"].sudo().create(vals)

        def _v1401_make_sub_order(self, name, lines_spec):
            """Create a confirmed in-progress subscription SO with recurring products."""
            so_vals = {
                "name": name,
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [
                    Command.create({
                        "product_id": spec["product"].id,
                        "product_uom_qty": spec.get("qty", 1.0),
                        "price_unit": spec.get("price", 15.0),
                        **(
                            {"product_uom": spec["uom"].id}
                            if spec.get("uom")
                            else {}
                        ),
                    })
                    for spec in lines_spec
                ],
            }
            if "plan_id" in self.env["sale.order"]._fields:
                plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if plan:
                    so_vals["plan_id"] = plan.id
            so = self.env["sale.order"].sudo().create(so_vals)
            so.with_context(monta_skip_push=True).action_confirm()
            if "subscription_state" in so._fields:
                so.sudo().write({"subscription_state": "3_progress"})
            return so

        def _v1401_make_invoice(self, name, line_specs, partner=None):
            """Create a posted customer invoice directly with controlled line prices/discounts/sale_line_ids."""
            inv_lines = []
            for spec in line_specs:
                lvals = {
                    "product_id": spec["product"].id,
                    "name": spec["product"].name,
                    "quantity": spec.get("qty", 1.0),
                    "price_unit": spec.get("price_unit", 15.0),
                    "discount": spec.get("discount", 0.0),
                }
                if spec.get("uom"):
                    lvals["product_uom_id"] = spec["uom"].id
                if spec.get("sale_lines"):
                    lvals["sale_line_ids"] = [Command.set([sl.id for sl in spec["sale_lines"]])]
                if "tax_ids" in self.env["account.move.line"]._fields:
                    lvals["tax_ids"] = [Command.clear()]
                inv_lines.append(Command.create(lvals))
            inv = self.env["account.move"].sudo().create({
                "move_type": "out_invoice",
                "name": name,
                "partner_id": (partner or self.bun_partner).id,
                "company_id": self.company.id,
                "invoice_line_ids": inv_lines,
            })
            inv.with_context(monta_skip_push=True).action_post()
            return inv

        def _v1401_with_removed_lines(self, removed_lines):
            """Context manager: marks sale.order.line records as x_moyee_is_removed=True (works with or without external module)."""
            from contextlib import contextmanager

            @contextmanager
            def _ctx():
                SOL = self.env["sale.order.line"]
                sol_cls = type(SOL)
                removed_ids = {sl.id for sl in removed_lines}
                if "x_moyee_is_removed" in SOL._fields:
                    if removed_lines:
                        removed_lines.sudo().write({"x_moyee_is_removed": True})
                    yield
                else:
                    fake_fields = dict(SOL._fields)
                    fake_fields["x_moyee_is_removed"] = True
                    prop = property(lambda rec: bool(rec.id in removed_ids))
                    with patch.object(sol_cls, "_fields", fake_fields), \
                         patch.object(sol_cls, "x_moyee_is_removed", prop, create=True):
                        yield

            return _ctx()

        def _v1401_without_removed_field(self):
            """Context manager: simulates an environment without the external x_moyee_is_removed field."""
            from contextlib import contextmanager

            @contextmanager
            def _ctx():
                SOL = self.env["sale.order.line"]
                sol_cls = type(SOL)
                clean_fields = {k: v for k, v in SOL._fields.items() if k != "x_moyee_is_removed"}
                with patch.object(sol_cls, "_fields", clean_fields):
                    yield

            return _ctx()

        def _v1401_with_reward_lines(self, reward_lines):
            """Context manager: marks sale.order.line records as reward lines without touching loyalty config."""
            from contextlib import contextmanager

            @contextmanager
            def _ctx():
                SOL = self.env["sale.order.line"]
                sol_cls = type(SOL)
                reward_ids = {sl.id for sl in reward_lines}
                prop = property(lambda rec: bool(rec.id in reward_ids))
                with patch.object(sol_cls, "is_reward_line", prop, create=True):
                    yield

            return _ctx()

        def test_41_v1401_removed_free_line_skipped_and_all_removed_no_delivery_dedup(self):
            """Tests 1, 2, 3 & Extra 3: removed free skipped (1 note), all removed + 2 runs (no delivery, 1 note), without field (normal)."""
            self.cfg.write({
                "is_staging_mode": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
                "require_accepted_payment": False,
                "enable_error_classification_and_tickets": False,
            })
            prod_a = self._v1401_make_product("Test Renewal Coffee A", "TEST-R1401-A", price=15.0)
            prod_b = self._v1401_make_product("Test Renewal Coffee B", "TEST-R1401-B", price=12.0)

            # 1. Removed line at price 0 on the invoice: NOT in delivery, ONE note
            so1 = self._v1401_make_sub_order("V1401-T1", [
                {"product": prod_a, "qty": 1.0, "price": 15.0},
                {"product": prod_b, "qty": 2.0, "price": 12.0},
            ])
            sl1_a = so1.order_line.filtered(lambda l: l.product_id == prod_a)[:1]
            sl1_b = so1.order_line.filtered(lambda l: l.product_id == prod_b)[:1]
            inv1 = self._v1401_make_invoice("INV/V1401/T1", [
                {"product": prod_a, "qty": 1.0, "price_unit": 15.0, "sale_lines": [sl1_a]},
                {"product": prod_b, "qty": 2.0, "price_unit": 0.0, "sale_lines": [sl1_b]},
            ])
            posts_1 = []
            with self._v1401_with_removed_lines(sl1_b), \
                 patch.object(
                     MontaClient, "request", autospec=True,
                     side_effect=lambda c, o, m, p, pl=None, h=None: (posts_1.append(pl) if m == "POST" else None) or (200, {"OrderId": 94101}),
                 ):
                pk1 = so1._monta_create_subscription_delivery(invoice=inv1)
            self.assertTrue(pk1)
            self.assertEqual(pk1.move_ids.mapped("product_id"), prod_a)
            self.assertEqual(len(posts_1), 1)
            skip_notes = so1.sudo().message_ids.filtered(lambda m: "Skipped removed product" in (m.body or ""))
            self.assertEqual(len(skip_notes), 1)
            self.assertIn("TEST-R1401-B", skip_notes[0].body)

            # 2 & Extra 3. All lines removed, job runs TWICE: no delivery, ONE note total
            so2 = self._v1401_make_sub_order("V1401-T2", [
                {"product": prod_a, "qty": 1.0, "price": 15.0},
            ])
            sl2_a = so2.order_line[:1]
            inv2 = self._v1401_make_invoice("INV/V1401/T2", [
                {"product": prod_a, "qty": 1.0, "price_unit": 0.0, "sale_lines": [sl2_a]},
            ])
            with self._v1401_with_removed_lines(sl2_a), \
                 patch.object(MontaClient, "request", autospec=True, side_effect=AssertionError("Must not call Monta")):
                pk2_run1 = so2._monta_create_subscription_delivery(invoice=inv2)
                pk2_run2 = so2._monta_create_subscription_delivery(invoice=inv2)
            self.assertFalse(pk2_run1)
            self.assertFalse(pk2_run2)
            self.assertFalse(so2.picking_ids.filtered(lambda p: p.monta_renewal_invoice_id == inv2))
            all_rem_notes = so2.sudo().message_ids.filtered(lambda m: "all product lines were removed" in (m.body or ""))
            self.assertEqual(len(all_rem_notes), 1, "Second run must NOT post a duplicate note")

            # 3. Without x_moyee_is_removed field: normal delivery created & sent
            so3 = self._v1401_make_sub_order("V1401-T3", [
                {"product": prod_a, "qty": 1.0, "price": 15.0},
            ])
            sl3_a = so3.order_line[:1]
            inv3 = self._v1401_make_invoice("INV/V1401/T3", [
                {"product": prod_a, "qty": 1.0, "price_unit": 15.0, "sale_lines": [sl3_a]},
            ])
            posts_3 = []
            with self._v1401_without_removed_field(), \
                 patch.object(
                     MontaClient, "request", autospec=True,
                     side_effect=lambda c, o, m, p, pl=None, h=None: (posts_3.append(pl) if m == "POST" else None) or (200, {"OrderId": 94103}),
                 ):
                pk3 = so3._monta_create_subscription_delivery(invoice=inv3)
            self.assertTrue(pk3)
            self.assertTrue(pk3.monta_pushed)
            self.assertEqual(len(posts_3), 1)

        def test_42_v1401_paid_removed_and_free_non_reward_vs_reward_lines(self):
            """Tests 6, 7 & Extra 1, 2: paid removed shipped (1 note), reward gift free (no note), free non-reward & 100% discount gift (1 note)."""
            self.cfg.write({
                "is_staging_mode": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
                "require_accepted_payment": False,
                "enable_error_classification_and_tickets": False,
            })
            prod_paid = self._v1401_make_product("Test Paid Removed", "TEST-R1401-PAID", price=20.0)
            prod_gift = self._v1401_make_product("Test Gift Coffee", "TEST-R1401-GIFT", price=20.0)
            prod_rew = self._v1401_make_product("Test Reward Coffee", "TEST-R1401-REW", price=20.0)

            # Extra 1: Product paid on the invoice (price_total > 0), removed afterwards -> shipped, NOT blocked, 1 note
            so_paid = self._v1401_make_sub_order("V1401-PAIDREM", [
                {"product": prod_paid, "qty": 2.0, "price": 20.0},
            ])
            sl_paid = so_paid.order_line[:1]
            inv_paid = self._v1401_make_invoice("INV/V1401/PAIDREM", [
                {"product": prod_paid, "qty": 2.0, "price_unit": 20.0, "sale_lines": [sl_paid]},
            ])
            posts_paid = []
            with self._v1401_with_removed_lines(sl_paid), \
                 patch.object(
                     MontaClient, "request", autospec=True,
                     side_effect=lambda c, o, m, p, pl=None, h=None: (posts_paid.append(pl) if m == "POST" else None) or (200, {"OrderId": 94201}),
                 ):
                pk_paid = so_paid._monta_create_subscription_delivery(invoice=inv_paid)
            self.assertTrue(pk_paid)
            self.assertTrue(pk_paid.monta_pushed, "Paid removed product must NOT be blocked")
            self.assertEqual(len(posts_paid), 1)
            paid_notes = so_paid.sudo().message_ids.filtered(
                lambda m: "Removed product was paid on this invoice and is shipped: TEST-R1401-PAID x 2." in (m.body or "")
            )
            self.assertEqual(len(paid_notes), 1)

            # Test 6: Reward gift at price 0 -> sent, NO 'Please check' note
            so_rew = self._v1401_make_sub_order("V1401-REW", [
                {"product": prod_paid, "qty": 1.0, "price": 20.0},
                {"product": prod_rew, "qty": 1.0, "price": 0.0},
            ])
            sl_r_main = so_rew.order_line.filtered(lambda l: l.product_id == prod_paid)[:1]
            sl_r_gift = so_rew.order_line.filtered(lambda l: l.product_id == prod_rew)[:1]
            inv_rew = self._v1401_make_invoice("INV/V1401/REW", [
                {"product": prod_paid, "qty": 1.0, "price_unit": 20.0, "sale_lines": [sl_r_main]},
                {"product": prod_rew, "qty": 1.0, "price_unit": 0.0, "sale_lines": [sl_r_gift]},
            ])
            with self._v1401_with_reward_lines(sl_r_gift), \
                 patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94202})):
                pk_rew = so_rew._monta_create_subscription_delivery(invoice=inv_rew)
            self.assertTrue(pk_rew.monta_pushed)
            self.assertFalse(
                so_rew.sudo().message_ids.filtered(lambda m: "Please check" in (m.body or "")),
                "Reward gift at price 0 must NOT post 'Please check' note",
            )

            # Test 7: Free line (price_unit=0) NOT a reward -> sent, ONE note
            so_free = self._v1401_make_sub_order("V1401-FREE", [
                {"product": prod_gift, "qty": 1.0, "price": 0.0},
            ])
            sl_free = so_free.order_line[:1]
            inv_free = self._v1401_make_invoice("INV/V1401/FREE", [
                {"product": prod_gift, "qty": 1.0, "price_unit": 0.0, "sale_lines": [sl_free]},
            ])
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94203})):
                pk_free = so_free._monta_create_subscription_delivery(invoice=inv_free)
            self.assertTrue(pk_free.monta_pushed)
            free_notes = so_free.sudo().message_ids.filtered(
                lambda m: "Free product in renewal: TEST-R1401-GIFT x 1. Please check." in (m.body or "")
            )
            self.assertEqual(len(free_notes), 1)

            # Extra 2: Gift with unit price 20 and 100% discount (price_total=0), NOT a reward -> sent, ONE note
            so_disc = self._v1401_make_sub_order("V1401-DISC100", [
                {"product": prod_gift, "qty": 1.0, "price": 20.0},
            ])
            sl_disc = so_disc.order_line[:1]
            inv_disc = self._v1401_make_invoice("INV/V1401/DISC100", [
                {"product": prod_gift, "qty": 1.0, "price_unit": 20.0, "discount": 100.0, "sale_lines": [sl_disc]},
            ])
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94204})):
                pk_disc = so_disc._monta_create_subscription_delivery(invoice=inv_disc)
            self.assertTrue(pk_disc.monta_pushed)
            disc_notes = so_disc.sudo().message_ids.filtered(
                lambda m: "Free product in renewal: TEST-R1401-GIFT x 1. Please check." in (m.body or "")
            )
            self.assertEqual(len(disc_notes), 1)

        def test_43_v1401_qty_checks_block_dedup_ticket_and_manual_push_after_fix(self):
            """Tests 4, 5 & Extra 4: qty > inv blocked (no retry, clear error, 1 ticket on 2nd push), corrected -> manual push sends; equal & less -> sent."""
            has_helpdesk = ("helpdesk.ticket" in self.env) and ("helpdesk.team" in self.env)
            team_ref = False
            if has_helpdesk:
                team = self.env["helpdesk.team"].sudo().search([("company_id", "=", self.company.id)], limit=1)
                if not team:
                    team = self.env["helpdesk.team"].sudo().create({"name": "Test Monta Team V1401", "company_id": self.company.id})
                team_ref = str(team.id)

            self.cfg.write({
                "is_staging_mode": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
                "require_accepted_payment": False,
                "enable_error_classification_and_tickets": True,
                **({"support_ticket_team_ref": team_ref} if team_ref else {}),
            })
            prod = self._v1401_make_product("Test Qty Check Coffee", "TEST-R1401-QTY", price=15.0)

            # Test 4 & Extra 4: Delivery qty raised by hand above invoice -> blocked, 1 ticket on 2 pushes, fixed -> sent!
            so = self._v1401_make_sub_order("V1401-QTY-BLK", [{"product": prod, "qty": 2.0, "price": 15.0}])
            sl = so.order_line[:1]
            inv = self._v1401_make_invoice("INV/V1401/QTY-BLK", [
                {"product": prod, "qty": 2.0, "price_unit": 15.0, "sale_lines": [sl]},
            ])
            with patch.object(MontaClient, "request", autospec=True, side_effect=AssertionError("Skipped push")):
                pk = so.with_context(monta_skip_push=True)._monta_create_subscription_delivery(invoice=inv)
            pk.move_ids[:1].sudo().write({"product_uom_qty": 4.0})

            tickets_before = self.env["helpdesk.ticket"].sudo().search_count([]) if has_helpdesk else 0
            notes_before = len(so.sudo().message_ids)

            with patch.object(MontaClient, "request", autospec=True, side_effect=AssertionError("Blocked must not call Monta")):
                ok1 = pk.action_send_renewal_to_monta()
                self.assertFalse(ok1)
                self.assertFalse(pk.monta_pushed)
                self.assertEqual(pk.monta_push_state, "error")
                self.assertIn("TEST-R1401-QTY", pk.monta_push_error)
                self.assertIn("4", pk.monta_push_error)
                self.assertIn("2", pk.monta_push_error)
                # Not retried automatically
                open_retries = self.env["monta.confirmation.retry"].sudo().search([
                    ("picking_id", "=", pk.id),
                    ("operation_type", "=", "outbound_push"),
                    ("state", "in", ["pending", "retrying"]),
                ])
                self.assertFalse(open_retries)

                # Second manual push without correction -> NO second ticket and NO second note
                ok2 = pk.action_send_renewal_to_monta()
                self.assertFalse(ok2)

            if has_helpdesk and team_ref:
                self.assertEqual(
                    self.env["helpdesk.ticket"].sudo().search_count([]) - tickets_before,
                    1,
                    "Second manual push without correction must NOT create a second ticket",
                )
            self.assertEqual(
                len(so.sudo().message_ids) - notes_before,
                1,
                "Second manual push without correction must NOT post a second note",
            )

            # Employee corrects quantity from 4 -> 2 -> manual push succeeds!
            pk.move_ids[:1].sudo().write({"product_uom_qty": 2.0})
            posts_fixed = []
            with patch.object(
                MontaClient, "request", autospec=True,
                side_effect=lambda c, o, m, p, pl=None, h=None: (posts_fixed.append(pl) if m == "POST" else None) or (200, {"OrderId": 94301}),
            ):
                ok3 = pk.action_send_renewal_to_monta()
            self.assertTrue(ok3)
            self.assertTrue(pk.monta_pushed)
            self.assertEqual(len(posts_fixed), 1)

            # Test 5: Less than invoice (1 < 2) -> sent!
            so_less = self._v1401_make_sub_order("V1401-QTY-LESS", [{"product": prod, "qty": 2.0, "price": 15.0}])
            sl_less = so_less.order_line[:1]
            inv_less = self._v1401_make_invoice("INV/V1401/QTY-LESS", [
                {"product": prod, "qty": 2.0, "price_unit": 15.0, "sale_lines": [sl_less]},
            ])
            pk_less = so_less.with_context(monta_skip_push=True)._monta_create_subscription_delivery(invoice=inv_less)
            pk_less.move_ids[:1].sudo().write({"product_uom_qty": 1.0})
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94302})):
                self.assertTrue(pk_less.action_send_renewal_to_monta())
            self.assertTrue(pk_less.monta_pushed)

        def test_44_v1401_kit_microlot_uom_and_skip_extra_return_normal_and_multi_so(self):
            """Tests 8, 9 & Extra 5: kit (phantom BoM), microlot swap same SKU, Box-of-6 UoM, extra/return/normal not checked, combined 2-SO invoice."""
            self.cfg.write({
                "is_staging_mode": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
                "require_accepted_payment": False,
                "enable_error_classification_and_tickets": False,
            })
            # --- 8a. Kit (phantom BoM) ---
            comp1 = self._v1401_make_product("Test Kit Comp 1", "TEST-K1401-C1", price=8.0)
            comp2 = self._v1401_make_product("Test Kit Comp 2", "TEST-K1401-C2", price=7.0)
            kit = self._v1401_make_product("Test Coffee Kit", "TEST-K1401-KIT", price=20.0)
            self.env["mrp.bom"].sudo().create({
                "product_tmpl_id": kit.product_tmpl_id.id,
                "product_id": kit.id,
                "product_qty": 1.0,
                "type": "phantom",
                "company_id": self.company.id,
                "bom_line_ids": [
                    Command.create({"product_id": comp1.id, "product_qty": 2.0}),
                    Command.create({"product_id": comp2.id, "product_qty": 1.0}),
                ],
            })
            so_kit = self._v1401_make_sub_order("V1401-KIT", [{"product": kit, "qty": 2.0, "price": 20.0}])
            sl_kit = so_kit.order_line[:1]
            inv_kit = self._v1401_make_invoice("INV/V1401/KIT", [
                {"product": kit, "qty": 2.0, "price_unit": 20.0, "sale_lines": [sl_kit]},
            ])
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94401})):
                pk_kit = so_kit._monta_create_subscription_delivery(invoice=inv_kit)
            self.assertTrue(pk_kit.monta_pushed, "Kit renewal with equal qty must be sent")

            # Kit component raised above invoice -> blocked!
            inv_kit2 = self._v1401_make_invoice("INV/V1401/KIT2", [
                {"product": kit, "qty": 1.0, "price_unit": 20.0, "sale_lines": [sl_kit]},
            ])
            pk_kit2 = so_kit.with_context(monta_skip_push=True)._monta_create_subscription_delivery(invoice=inv_kit2)
            m_c1 = pk_kit2.move_ids.filtered(lambda m: m.product_id == comp1)[:1]
            if m_c1:
                m_c1.sudo().write({"product_uom_qty": 4.0})  # 4 comp1 = 2 kits > 1 invoiced kit
            else:
                pk_kit2.move_ids[:1].sudo().write({"product_uom_qty": 2.0})
            with patch.object(MontaClient, "request", autospec=True, side_effect=AssertionError("Over-qty kit must block")):
                self.assertFalse(pk_kit2.action_send_renewal_to_monta())
            self.assertFalse(pk_kit2.monta_pushed)
            self.assertEqual(pk_kit2.monta_push_state, "error")

            # --- 8b. Microlot: invoice product != shipped product, SAME SKU -> sent when equal ---
            micro_sub = self._v1401_make_product("Test Microlot Sub", "TEST-MICRO-1401", price=18.0)
            micro_ship = self._v1401_make_product("Test Microlot Harvest", "TEST-MICRO-1401", price=18.0)
            so_micro = self._v1401_make_sub_order("V1401-MICRO", [{"product": micro_sub, "qty": 2.0, "price": 18.0}])
            sl_micro = so_micro.order_line[:1]
            inv_micro = self._v1401_make_invoice("INV/V1401/MICRO", [
                {"product": micro_sub, "qty": 2.0, "price_unit": 18.0, "sale_lines": [sl_micro]},
            ])
            pk_micro = so_micro.with_context(monta_skip_push=True)._monta_create_subscription_delivery(invoice=inv_micro)
            # Replace delivery move with the harvest product (same SKU, even without sale_line_id!)
            pk_micro.move_ids[:1].sudo().write({"product_id": micro_ship.id, "sale_line_id": False})
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94402})):
                self.assertTrue(pk_micro.action_send_renewal_to_monta(), "Microlot swap with same SKU & equal qty must send")
            self.assertTrue(pk_micro.monta_pushed)

            # --- 8c. Other unit of measure (invoice: 2 Boxes of 6 = 12 Units, delivery: 12 Units) -> sent ---
            unit_uom = self.env.ref("uom.product_uom_unit")
            box_6 = self.env["uom.uom"].sudo().create({
                "name": "Box of 6 V1401",
                "category_id": unit_uom.category_id.id,
                "uom_type": "bigger",
                "factor_inv": 6.0,
                "rounding": 0.01,
            })
            prod_uom = self._v1401_make_product("Test UoM Coffee", "TEST-UOM-1401", price=10.0, uom=unit_uom)
            so_uom = self._v1401_make_sub_order("V1401-UOM", [
                {"product": prod_uom, "qty": 2.0, "price": 60.0, "uom": box_6},
            ])
            sl_uom = so_uom.order_line[:1]
            inv_uom = self._v1401_make_invoice("INV/V1401/UOM", [
                {"product": prod_uom, "qty": 2.0, "price_unit": 60.0, "uom": box_6, "sale_lines": [sl_uom]},
            ])
            pk_uom = so_uom.with_context(monta_skip_push=True)._monta_create_subscription_delivery(invoice=inv_uom)
            pk_uom.move_ids[:1].sudo().write({"product_uom": unit_uom.id, "product_uom_qty": 12.0})
            with patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94403})):
                self.assertTrue(pk_uom.action_send_renewal_to_monta(), "12 Units == 2 Boxes of 6 must send")
            self.assertTrue(pk_uom.monta_pushed)

            # --- 9. Extra delivery, return, normal order: NOT checked ---
            pk_extra = so_uom.with_context(monta_skip_push=True)._monta_create_subscription_delivery(
                invoice=inv_uom, force_extra_delivery=True,
            )
            # Duplicate guard may return existing if same invoice -> create an explicit extra picking
            if pk_extra == pk_uom:
                pk_extra = self.env["stock.picking"].sudo().create({
                    "picking_type_id": self.warehouse.out_type_id.id,
                    "partner_id": self.bun_partner.id,
                    "origin": f"{so_uom.name} (Subscription Renewal - {inv_uom.name})",
                    "sale_id": so_uom.id,
                    "location_id": self.warehouse.lot_stock_id.id,
                    "location_dest_id": self.env.ref("stock.stock_location_customers").id,
                    "company_id": self.company.id,
                    "monta_renewal_invoice_id": inv_uom.id,
                    "monta_is_extra_delivery": True,
                    "move_ids": [Command.create({
                        "name": prod_uom.name,
                        "product_id": prod_uom.id,
                        "product_uom_qty": 99.0,
                        "product_uom": unit_uom.id,
                        "location_id": self.warehouse.lot_stock_id.id,
                        "location_dest_id": self.env.ref("stock.stock_location_customers").id,
                        "company_id": self.company.id,
                    })],
                })
                pk_extra.with_context(monta_skip_push=True).action_confirm()
            self.assertIsNone(pk_extra._monta_check_renewal_against_invoice(so_uom))

            # Return (incoming) picking: not checked
            pk_ret = self.env["stock.picking"].sudo().create({
                "picking_type_id": self.warehouse.in_type_id.id,
                "partner_id": self.bun_partner.id,
                "origin": f"{so_uom.name} (Subscription Renewal - {inv_uom.name})",
                "sale_id": so_uom.id,
                "location_id": self.env.ref("stock.stock_location_customers").id,
                "location_dest_id": self.warehouse.lot_stock_id.id,
                "company_id": self.company.id,
                "monta_renewal_invoice_id": inv_uom.id,
            })
            self.assertIsNone(pk_ret._monta_check_renewal_against_invoice(so_uom))

            # Normal (non-renewal) order: not checked
            so_norm = self.env["sale.order"].sudo().create({
                "name": "V1401-NORMAL",
                "partner_id": self.bun_partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({"product_id": prod_uom.id, "product_uom_qty": 1.0})],
            })
            so_norm.with_context(monta_skip_push=True).action_confirm()
            pk_norm = so_norm.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            self.assertIsNone(pk_norm._monta_check_renewal_against_invoice(so_norm))

            # --- Extra 5: One invoice with TWO sale orders, one removed free line -> only that line is left out ---
            prod_s1 = self._v1401_make_product("Test Multi SO1", "TEST-M1401-1", price=15.0)
            prod_s2_keep = self._v1401_make_product("Test Multi SO2 Keep", "TEST-M1401-2K", price=14.0)
            prod_s2_rem = self._v1401_make_product("Test Multi SO2 Rem", "TEST-M1401-2R", price=14.0)
            so_m1 = self._v1401_make_sub_order("V1401-MULTI-1", [{"product": prod_s1, "qty": 1.0, "price": 15.0}])
            so_m2 = self._v1401_make_sub_order("V1401-MULTI-2", [
                {"product": prod_s2_keep, "qty": 1.0, "price": 14.0},
                {"product": prod_s2_rem, "qty": 1.0, "price": 14.0},
            ])
            sl_m1 = so_m1.order_line[:1]
            sl_m2_keep = so_m2.order_line.filtered(lambda l: l.product_id == prod_s2_keep)[:1]
            sl_m2_rem = so_m2.order_line.filtered(lambda l: l.product_id == prod_s2_rem)[:1]
            inv_multi = self._v1401_make_invoice("INV/V1401/MULTI", [
                {"product": prod_s1, "qty": 1.0, "price_unit": 15.0, "sale_lines": [sl_m1]},
                {"product": prod_s2_keep, "qty": 1.0, "price_unit": 14.0, "sale_lines": [sl_m2_keep]},
                {"product": prod_s2_rem, "qty": 1.0, "price_unit": 0.0, "sale_lines": [sl_m2_rem]},
            ])
            with self._v1401_with_removed_lines(sl_m2_rem), \
                 patch.object(MontaClient, "request", autospec=True, return_value=(200, {"OrderId": 94405})):
                pk_multi = so_m1._monta_create_subscription_delivery(invoice=inv_multi)
            self.assertTrue(pk_multi)
            self.assertTrue(pk_multi.monta_pushed, "Combined 2-SO invoice delivery must pass pre-send check")
            self.assertEqual(
                set(pk_multi.move_ids.mapped("product_id").ids),
                {prod_s1.id, prod_s2_keep.id},
                "Only the removed free line from SO2 must be left out",
            )

