# -*- coding: utf-8 -*-
import json
from datetime import datetime
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase, tagged

from ..services.monta_client import MontaClient


@tagged("post_install", "-at_install", "monta_stock_drift")
class TestMontaBunAndStockDrift(TransactionCase):

    def setUp(self):
        super().setUp()
        self.company = self.env.company
        self.cfg = self.env["monta.config"].sudo().get_singleton()

        # Internal Monta/Stock (simulating live location 224)
        self.warehouse = self.env["stock.warehouse"].sudo().search(
            [("company_id", "=", self.company.id)], limit=1
        )
        self.monta_loc = self.env["stock.location"].sudo().create({
            "name": "Monta/Stock",
            "usage": "internal",
            "location_id": self.warehouse.view_location_id.id,
            "company_id": self.company.id,
        })

        self.bundles_partner = self.env["res.partner"].sudo().create({
            "name": "Bundles Nederland B.V.",
            "company_id": self.company.id,
        })
        self.payment_term = self.env["account.payment.term"].sudo().create({
            "name": "30 Days Net (Test)",
            "company_id": self.company.id,
        })

        # Coffee storable product + VERVOER service product
        prod_vals = {
            "name": "Moyee Single Origin 1kg",
            "default_code": "COFFEE-1KG",
            "monta_primary": True,
            "list_price": 25.0,
            "standard_price": 10.0,
            "company_id": self.company.id,
        }
        if "is_storable" in self.env["product.product"]._fields:
            prod_vals.update({"type": "consu", "is_storable": True})
        else:
            prod_vals["type"] = "product"
        self.coffee_product = self.env["product.product"].sudo().create(prod_vals)

        self.vervoer_product = self.env["product.product"].sudo().create({
            "name": "VERVOER",
            "default_code": "VERVOER",
            "type": "service",
            "list_price": 7.70,
            "company_id": self.company.id,
        })

        # Pricelist with custom price 21.50 for COFFEE-1KG and 7.70 for VERVOER
        self.pricelist = self.env["product.pricelist"].sudo().create({
            "name": "Bundles Pricelist (Test 364)",
            "currency_id": self.company.currency_id.id,
            "company_id": self.company.id,
            "item_ids": [
                Command.create({
                    "applied_on": "0_product_variant",
                    "product_id": self.coffee_product.id,
                    "compute_price": "fixed",
                    "fixed_price": 21.50,
                }),
                Command.create({
                    "applied_on": "0_product_variant",
                    "product_id": self.vervoer_product.id,
                    "compute_price": "fixed",
                    "fixed_price": 7.70,
                }),
            ],
        })

        self.coffee_tax = self.env["account.tax"].sudo().create({
            "name": "QA 9 A",
            "amount": 9.0,
            "amount_type": "percent",
            "type_tax_use": "sale",
            "company_id": self.company.id,
        })
        self.transport_tax = self.env["account.tax"].sudo().create({
            "name": "QA 9 B",
            "amount": 9.0,
            "amount_type": "percent",
            "type_tax_use": "sale",
            "company_id": self.company.id,
        })

        # Seed 50 units on-hand in Monta/Stock
        quant = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
            "product_id": self.coffee_product.id,
            "location_id": self.monta_loc.id,
            "inventory_quantity": 50.0,
        })
        quant.action_apply_inventory()

        self.cfg.write({
            "enabled": True,
            "base_url": "https://api-v6.monta.nl",
            "username": "test_user",
            "password": "test_password",
            "enable_route_filter": False,
            "allowed_company_ids": [Command.set([self.company.id])],
            "bun_import_enable": True,
            "bun_booking_mode": "sale_order_per_bun",
            "bun_prefix": "BUN",
            "bun_company_id": self.company.id,
            "bun_partner_id": self.bundles_partner.id,
            "bun_pricelist_id": self.pricelist.id,
            "bun_payment_term_id": self.payment_term.id,
            "bun_transport_product_id": self.vervoer_product.id,
            "bun_coffee_tax_id": self.coffee_tax.id,
            "bun_transport_tax_id": self.transport_tax.id,
            "bun_location_id": self.monta_loc.id,
            "bun_warehouse_id": self.warehouse.id,
            "bun_start_date": "2026-12-01 00:00:00",
            "inbound_receipt_sync_enable": True,
            "inbound_start_date": False,
            "inbound_picking_type_id": self.warehouse.in_type_id.id,
            "inbound_restrict_manual_edit": True,
        })

    # ------------------------------------------------------------------
    # Change 1 & Ticket #7414: BUN import, idempotency, no push-back, errors
    # ------------------------------------------------------------------
    def test_01_bun_import_idempotent_and_never_pushed_to_monta(self):
        orders_payload = {
            "Orders": [
                # November order -> must be ignored (< 2026-12-01)
                {
                    "Order": {
                        "WebshopOrderId": "BUN00099",
                        "MontaEorderGuid": "guid-nov-99",
                        "Shipped": "2026-11-28T14:00:00+01:00",
                        "Deleted": False,
                        "Lines": [{"Sku": "COFFEE-1KG", "OrderedQuantity": 3}],
                    }
                },
                # Valid December BUN order
                {
                    "Order": {
                        "WebshopOrderId": "BUN12345",
                        "MontaEorderGuid": "guid-dec-12345",
                        "Shipped": "2026-12-05T15:30:00+00:00",
                        "Deleted": False,
                        "Lines": [{"Sku": "COFFEE-1KG", "OrderedQuantity": 4}],
                    }
                },
            ]
        }
        colli_payload = {
            "ShippedBoxesOnPallets": [],
            "ShippedBoxesNotOnPallets": [
                {"ShippedProduct": [{"Sku": "COFFEE-1KG", "Quantity": 4}]}
            ],
        }

        post_calls = []

        def fake_request(self_client, order, method, path, payload=None, headers=None):
            if method == "POST":
                post_calls.append((path, payload))
                return 200, {}
            if "updated_since" in path:
                return 200, orders_payload
            if path.startswith("order?created_since="):
                return 200, []
            if path.endswith("/colli"):
                return 200, colli_payload
            return 404, {}

        with patch.object(
            MontaClient,
            "request",
            autospec=True,
            side_effect=fake_request,
        ):
            svc = self.env["monta.outbound.import.service"].sudo()
            res1 = svc.run_outbound_import()
            self.assertEqual(res1["fetched"], 1, "November BUN00099 must be ignored")
            self.assertEqual(res1["created"], 1)
            self.assertEqual(res1["errors"], 0)
            self.assertEqual(len(post_calls), 0, "BUN import must NEVER push back to Monta")

            so = self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN12345")], limit=1)
            self.assertTrue(so, "BUN12345 Sale Order should be created")
            self.assertTrue(so.monta_bun_import)
            self.assertEqual(so.state, "sale")
            self.assertFalse(so.invoice_ids, "No invoice should be created per BUN order")

            coffee_line = so.order_line.filtered(lambda l: l.product_id == self.coffee_product)
            vervoer_line = so.order_line.filtered(lambda l: l.product_id == self.vervoer_product)
            self.assertEqual(coffee_line.product_uom_qty, 4.0)
            self.assertAlmostEqual(coffee_line.price_unit, 21.50, places=2)
            self.assertEqual(coffee_line.tax_id.ids, [self.coffee_tax.id])
            self.assertEqual(vervoer_line.product_uom_qty, 1.0)
            self.assertAlmostEqual(vervoer_line.price_unit, 7.70, places=2)
            self.assertEqual(vervoer_line.tax_id.ids, [self.transport_tax.id])

            picking = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
            self.assertEqual(len(picking), 1)
            self.assertFalse(picking._is_monta_push_eligible(), "BUN picking must never be push-eligible")
            self.assertEqual(picking.state, "done")
            self.assertEqual(picking.location_id.id, self.monta_loc.id)
            self.assertEqual(picking.date_done, datetime(2026, 12, 5, 15, 30, 0))

            # Second run must be strictly idempotent (zero duplicates)
            res2 = svc.run_outbound_import()
            self.assertEqual(res2["created"], 0)
            self.assertEqual(res2["skipped_existing"], 1)

    def test_02_bun_unknown_sku_and_low_stock_leave_delivery_open(self):
        orders_payload = {
            "Orders": [
                {
                    "Order": {
                        "WebshopOrderId": "BUN_BAD_SKU",
                        "MontaEorderGuid": "guid-bad-sku",
                        "Shipped": "2026-12-06T10:00:00+00:00",
                        "Deleted": False,
                        "Lines": [
                            {"Sku": "COFFEE-1KG", "OrderedQuantity": 2},
                            {"Sku": "NON-EXISTENT-SKU", "OrderedQuantity": 1},
                        ],
                    }
                },
                {
                    "Order": {
                        "WebshopOrderId": "BUN_LOW_STOCK",
                        "MontaEorderGuid": "guid-low-stock",
                        "Shipped": "2026-12-06T11:00:00+00:00",
                        "Deleted": False,
                        "Lines": [{"Sku": "COFFEE-1KG", "OrderedQuantity": 999}],
                    }
                },
            ]
        }

        def fake_request(self_client, order, method, path, payload=None, headers=None):
            if "updated_since" in path:
                return 200, orders_payload
            if path.startswith("order?created_since="):
                return 200, []
            return 404, {}

        with patch.object(
            MontaClient,
            "request",
            autospec=True,
            side_effect=fake_request,
        ):
            res = self.env["monta.outbound.import.service"].sudo().run_outbound_import()
            self.assertEqual(res["created"], 2)
            self.assertEqual(res["errors"], 2)

            so_bad = self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN_BAD_SKU")], limit=1)
            self.assertTrue(so_bad)
            self.assertNotEqual(so_bad.picking_ids[:1].state, "done", "Unknown SKU order picking must remain open")

            so_low = self.env["sale.order"].sudo().search([("client_order_ref", "=", "BUN_LOW_STOCK")], limit=1)
            self.assertTrue(so_low)
            self.assertNotEqual(so_low.picking_ids[:1].state, "done", "Low stock order picking must remain open")

    # ------------------------------------------------------------------
    # Change 5: Primary SKU uniqueness constraint
    # ------------------------------------------------------------------
    def test_03_monta_primary_uniqueness_constraint(self):
        with self.assertRaises(ValidationError):
            self.env["product.product"].sudo().create({
                "name": "Duplicate Coffee Variant",
                "default_code": "COFFEE-1KG",
                "monta_primary": True,
                "company_id": self.company.id,
            })

    # ------------------------------------------------------------------
    # Change 3: Monta /inbounds receipt validation & manual edit block
    # ------------------------------------------------------------------
    def test_04_inbound_receipt_sync_and_manual_guard(self):
        po = self.env["purchase.order"].sudo().create({
            "partner_id": self.bundles_partner.id,
            "company_id": self.company.id,
            "picking_type_id": self.warehouse.in_type_id.id,
            "order_line": [
                Command.create({
                    "product_id": self.coffee_product.id,
                    "name": self.coffee_product.name,
                    "product_qty": 10.0,
                    "product_uom": self.coffee_product.uom_id.id,
                    "price_unit": 8.0,
                })
            ],
        })
        po.button_confirm()
        in_picking = po.picking_ids[:1]
        in_picking.sudo().with_context(monta_automated_inbound=True).write({
            "location_dest_id": self.monta_loc.id
        })

        # Non-override user must be blocked from manually validating Monta/IN receipt
        basic_user = self.env["res.users"].sudo().create({
            "name": "Warehouse Clerk",
            "login": "clerk_monta_test",
            "groups_id": [Command.set([
                self.env.ref("base.group_user").id,
                self.env.ref("stock.group_stock_user").id,
            ])],
        })
        with self.assertRaises(UserError):
            in_picking.with_user(basic_user).button_validate()

        # Automated Monta /inbounds sync validates receipt with Monta's quantity & date
        inbounds_payload = [
            {
                "Id": 5001,
                "Sku": "COFFEE-1KG",
                "Quantity": 12,  # Over-delivery (12 vs 10 expected)
                "Created": "2026-12-10T09:15:00+00:00",
                "Type": "Inbound",
                "Quarantaine": False,
                "InboundForecastReference": po.name,
            }
        ]

        def fake_inb_request(self_client, order, method, path, payload=None, headers=None):
            if path.startswith("inbounds?sinceid="):
                return 200, inbounds_payload if "sinceid=0" in path else []
            return 404, {}

        with patch.object(
            MontaClient,
            "request",
            autospec=True,
            side_effect=fake_inb_request,
        ):
            res = self.env["monta.inbound.receipt.service"].sudo().run_inbound_receipt_sync()
            self.assertEqual(res["booked"], 1)
            self.assertEqual(in_picking.state, "done")
            self.assertTrue(in_picking.monta_over_delivery)
            self.assertEqual(in_picking.date_done, datetime(2026, 12, 10, 9, 15, 0))

    # ------------------------------------------------------------------
    # Change 6: Report-only monta.stock.diff without auto-adjusting quants
    # ------------------------------------------------------------------
    def test_05_nightly_stock_diff_report_only(self):
        before_qty = self.env["monta.outbound.import.service"].sudo()._get_on_hand_at_location(
            self.coffee_product, self.monta_loc
        )
        products_payload = {
            "Products": [
                {
                    "Product": {
                        "Sku": "COFFEE-1KG",
                        "Stock": {
                            "StockAll": 10,
                            "StockInWarehouse": 10,
                            "StockReserved": 2,
                            "StockInTransit": 0,
                            "StockQuarantaine": 0,
                            "StockBlocked": 0,
                        },
                    }
                }
            ]
        }

        def fake_prod_request(self_client, order, method, path, payload=None, headers=None):
            if path.startswith("products?page=0"):
                return 200, products_payload
            return 200, {"Products": []}

        with patch.object(
            MontaClient,
            "request",
            autospec=True,
            side_effect=fake_prod_request,
        ):
            summary = self.env["monta.stock.diff"].sudo().run_stock_diff_check()
            self.assertGreaterEqual(summary["alerts"], 1)

            after_qty = self.env["monta.outbound.import.service"].sudo()._get_on_hand_at_location(
                self.coffee_product, self.monta_loc
            )
            self.assertEqual(before_qty, after_qty, "monta.stock.diff must NEVER modify Odoo stock quants")

            diff_rec = self.env["monta.stock.diff"].sudo().search([("sku", "=", "COFFEE-1KG")], limit=1)
            self.assertTrue(diff_rec)
            self.assertEqual(diff_rec.monta_qty, 10.0)
            self.assertEqual(diff_rec.odoo_qty, before_qty)
            self.assertTrue(diff_rec.exceeds_threshold)

    # ------------------------------------------------------------------
    # Change 2 & Change 4: Deferred validation on push + exponential backoff
    # ------------------------------------------------------------------
    def test_06_deferred_validation_until_shipped_and_retry_backoff(self):
        so = self.env["sale.order"].sudo().create({
            "partner_id": self.bundles_partner.id,
            "company_id": self.company.id,
            "warehouse_id": self.warehouse.id,
            "order_line": [
                Command.create({
                    "product_id": self.coffee_product.id,
                    "product_uom_qty": 3.0,
                })
            ],
        })

        def fake_push_and_ship(self_client, order, method, path, payload=None, headers=None):
            if method == "POST" and path == "/order":
                return 200, {"OrderId": so.name}
            if path.endswith("/colli"):
                return 200, {
                    "ShippedBoxesNotOnPallets": [
                        {"ShippedProduct": [{"Sku": "COFFEE-1KG", "Quantity": 3}]}
                    ]
                }
            return 200, {}

        with patch.object(MontaClient, "request", autospec=True, side_effect=fake_push_and_ship):
            so.action_confirm()
            picking = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")[:1]
            picking.sudo().write({"location_id": self.monta_loc.id})
            picking.move_ids.sudo().write({"location_id": self.monta_loc.id})
            if not picking.monta_pushed:
                picking.action_push_to_monta()

            self.assertTrue(picking.monta_pushed)
            self.assertNotEqual(
                picking.state, "done",
                "Picking must stay open at push time until Monta reports Shipped",
            )

            # Now simulate Monta status sync reporting Shipped
            meta = {
                "status_raw": json.dumps({
                    "order": {
                        "WebshopOrderId": so.name,
                        "Shipped": "2026-12-12T16:45:00+00:00",
                    }
                })
            }
            ok = picking._monta_validate_on_shipped_confirmation(webshop_order_id=so.name, meta=meta)
            self.assertTrue(ok)
            self.assertEqual(picking.state, "done")
            self.assertEqual(picking.date_done, datetime(2026, 12, 12, 16, 45, 0))

        # Verify exponential backoff retry progression (15m -> 30m)
        Retry = self.env["monta.confirmation.retry"].sudo()
        r1 = Retry.record_failure(picking, "shipment_confirm", so.name, "Temp failure 1")
        first_next = r1.next_retry_at
        self.assertEqual(r1.attempt_count, 1)
        r2 = Retry.record_failure(picking, "shipment_confirm", so.name, "Temp failure 2")
        self.assertEqual(r2.id, r1.id)
        self.assertEqual(r2.attempt_count, 2)
        self.assertGreater(r2.next_retry_at, first_next)
