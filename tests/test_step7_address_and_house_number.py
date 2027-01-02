# -*- coding: utf-8 -*-
"""
Step 7 (Issue 8) Comprehensive Verification Suite — Address & House Number
==========================================================================

Tests BOTH:
  1. Simulated local unit tests (`python3 -m unittest tests/test_step7_address_and_house_number.py`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step7`)

Covers every Step 7 requirement and all 7 review corrections:
  - Every row of the Step 7 table and every point 2 case, both with Odoo fields
    (street_name, street_number, street_number2) filled and with them empty.
  - Street names with numbers/ordinals: "Plein 1944 12", "Straat van 1940 5 A",
    "2e Kerkstraat 14", "1e Jan Steenstraat 88-2", "Laan 40-45 12".
  - Correction 1: two separate numbers at the end ("Kerkstraat 38 1" -> 38/1,
    "Kerkstraat 5 2 hoog" -> 5/"2 hoog", "Plein 1944 12" -> Plein 1944/12,
    "Laan 40-45 12" -> Laan 40-45/12).
  - Correction 2: year at end ("Plein 1944" + street2 "12", also with street_number="1944";
    "3 Place du 8 mai 1945", also with street_number="1945"; "12 bis Rue de Rivoli";
    "Plein 1944" alone -> full street, number "1", 1 warning).
  - Correction 3: street2 with only a number ("Kerkstraat"+"12", "Kerkstraat"+"12 A",
    "Kerkstraat 38"+"2", "Kerkstraat 12"+"12") with Odoo fields filled & empty.
  - Correction 4 & Q3: never send empty house number or "0"; always fallback "1" + 1 warning.
  - Q1: long street2 (up to 255 chars) in HouseNumberAddition with NO truncation, real
    addition first (e.g. "A, c/o Receptie").
  - Q2: keep exact phone/email order (invoice -> customer -> delivery; phone then mobile);
    omit key ONLY when all are empty; never send 0000AA, TestCity, 0000000000, test@example.com.
  - Switch `use_improved_address_split` default OFF -> exact legacy payload.
  - Pickup point orders (monta_shipper_code) stay unchanged until Step 8.
  - Missing delivery street, postcode (including country IE), city -> 0 HTTP calls, clear
    error naming missing field(s), ONE ticket (zero customer emails) even after 3 retries;
    Step 5 OFF -> alert + error status, 0 tickets; fixing address + "Push to Monta" works.
  - Empty invoice address -> order IS sent using complete delivery address in payload only;
    invoice partner in Odoo is never modified.
  - Empty country -> keeps "NL" + adds it to the one-time internal warning on delivery.
  - Correction 5: first delivery sent -> address changed -> first delivery NOT sent again ->
    next renewal delivery IS sent with the new address.
  - Correction 6: address check & warning also apply on manual/forced send and retry jobs;
    if address is fixed and later broken again before sending, error shows again.
  - Correction 7: unexpected splitter exception falls back to split_street_legacy, logs ONLY
    the delivery name (zero PII), and sends the order.
  - Rule 4j: zero customer names or addresses in server logs (_logger).
"""
import copy
import importlib
import logging
import os
import unittest
from datetime import date, datetime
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
    from tests import test_step2_no_double_renewals as _s2
    from tests import test_step5_errors_and_retries as _s5

    _SimRecordSet = _s2._SimRecordSet
    _SimDB = _s2._SimDB
    _SimCursor = _s2._SimCursor
    _SimRegistry = _s2._SimRegistry

    RealAddressMod = importlib.import_module("monta_pkg.utils.address")
    RealConfig = importlib.import_module("monta_pkg.models.monta_config").MontaConfig
    RealSaleOrder = importlib.import_module("monta_pkg.models.sale_order").SaleOrder
    RealStockPicking = importlib.import_module("monta_pkg.models.stock_picking").StockPicking
    RealRetry = importlib.import_module("monta_pkg.models.monta_confirmation_retry").MontaConfirmationRetry

    class _SimCountry(_SimRecordSet):
        _name = "res.country"
        _fields = {"name": True, "code": True}

    class _SimCurrency(_SimRecordSet):
        _name = "res.currency"
        _fields = {"name": True}

    class _Step7Config(_s5._Step5Config):
        _fields = dict(_s5._Step5Config._fields, **{
            "use_improved_address_split": True,
            "origin": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "use_improved_address_split": False,
                "origin": "",
            })
            return d

    class _Step7Partner(_s5._Step5Partner):
        _fields = dict(_s5._Step5Partner._fields, **{
            "company_name": True,
            "street2": True,
            "street_name": True,
            "street_number": True,
            "street_number2": True,
            "mobile": True,
            "country_id": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "company_name": "",
                "street2": "",
                "street_name": "",
                "street_number": "",
                "street_number2": "",
                "mobile": "",
                "country_id": False,
            })
            return d

        @property
        def country_id(self):
            cid = self._raw().get("country_id")
            return self.env["res.country"].browse(cid) if cid else self.env["res.country"].browse()

    class _Step7SaleOrderLine(_s2._SimSaleOrderLine):
        _fields = dict(_s2._SimSaleOrderLine._fields, **{
            "price_tax": True,
            "is_delivery": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({"price_tax": 2.25, "is_delivery": False})
            return d

    class _SimSelectionField:
        def __init__(self, selection):
            self.selection = selection

    class _Step7SaleOrder(_s5._Step5SaleOrder):
        _fields = dict(_s5._Step5SaleOrder._fields, **{
            "partner_invoice_id": True,
            "partner_shipping_id": True,
            "client_order_ref": True,
            "amount_total": True,
            "currency_id": True,
            "monta_shipper_code": True,
            "monta_shipper_options": True,
            "monta_delivery_type": _SimSelectionField([("standard", "Standard"), ("next_day", "Next Day")]),
            "monta_requested_delivery_date": True,
            "monta_order_id": True,
            "monta_sync_state": True,
            "monta_needs_sync": True,
            "monta_retry_count": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "partner_invoice_id": False,
                "partner_shipping_id": False,
                "client_order_ref": "",
                "amount_total": 25.0,
                "currency_id": False,
                "monta_shipper_code": False,
                "monta_shipper_options": False,
                "monta_delivery_type": False,
                "monta_requested_delivery_date": False,
                "monta_order_id": False,
                "monta_sync_state": "draft",
                "monta_needs_sync": False,
                "monta_retry_count": 0,
            })
            return d

        @property
        def partner_invoice_id(self):
            pid = self._raw().get("partner_invoice_id")
            return self.env["res.partner"].browse(pid) if pid else self.partner_id

        @property
        def partner_shipping_id(self):
            pid = self._raw().get("partner_shipping_id")
            return self.env["res.partner"].browse(pid) if pid else self.partner_id

        @property
        def currency_id(self):
            cid = self._raw().get("currency_id")
            if cid:
                return self.env["res.currency"].browse(cid)
            eur = self.env["res.currency"].search([], limit=1)
            return eur if eur else self.env["res.currency"].create({"name": "EUR"})

        def _monta_config(self):
            return self.env["monta.config"].sudo().get_for_company(self.company_id)

        def _is_company_allowed(self):
            return bool(self._monta_config())

        def _prepare_monta_lines(self):
            return [{"Sku": "ESP-1KG", "OrderedQuantity": 1, "Description": "ESP-1KG"}]

        _split_street = RealSaleOrder._split_street
        _monta_pick_phone = RealSaleOrder._monta_pick_phone
        _monta_pick_email = RealSaleOrder._monta_pick_email
        _split_partner_street_improved = RealSaleOrder._split_partner_street_improved
        _monta_build_improved_addresses = RealSaleOrder._monta_build_improved_addresses
        _monta_check_address_before_push = RealSaleOrder._monta_check_address_before_push
        _prepare_monta_order_payload = RealSaleOrder._prepare_monta_order_payload
        _action_send_to_monta = RealSaleOrder._action_send_to_monta
        action_manual_send_to_monta = RealSaleOrder.action_manual_send_to_monta

    class _Step7Picking(_s5._Step5Picking):
        _fields = dict(_s5._Step5Picking._fields, **{
            "monta_address_warning_flags": True,
            "monta_address_error_alert_key": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "monta_address_warning_flags": False,
                "monta_address_error_alert_key": False,
            })
            return d

        def _prepare_monta_lines(self):
            return [{"Sku": "ESP-1KG", "OrderedQuantity": 1, "Description": "ESP-1KG"}]

        _monta_post_address_warnings_once = RealStockPicking._monta_post_address_warnings_once
        _monta_handle_missing_delivery_address = RealStockPicking._monta_handle_missing_delivery_address
        _monta_prepare_payload = RealStockPicking._monta_prepare_payload
        _monta_finalize_sent_picking = RealStockPicking._monta_finalize_sent_picking
        _monta_queue_push_after_commit = RealStockPicking._monta_queue_push_after_commit
        _monta_execute_push_locked = RealStockPicking._monta_execute_push_locked
        action_push_to_monta = RealStockPicking.action_push_to_monta
        action_send_renewal_to_monta = RealStockPicking.action_send_renewal_to_monta

    class _Step7Env(_s5._Step5Env):
        def __init__(self, db, registry, cursor=None, context=None):
            super().__init__(db, registry, cursor=cursor, context=context)
            self._models["res.country"] = _SimCountry(self)
            self._models["res.currency"] = _SimCurrency(self)
            self._models["monta.config"] = _Step7Config(self)
            self._models["res.partner"] = _Step7Partner(self)
            self._models["sale.order.line"] = _Step7SaleOrderLine(self)
            self._models["sale.order"] = _Step7SaleOrder(self)
            self._models["stock.picking"] = _Step7Picking(self)

    class _Step7Cursor(_s5._Step5Cursor):
        def _make_env(self, ctx=None):
            return _Step7Env(self._db, self._registry, cursor=self, context=ctx or {})

    class _Step7Registry(_s5._Step5Registry):
        def __init__(self, db, helpdesk_installed=True):
            super().__init__(db, helpdesk_installed=helpdesk_installed)
            self.http_responses = []

            def _queued_handler(method, path, payload):
                if self.http_responses:
                    return self.http_responses.pop(0)
                return 200, {"OrderId": "M-OK"}

            self.http_handler = _queued_handler

        def cursor(self):
            return _Step7Cursor(self._db, self)

    _orig_wc7 = _SimRecordSet.with_context

    def _step7_with_context(self, *args, **kwargs):
        if isinstance(self.env, _Step7Env):
            ctx = dict(self.env.context)
            if args and isinstance(args[0], dict):
                ctx.update(args[0])
            ctx.update(kwargs)
            new_env = _Step7Env(self.env._db, self.env.registry, cursor=self.env.cr, context=ctx)
            return self.__class__(new_env, list(self._ids))
        return _orig_wc7(self, *args, **kwargs)

    class _ListLogHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append(self.format(record))

    class TestStep7AddressAndHouseNumberUnit(unittest.TestCase):
        """Local simulated unit tests covering all Step 7 requirements & Corrections 1-7."""

        def setUp(self):
            self._p_wc = patch.object(_SimRecordSet, "with_context", _step7_with_context)
            self._p_wc.start()
            self.addCleanup(self._p_wc.stop)

            self.db = _SimDB()
            self.reg = _Step7Registry(self.db, helpdesk_installed=True)
            self.cr = self.reg.cursor()
            self.env = _Step7Env(self.db, self.reg, cursor=self.cr)

            self.nl = self.env["res.country"].create({"name": "Netherlands", "code": "NL"})
            self.be = self.env["res.country"].create({"name": "Belgium", "code": "BE"})
            self.ie = self.env["res.country"].create({"name": "Ireland", "code": "IE"})
            self.eur = self.env["res.currency"].create({"name": "EUR"})
            self.comp = self.env["res.company"].create({"name": "Moyee NL"})
            self.uom = self.env["uom.uom"].create({"name": "Units"})
            self.coffee = self.env["product.product"].create({
                "name": "Moyee Espresso 1kg",
                "default_code": "ESP-1KG",
                "type": "consu",
                "uom_id": self.uom.id,
            })
            self.src_loc = self.env["stock.location"].create({"name": "Monta/Stock", "usage": "internal"})
            self.dst_loc = self.env["stock.location"].create({"name": "Customers", "usage": "customer"})
            self.out_type = self.env["stock.picking.type"].create({
                "code": "outgoing",
                "company_id": self.comp.id,
                "default_location_src_id": self.src_loc.id,
                "default_location_dest_id": self.dst_loc.id,
            })
            self.wh = self.env["stock.warehouse"].create({
                "name": "Monta WH",
                "company_id": self.comp.id,
                "out_type_id": self.out_type.id,
                "lot_stock_id": self.src_loc.id,
            })
            self.agent_user = self.env["res.users"].create({
                "name": "Support Agent",
                "login": "support_agent",
                "email": "agent@moyeecoffee.com",
                "active": True,
                "share": False,
            })
            self.stage_tmpl = self.env["mail.template"].create({
                "name": "Helpdesk Auto Reply",
                "email_to": "{{ object.partner_email }}",
            })
            self.stage_new = self.env["helpdesk.stage"].create({
                "name": "New",
                "sequence": 1,
                "fold": False,
                "template_id": self.stage_tmpl.id,
            })
            self.team = self.env["helpdesk.team"].create({
                "name": "Customer Care",
                "company_id": self.comp.id,
                "stage_ids": [self.stage_new.id],
            })
            self.cfg = self.env["monta.config"].create({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "u",
                "password": "p",
                "use_fixed_renewal_order_id": False,
                "enable_error_classification_and_tickets": True,
                "use_improved_address_split": False,
                "support_ticket_team_ref": str(self.team.id),
                "allowed_company_ids": [self.comp.id],
                "alert_user_ids": [self.agent_user.id],
            })

        def _make_partner(self, **kwargs):
            vals = {
                "name": "Jan Jansen",
                "company_name": "",
                "street": "Keizersgracht 12",
                "street2": "",
                "street_name": "",
                "street_number": "",
                "street_number2": "",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.nl.id,
                "phone": "0612345678",
                "mobile": "",
                "email": "jan@customer.nl",
            }
            vals.update(kwargs)
            return self.env["res.partner"].create(vals)

        def _make_order_and_picking(
            self,
            name="S7001",
            partner=None,
            partner_invoice=None,
            partner_shipping=None,
            is_sub=False,
            is_renewal=False,
            shipper_code=False,
            invoice_period_start=None,
        ):
            partner = partner or self._make_partner()
            so = self.env["sale.order"].create({
                "name": name,
                "state": "sale",
                "company_id": self.comp.id,
                "partner_id": partner.id,
                "partner_invoice_id": (partner_invoice or partner).id,
                "partner_shipping_id": (partner_shipping or partner).id,
                "warehouse_id": self.wh.id,
                "is_subscription": is_sub,
                "currency_id": self.eur.id,
                "monta_shipper_code": shipper_code,
            })
            self.env["sale.order.line"].create({
                "order_id": so.id,
                "product_id": self.coffee.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
            })
            inv = False
            if is_renewal:
                inv = self.env["account.move"].create({
                    "name": f"INV/{name}/R1",
                    "move_type": "out_invoice",
                    "state": "posted",
                    "invoice_origin": name,
                    "invoice_date": invoice_period_start or date(2027, 2, 1),
                })
                self.env["account.move.line"].create({
                    "move_id": inv.id,
                    "product_id": self.coffee.id,
                    "quantity": 1.0,
                    "price_total": 25.0,
                    "deferred_start_date": invoice_period_start or date(2027, 2, 1),
                })
            origin = f"{name} (Subscription Renewal - {inv.name})" if is_renewal else name
            p = self.env["stock.picking"].create({
                "sale_id": so.id,
                "partner_id": (partner_shipping or partner).id,
                "company_id": self.comp.id,
                "picking_type_id": self.out_type.id,
                "picking_type_code": "outgoing",
                "origin": origin,
                "state": "assigned",
                "monta_pushed": False,
                "monta_renewal_invoice_id": inv.id if inv else False,
            })
            self.env["stock.move"].create({
                "picking_id": p.id,
                "product_id": self.coffee.id,
                "product_uom_qty": 1.0,
            })
            return so, p

        # ------------------------------------------------------------------
        # 1. All Step 7 table rows, Point 2, Point 5, Corrections 1-3
        #    (tested BOTH with Odoo fields filled and empty)
        # ------------------------------------------------------------------
        def test_01_split_street_all_table_point2_and_corrections(self):
            split_street = RealAddressMod.split_street
            cases = [
                # Step 7 table — Odoo fields empty
                (("Keizersgracht 12", "", "", "", ""), ("Keizersgracht", "12", "")),
                (("Davisstraat 38-1", "", "", "", ""), ("Davisstraat", "38", "1")),
                (("Piet Heinkade 181-G", "", "", "", ""), ("Piet Heinkade", "181", "G")),
                (("Nieuwegracht 56 bis", "", "", "", ""), ("Nieuwegracht", "56", "bis")),
                (("Kerkstraat 5 A 2", "", "", "", ""), ("Kerkstraat", "5", "A 2")),
                (("Heidetuin19", "", "", "", ""), ("Heidetuin", "19", "")),
                (("1 Bijloopstraat", "", "", "", ""), ("Bijloopstraat", "1", "")),
                (("Kortrijksesteenweg 33/402", "", "", "", ""), ("Kortrijksesteenweg", "33", "402")),
                (("Plein 1944 12", "", "", "", ""), ("Plein 1944", "12", "")),
                (("12 Rue de Rivoli", "", "", "", ""), ("Rue de Rivoli", "12", "")),
                # Step 7 table — Odoo fields filled (clean & dirty)
                (("Keizersgracht 12", "", "Keizersgracht", "12", ""), ("Keizersgracht", "12", "")),
                (("Davisstraat 38-1", "", "Davisstraat", "38-1", ""), ("Davisstraat", "38", "1")),
                (("Piet Heinkade 181-G", "", "Piet Heinkade", "181-G", ""), ("Piet Heinkade", "181", "G")),
                (("Nieuwegracht 56 bis", "", "Nieuwegracht", "56", "bis"), ("Nieuwegracht", "56", "bis")),
                (("Nieuwegracht 56 bis", "", "Nieuwegracht", "56", ""), ("Nieuwegracht", "56", "bis")),
                (("Kerkstraat 5 A 2", "", "Kerkstraat", "5", "A 2"), ("Kerkstraat", "5", "A 2")),
                (("Kerkstraat 5 A 2", "", "Kerkstraat", "5", ""), ("Kerkstraat", "5", "A 2")),
                (("Heidetuin19", "", "Heidetuin", "19", ""), ("Heidetuin", "19", "")),
                (("1 Bijloopstraat", "", "Bijloopstraat", "1", ""), ("Bijloopstraat", "1", "")),
                (("Kortrijksesteenweg 33/402", "", "Kortrijksesteenweg", "33/402", ""), ("Kortrijksesteenweg", "33", "402")),
                (("Plein 1944 12", "", "Plein 1944", "12", ""), ("Plein 1944", "12", "")),
                (("12 Rue de Rivoli", "", "Rue de Rivoli", "12", ""), ("Rue de Rivoli", "12", "")),
                # Point 5 street names containing numbers/ordinals (empty & filled)
                (("Straat van 1940 5 A", "", "", "", ""), ("Straat van 1940", "5", "A")),
                (("Straat van 1940 5 A", "", "Straat van 1940", "5", "A"), ("Straat van 1940", "5", "A")),
                (("2e Kerkstraat 14", "", "", "", ""), ("2e Kerkstraat", "14", "")),
                (("2e Kerkstraat 14", "", "2e Kerkstraat", "14", ""), ("2e Kerkstraat", "14", "")),
                (("1e Jan Steenstraat 88-2", "", "", "", ""), ("1e Jan Steenstraat", "88", "2")),
                (("1e Jan Steenstraat 88-2", "", "1e Jan Steenstraat", "88-2", ""), ("1e Jan Steenstraat", "88", "2")),
                (("Laan 40-45 12", "", "", "", ""), ("Laan 40-45", "12", "")),
                (("Laan 40-45 12", "", "Laan 40-45", "12", ""), ("Laan 40-45", "12", "")),
                # Point 2 dirty street_number
                (("Kerkstraat 12A", "", "Kerkstraat", "12A", ""), ("Kerkstraat", "12", "A")),
                (("Kerkstraat 12A", "", "", "", ""), ("Kerkstraat", "12", "A")),
                (("Kerkstraat 9a9", "", "Kerkstraat", "9a9", ""), ("Kerkstraat", "9", "a9")),
                (("Kerkstraat 9a9", "", "", "", ""), ("Kerkstraat", "9", "a9")),
                # Point 2 addition in street2 when street_number2 empty (filled & empty)
                (("Kerkstraat 5", "-1", "Kerkstraat", "5", ""), ("Kerkstraat", "5", "1")),
                (("Kerkstraat 5", "-1", "", "", ""), ("Kerkstraat", "5", "1")),
                (("Kerkstraat 5", "-A", "Kerkstraat", "5", ""), ("Kerkstraat", "5", "A")),
                (("Kerkstraat 5", "-A", "", "", ""), ("Kerkstraat", "5", "A")),
                (("Kerkstraat 5", "A 2", "Kerkstraat", "5", ""), ("Kerkstraat", "5", "A 2")),
                (("Kerkstraat 5", "A 2", "", "", ""), ("Kerkstraat", "5", "A 2")),
                # Point 2 street2 repeats number or full address (filled & empty)
                (("Kerkstraat 12a", "12a", "Kerkstraat", "12a", ""), ("Kerkstraat", "12", "a")),
                (("Kerkstraat 12a", "12a", "", "", ""), ("Kerkstraat", "12", "a")),
                (("Kerkstraat 12", "Kerkstraat 12", "Kerkstraat", "12", ""), ("Kerkstraat", "12", "")),
                (("Kerkstraat 12", "Kerkstraat 12", "", "", ""), ("Kerkstraat", "12", "")),
                # Point 2 number only in street2 (filled & empty)
                (("Kerkstraat", "38-1", "Kerkstraat", "", ""), ("Kerkstraat", "38", "1")),
                (("Kerkstraat", "38-1", "", "", ""), ("Kerkstraat", "38", "1")),
                (("Kerkstraat", "12a/3", "Kerkstraat", "", ""), ("Kerkstraat", "12", "a/3")),
                (("Kerkstraat", "12a/3", "", "", ""), ("Kerkstraat", "12", "a/3")),
                (("Kerkstraat", "12 - A", "Kerkstraat", "", ""), ("Kerkstraat", "12", "A")),
                (("Kerkstraat", "12 - A", "", "", ""), ("Kerkstraat", "12", "A")),
                # Point 2 swapped street & street2 (number in street, name in street2)
                (("12", "Kerkstraat", "", "", ""), ("Kerkstraat", "12", "")),
                (("12", "Kerkstraat", "", "12", ""), ("Kerkstraat", "12", "")),
                (("38-1", "Davisstraat", "", "", ""), ("Davisstraat", "38", "1")),
                (("38-1", "Davisstraat", "", "38-1", ""), ("Davisstraat", "38", "1")),
                # Point 2 leading number
                (("12 Kerkstraat", "", "", "", ""), ("Kerkstraat", "12", "")),
                (("12 Kerkstraat", "", "Kerkstraat", "12", ""), ("Kerkstraat", "12", "")),
                (("12a Kerkstraat", "", "", "", ""), ("Kerkstraat", "12", "a")),
                (("12a Kerkstraat", "", "Kerkstraat", "12a", ""), ("Kerkstraat", "12", "a")),
                # Point 2 & Q1 non-addition street2 (building, floor, department, c/o) & Belgium bus 3
                (("Meir 14", "bus 3", "Meir", "14", ""), ("Meir", "14", "bus 3")),
                (("Meir 14", "bus 3", "", "", ""), ("Meir", "14", "bus 3")),
                (("Kerkstraat 5", "Gebouw B, 2e etage", "Kerkstraat", "5", ""), ("Kerkstraat", "5", "Gebouw B, 2e etage")),
                (("Kerkstraat 5A", "c/o Receptie", "Kerkstraat", "5", "A"), ("Kerkstraat", "5", "A, c/o Receptie")),
                (("Kerkstraat 5A", "Afdeling Inkoop - Toren Noord, 4e verdieping", "", "", ""),
                 ("Kerkstraat", "5", "A, Afdeling Inkoop - Toren Noord, 4e verdieping")),
                # Correction 1: two separate numbers at the end
                (("Kerkstraat 38 1", "", "", "", ""), ("Kerkstraat", "38", "1")),
                (("Kerkstraat 38 1", "", "Kerkstraat", "38", "1"), ("Kerkstraat", "38", "1")),
                (("Kerkstraat 5 2 hoog", "", "", "", ""), ("Kerkstraat", "5", "2 hoog")),
                (("Kerkstraat 5 2 hoog", "", "Kerkstraat", "5", "2 hoog"), ("Kerkstraat", "5", "2 hoog")),
                # Correction 2 / Staging Point 2: year rule (1900-2099 is street text ONLY when another number exists)
                (("Plein 1944", "12", "", "", ""), ("Plein 1944", "12", "")),
                (("Plein 1944", "12", "Plein", "1944", ""), ("Plein 1944", "12", "")),
                (("3 Place du 8 mai 1945", "", "", "", ""), ("Place du 8 mai 1945", "3", "")),
                (("3 Place du 8 mai 1945", "", "3 Place du 8 mai", "1945", ""), ("Place du 8 mai 1945", "3", "")),
                (("12 bis Rue de Rivoli", "", "", "", ""), ("Rue de Rivoli", "12", "bis")),
                (("12 bis Rue de Rivoli", "", "Rue de Rivoli", "12", "bis"), ("Rue de Rivoli", "12", "bis")),
                (("Kerkstraat 1948", "", "", "", ""), ("Kerkstraat", "1948", "")),
                (("Kerkstraat 1948", "", "Kerkstraat", "1948", ""), ("Kerkstraat", "1948", "")),
                (("Plein 1944", "", "", "", ""), ("Plein", "1944", "")),
                (("Plein 1944", "", "Plein", "1944", ""), ("Plein", "1944", "")),
                # Staging Point 3: phone (>5 digits), Dutch postcode, date street with Dutch month
                (("015100000000", "Teststraße 27", "", "", ""), ("Teststraße", "27", "")),
                (("015100000000", "Teststraße 27", "015100000000", "999", ""), ("Teststraße", "27", "")),
                (("Teststraße 27", "015100000000", "", "", ""), ("Teststraße", "27", "")),
                (("Kerkstraat 1015pj", "204", "", "", ""), ("Kerkstraat", "204", "")),
                (("Kerkstraat 1015pj", "204", "Kerkstraat", "1015", ""), ("Kerkstraat", "204", "")),
                (("Kerkstraat 1015 PJ", "204", "", "", ""), ("Kerkstraat", "204", "")),
                (("18 Septemberplein", "3", "", "", ""), ("18 Septemberplein", "3", "")),
                (("18 Septemberplein", "3", "Septemberplein", "18", ""), ("18 Septemberplein", "3", "")),
                (("18 Septemberplein 3", "", "", "", ""), ("18 Septemberplein", "3", "")),
                (("18 Septemberplein 3", "", "Septemberplein", "18", ""), ("18 Septemberplein", "3", "")),
                (("5 Meistraat 7", "", "", "", ""), ("5 Meistraat", "7", "")),
                (("5 Meistraat 7", "", "Meistraat", "5", ""), ("5 Meistraat", "7", "")),
                # Staging Point 4: number followed by digit+word
                (("Kerkstraat 12 3hoog", "", "", "", ""), ("Kerkstraat", "12", "3hoog")),
                (("Kerkstraat 12 3hoog", "", "Kerkstraat 12", "3", "hoog"), ("Kerkstraat", "12", "3hoog")),
                # Staging Point 5: trailing comma + duplicate addition
                (("Kerkstraat12a,", "A", "", "", ""), ("Kerkstraat", "12", "a")),
                (("Kerkstraat12a,", "A", "Kerkstraat", "999", ""), ("Kerkstraat", "12", "a")),
                # Staging Point 6: every case with Odoo fields empty AND with a WRONG Odoo number
                (("Kerkstraat", "300 PBA", "", "", ""), ("Kerkstraat", "300", "PBA")),
                (("Kerkstraat", "300 PBA", "Kerkstraat", "999", ""), ("Kerkstraat", "300", "PBA")),
                (("Kerkstraat 15 winkel", "", "", "", ""), ("Kerkstraat", "15", "winkel")),
                (("Kerkstraat 15 winkel", "", "Kerkstraat", "999", ""), ("Kerkstraat", "15", "winkel")),
                (("Kerkstraat 12 boven", "", "", "", ""), ("Kerkstraat", "12", "boven")),
                (("Kerkstraat 12 boven", "", "Kerkstraat", "999", ""), ("Kerkstraat", "12", "boven")),
                (("Kerkstraat 32 Zoetermeer", "", "", "", ""), ("Kerkstraat", "32", "Zoetermeer")),
                (("Kerkstraat 32 Zoetermeer", "", "Kerkstraat", "999", ""), ("Kerkstraat", "32", "Zoetermeer")),
                (("Kerkstraat", "12 Bakkerij", "", "", ""), ("Kerkstraat", "12", "Bakkerij")),
                (("Kerkstraat", "12 Bakkerij", "Kerkstraat", "999", ""), ("Kerkstraat", "12", "Bakkerij")),
                (("Kerkstraat 12abc", "", "", "", ""), ("Kerkstraat", "12", "abc")),
                (("Kerkstraat 12abc", "", "Kerkstraat", "999", ""), ("Kerkstraat", "12", "abc")),
                (("1e Kerkstraat", "24", "", "", ""), ("1e Kerkstraat", "24", "")),
                (("1e Kerkstraat", "24", "1e Kerkstraat", "1e", ""), ("1e Kerkstraat", "24", "")),
                (("2e Kerkstraat 195BIS", "", "", "", ""), ("2e Kerkstraat", "195", "BIS")),
                (("2e Kerkstraat 195BIS", "", "Kerkstraat", "2e", ""), ("2e Kerkstraat", "195", "BIS")),
                (("1e Kerkstraat 91b", "", "", "", ""), ("1e Kerkstraat", "91", "b")),
                (("1e Kerkstraat 91b", "", "Kerkstraat", "1e", ""), ("1e Kerkstraat", "91", "b")),
                (("Kerkstraat 15 C13", "", "", "", ""), ("Kerkstraat", "15", "C13")),
                (("Kerkstraat 15 C13", "", "Kerkstraat 15 C", "13", ""), ("Kerkstraat", "15", "C13")),
                (("Kerkstraat 10 304", "", "", "", ""), ("Kerkstraat", "10", "304")),
                (("Kerkstraat 10 304", "", "Kerkstraat 10", "304", ""), ("Kerkstraat", "10", "304")),
                (("Kerkstraat 80", "80", "", "", ""), ("Kerkstraat", "80", "")),
                (("Kerkstraat 80", "80", "Kerkstraat", "80", ""), ("Kerkstraat", "80", "")),
                (("Kerkstraat 5 Bus 601", "", "", "", ""), ("Kerkstraat", "5", "Bus 601")),
                (("Kerkstraat 5 Bus 601", "", "Kerkstraat 5 Bus", "601", ""), ("Kerkstraat", "5", "Bus 601")),
                # Staging Point 1 step (c): Odoo fields used ONLY when street+street2 have no number
                (("Kerkstraat", "", "Kerkstraat", "38-1", ""), ("Kerkstraat", "38", "1")),
                (("Kerkstraat", "", "Kerkstraat", "181-G", ""), ("Kerkstraat", "181", "G")),
                (("Kerkstraat", "", "Kerkstraat", "12A", ""), ("Kerkstraat", "12", "A")),
                (("Kerkstraat", "", "Kerkstraat", "9a9", ""), ("Kerkstraat", "9", "a9")),
                # Correction 3: street2 with only a number (filled & empty Odoo fields)
                (("Kerkstraat", "12", "", "", ""), ("Kerkstraat", "12", "")),
                (("Kerkstraat", "12", "Kerkstraat", "", ""), ("Kerkstraat", "12", "")),
                (("Kerkstraat", "12 A", "", "", ""), ("Kerkstraat", "12", "A")),
                (("Kerkstraat", "12 A", "Kerkstraat", "", ""), ("Kerkstraat", "12", "A")),
                (("Kerkstraat 38", "2", "", "", ""), ("Kerkstraat", "38", "2")),
                (("Kerkstraat 38", "2", "Kerkstraat", "38", ""), ("Kerkstraat", "38", "2")),
                (("Kerkstraat 12", "12", "", "", ""), ("Kerkstraat", "12", "")),
                (("Kerkstraat 12", "12", "Kerkstraat", "12", ""), ("Kerkstraat", "12", "")),
                # Q3: house number 0 rejected -> no number found
                (("Kerkstraat 0", "", "Kerkstraat", "0", ""), ("Kerkstraat 0", "", "")),
                (("Kerkstraat 0", "", "", "", ""), ("Kerkstraat 0", "", "")),
                # Long street2 (150 chars) -> no truncation
                (("Kerkstraat 5", "B" * 150, "Kerkstraat", "5", ""), ("Kerkstraat", "5", "B" * 150)),
            ]
            split_legacy = RealAddressMod.split_street_legacy
            for inp, expected in cases:
                with self.subTest(inp=inp):
                    got = split_street(*inp)
                    self.assertEqual(got, expected)
                    # General invariant: if split_street_legacy finds a number > 0,
                    # the new splitter MUST also find a number > 0.
                    _ls, leg_num, _la = split_legacy(inp[0], inp[1])
                    if leg_num.isdigit() and int(leg_num) > 0:
                        self.assertTrue(
                            got[1].isdigit() and int(got[1]) > 0,
                            f"Legacy found {leg_num} for {inp!r} but new returned {got!r}",
                        )

            # Staging Point 6: "Kerkstraat 17, Antwerpen 2018" -> number 17 (empty & wrong Odoo number)
            for ant_inp in (
                ("Kerkstraat 17, Antwerpen 2018", "", "", "", ""),
                ("Kerkstraat 17, Antwerpen 2018", "", "Kerkstraat 17, Antwerpen", "2018", ""),
            ):
                with self.subTest(inp=ant_inp):
                    got_ant = split_street(*ant_inp)
                    self.assertEqual(got_ant[0], "Kerkstraat")
                    self.assertEqual(got_ant[1], "17")
                    _ls, leg_num, _la = split_legacy(ant_inp[0], ant_inp[1])
                    if leg_num.isdigit() and int(leg_num) > 0:
                        self.assertTrue(got_ant[1].isdigit() and int(got_ant[1]) > 0)

        # ------------------------------------------------------------------
        # 2. Switch default OFF gives exact old payload + pickup point unchanged
        # ------------------------------------------------------------------
        def test_02_switch_default_off_gives_exact_legacy_payload_and_pickup_unchanged(self):
            f_def = RealConfig.use_improved_address_split
            default_val = getattr(f_def, "default", getattr(f_def, "kwargs", {}).get("default", None))
            self.assertIs(default_val, False, "Step 7 switch MUST default to False")

            # Missing zip/city/phone/email + 'Davisstraat 38-1' with switch OFF -> exact legacy payload
            p_old = self._make_partner(
                street="Davisstraat 38-1",
                street_name="Davisstraat",
                street_number="38-1",
                zip="",
                city="",
                phone="",
                mobile="0699999999",
                email="",
                country_id=False,
            )
            so_off, _pk = self._make_order_and_picking("S7-OFF", partner=p_old)
            self.cfg.write({"use_improved_address_split": False})
            payload_off = so_off._prepare_monta_order_payload()
            d_off = payload_off["ConsumerDetails"]["DeliveryAddress"]
            self.assertEqual(d_off["Street"], "Davisstraat 38-1")
            self.assertEqual(d_off["HouseNumber"], "1")
            self.assertEqual(d_off["HouseNumberAddition"], "")
            self.assertEqual(d_off["PostalCode"], "0000AA")
            self.assertEqual(d_off["City"], "TestCity")
            self.assertEqual(d_off["PhoneNumber"], "0000000000")
            self.assertEqual(d_off["EmailAddress"], "test@example.com")
            self.assertEqual(d_off["CountryCode"], "NL")

            # Switch ON + Pickup point (monta_shipper_code set) -> stays identical to legacy!
            self.cfg.write({"use_improved_address_split": True})
            so_pu, pk_pu = self._make_order_and_picking("S7-PU", partner=p_old, shipper_code="POSTNL-PU")
            payload_pu = so_pu._prepare_monta_order_payload()
            self.assertEqual(payload_pu["ShipperCodes"], ["POSTNL-PU"])
            self.assertEqual(payload_pu["ConsumerDetails"]["DeliveryAddress"]["PostalCode"], "0000AA")
            self.assertEqual(payload_pu["ConsumerDetails"]["DeliveryAddress"]["City"], "TestCity")
            # Pre-push check also skips pickup points
            missing_pu, warns_pu = so_pu._monta_check_address_before_push(cfg=self.cfg)
            self.assertEqual(missing_pu, [])
            self.assertEqual(warns_pu, [])

        # ------------------------------------------------------------------
        # 3. Missing delivery postcode (incl. IE), city, street:
        #    0 HTTP calls, 1 ticket even after 3 retries, Step 5 OFF alert only,
        #    fix address -> Push to Monta succeeds!
        # ------------------------------------------------------------------
        def test_03_missing_delivery_fields_zero_http_one_ticket_and_fix_push(self):
            self.cfg.write({
                "use_improved_address_split": True,
                "enable_error_classification_and_tickets": True,
            })

            for label, bad_vals, expected_word in (
                ("postcode_ie", {"zip": "", "country_id": self.ie.id}, "postal code"),
                ("city", {"city": ""}, "city"),
                ("street", {"street": "", "street2": "", "street_name": ""}, "street"),
            ):
                with self.subTest(case=label):
                    partner = self._make_partner(**bad_vals)
                    so, pk = self._make_order_and_picking(f"S7-MISS-{label.upper()}", partner=partner)
                    calls_before = len(self.reg.http_calls)
                    tickets_before = len(self.env["helpdesk.ticket"].search([]))

                    # Try 3 times (initial + 2 retries / clicks) -> 0 HTTP calls, 1 ticket, 0 customer emails!
                    for _ in range(3):
                        res = pk.with_context(monta_create_delivery=True).action_push_to_monta()
                        self.assertIs(res, False)

                    self.assertEqual(len(self.reg.http_calls) - calls_before, 0, "ZERO HTTP calls allowed")
                    self.assertEqual(pk.monta_push_state, "error")
                    self.assertIn(expected_word, (pk.monta_push_error or "").lower())
                    self.assertEqual(
                        len(self.env["helpdesk.ticket"].search([])) - tickets_before,
                        1,
                        "Exactly ONE ticket even after 3 retries",
                    )
                    self.assertEqual(len(self.env["mail.mail"].search([])), 0, "Zero customer emails")
                    self.assertEqual(
                        len(self.env["monta.confirmation.retry"].search([
                            ("picking_id", "=", pk.id), ("state", "=", "pending")
                        ])),
                        0,
                        "No pending retry loop for missing delivery address",
                    )

                    # Fix the address -> click "Push to Monta" -> sends cleanly!
                    partner.write({"street": "Keizersgracht 12", "zip": "1015CR", "city": "Amsterdam"})
                    self.reg.http_responses.append((200, {"OrderId": f"M-{label}"}))
                    ok = pk.action_send_renewal_to_monta()
                    self.assertIs(ok, True)
                    self.assertTrue(pk.monta_pushed)
                    self.assertEqual(pk.monta_push_state, "sent")
                    self.assertEqual(len(self.reg.http_calls) - calls_before, 1)

            # Step 5 OFF -> existing alert + error status, ZERO tickets (and deduplicated across retries)
            self.cfg.write({"enable_error_classification_and_tickets": False})
            tickets_before = len(self.env["helpdesk.ticket"].search([]))
            alerts_before = len(self.reg.alerts)
            p_nozip = self._make_partner(zip="")
            _so2, pk2 = self._make_order_and_picking("S7-S5OFF", partner=p_nozip)
            for _ in range(3):
                self.assertIs(pk2.with_context(monta_create_delivery=True).action_push_to_monta(), False)
            self.assertEqual(pk2.monta_push_state, "error")
            self.assertIn("postal code", (pk2.monta_push_error or "").lower())
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])) - tickets_before, 0, "Step 5 OFF -> 0 tickets")
            self.assertEqual(len(self.reg.alerts) - alerts_before, 1, "Deduplicated internal alert")

        # ------------------------------------------------------------------
        # 4. Empty invoice address -> order sent using complete delivery address;
        #    invoice res.partner is NEVER modified!
        # ------------------------------------------------------------------
        def test_04_empty_invoice_address_uses_delivery_in_payload_only(self):
            self.cfg.write({"use_improved_address_split": True})
            inv_p = self._make_partner(
                name="Finance Dept",
                street="",
                street2="",
                zip="",
                city="",
                email="billing@example.nl",
                phone="0201111111",
            )
            ship_p = self._make_partner(
                name="Jan Bakker",
                street="Davisstraat 38-1",
                zip="1057TL",
                city="Amsterdam",
                country_id=self.nl.id,
                phone="0612345678",
                email="jan@bakker.nl",
            )
            so, pk = self._make_order_and_picking(
                "S7-INVEMPTY", partner=ship_p, partner_invoice=inv_p, partner_shipping=ship_p
            )
            self.reg.http_responses.append((200, {"OrderId": "M-INV"}))
            ok = pk.with_context(monta_create_delivery=True).action_push_to_monta()
            self.assertIs(ok, True)
            self.assertEqual(len(self.reg.http_calls), 1)
            sent_payload = self.reg.http_calls[0][2]
            d_addr = sent_payload["ConsumerDetails"]["DeliveryAddress"]
            i_addr = sent_payload["ConsumerDetails"]["InvoiceAddress"]
            self.assertEqual(d_addr["Street"], "Davisstraat")
            self.assertEqual(d_addr["HouseNumber"], "38")
            self.assertEqual(d_addr["HouseNumberAddition"], "1")
            self.assertEqual(i_addr, d_addr, "InvoiceAddress must equal complete DeliveryAddress")
            # Odoo invoice contact MUST remain untouched
            self.assertEqual(inv_p.street, "")
            self.assertEqual(inv_p.zip, "")
            self.assertEqual(inv_p.city, "")

        # ------------------------------------------------------------------
        # 5. Phone/email order (Q2: invoice -> customer -> delivery; phone -> mobile)
        #    and keys omitted when empty (never fake placeholders)
        # ------------------------------------------------------------------
        def test_05_phone_mobile_order_and_omit_empty_phone_email(self):
            self.cfg.write({"use_improved_address_split": True})

            # (a) No phone, no mobile, no email anywhere -> keys OMITTED
            p_bare = self._make_partner(phone="", mobile="", email="")
            so_bare, _pk_bare = self._make_order_and_picking("S7-BARE", partner=p_bare)
            pl_bare = so_bare._prepare_monta_order_payload()
            for key in ("DeliveryAddress", "InvoiceAddress"):
                addr = pl_bare["ConsumerDetails"][key]
                self.assertNotIn("PhoneNumber", addr)
                self.assertNotIn("EmailAddress", addr)
                self.assertNotIn("0000000000", str(addr))
                self.assertNotIn("test@example.com", str(addr))
                self.assertNotIn("0000AA", str(addr))
                self.assertNotIn("TestCity", str(addr))

            # (b) Exact Q2 order: invoice phone -> invoice mobile -> customer phone -> customer mobile -> delivery phone -> delivery mobile
            p_inv = self._make_partner(name="Inv", phone="", mobile="06-INV-MOB", email="")
            p_cust = self._make_partner(name="Cust", phone="020-CUST", mobile="06-CUST-MOB", email="cust@ex.nl")
            p_ship = self._make_partner(name="Ship", phone="020-SHIP", mobile="06-SHIP-MOB", email="ship@ex.nl")
            so_ord, _pk_ord = self._make_order_and_picking(
                "S7-ORD", partner=p_cust, partner_invoice=p_inv, partner_shipping=p_ship
            )
            pl_ord = so_ord._prepare_monta_order_payload()
            # Invoice mobile wins over customer phone (invoice partner checked phone then mobile first)
            self.assertEqual(pl_ord["ConsumerDetails"]["DeliveryAddress"]["PhoneNumber"], "06-INV-MOB")
            self.assertEqual(pl_ord["ConsumerDetails"]["InvoiceAddress"]["PhoneNumber"], "06-INV-MOB")
            # Email: invoice empty -> customer email wins over delivery email
            self.assertEqual(pl_ord["ConsumerDetails"]["DeliveryAddress"]["EmailAddress"], "cust@ex.nl")
            self.assertEqual(pl_ord["ConsumerDetails"]["InvoiceAddress"]["EmailAddress"], "cust@ex.nl")

            # Now clear invoice mobile + customer phone -> customer mobile wins over delivery phone
            p_inv.write({"mobile": ""})
            p_cust.write({"phone": "", "email": ""})
            pl_ord2 = so_ord._prepare_monta_order_payload()
            self.assertEqual(pl_ord2["ConsumerDetails"]["DeliveryAddress"]["PhoneNumber"], "06-CUST-MOB")
            self.assertEqual(pl_ord2["ConsumerDetails"]["DeliveryAddress"]["EmailAddress"], "ship@ex.nl")
            self.assertNotIn("EmailAddress", pl_ord2["ConsumerDetails"]["InvoiceAddress"])

            # Clear customer mobile + delivery phone -> delivery mobile used
            p_cust.write({"mobile": ""})
            p_ship.write({"phone": ""})
            pl_ord3 = so_ord._prepare_monta_order_payload()
            self.assertEqual(pl_ord3["ConsumerDetails"]["DeliveryAddress"]["PhoneNumber"], "06-SHIP-MOB")
            self.assertNotIn("PhoneNumber", pl_ord3["ConsumerDetails"]["InvoiceAddress"])

        # ------------------------------------------------------------------
        # 6. No house number (incl. "0" and street without number) + empty country:
        #    keeps "1" and "NL", sends order, posts ONE warning (even after retries)
        # ------------------------------------------------------------------
        def test_06_no_house_number_and_empty_country_one_warning_across_retries(self):
            self.cfg.write({"use_improved_address_split": True})
            p_nonum = self._make_partner(
                street="Kerkstraat",
                street_name="Kerkstraat",
                street_number="",
                zip="6511JE",
                city="Nijmegen",
                country_id=False,
            )
            so, pk = self._make_order_and_picking("S7-WARN", partner=p_nonum)

            # First try fails with temporary 503; retry does GET (404) then POST (200)
            self.reg.http_responses.append((503, {"Message": "Temporarily unavailable"}))
            self.reg.http_responses.append((404, {}))
            self.reg.http_responses.append((200, {"OrderId": "M-WARN"}))

            self.assertIs(pk.with_context(monta_create_delivery=True).action_push_to_monta(), False)
            self.assertIs(pk.with_context(monta_create_delivery=True).action_push_to_monta(), True)

            post_calls = [c for c in self.reg.http_calls if c[0] == "POST"]
            self.assertEqual(len(post_calls), 2)
            sent = post_calls[1][2]["ConsumerDetails"]["DeliveryAddress"]
            self.assertEqual(sent["Street"], "Kerkstraat")
            self.assertEqual(sent["HouseNumber"], "1")
            self.assertEqual(sent["CountryCode"], "NL")

            warn_notes = [m for m in pk._raw().get("_messages", []) if "No house number" in m]
            self.assertEqual(len(warn_notes), 1, "Warning MUST be posted ONLY ONCE even after retry")
            self.assertIn("defaulted to NL", warn_notes[0])

            # House number "0" also triggers fallback "1" + 1 warning (never sends "0")
            p_zero = self._make_partner(
                street="Kerkstraat 0",
                street_name="Kerkstraat",
                street_number="0",
                zip="6511JE",
                city="Nijmegen",
                country_id=self.nl.id,
            )
            _so_z, pk_z = self._make_order_and_picking("S7-ZERO", partner=p_zero)
            self.reg.http_responses.append((200, {"OrderId": "M-ZERO"}))
            self.assertIs(pk_z.with_context(monta_create_delivery=True).action_push_to_monta(), True)
            sent_z = self.reg.http_calls[-1][2]["ConsumerDetails"]["DeliveryAddress"]
            self.assertEqual(sent_z["Street"], "Kerkstraat 0")
            self.assertEqual(sent_z["HouseNumber"], "1")
            self.assertEqual(len([m for m in pk_z._raw().get("_messages", []) if "No house number" in m]), 1)

        # ------------------------------------------------------------------
        # 7. Correction 5: First delivery sent -> address changed ->
        #    first delivery NOT sent again -> next renewal IS sent with new address!
        # ------------------------------------------------------------------
        def test_07_correction5_already_sent_not_resent_next_renewal_uses_new_address(self):
            self.cfg.write({
                "use_improved_address_split": True,
                "use_fixed_renewal_order_id": False,
            })
            partner = self._make_partner(street="Keizersgracht 12", zip="1015CR", city="Amsterdam")
            so, pk1 = self._make_order_and_picking(
                "S7-SUB1", partner=partner, is_sub=True, is_renewal=True, invoice_period_start=date(2027, 2, 1)
            )

            self.reg.http_responses.append((200, {"OrderId": "M-FIRST"}))
            self.assertIs(pk1.with_context(monta_create_delivery=True).action_push_to_monta(), True)
            self.assertTrue(pk1.monta_pushed)
            self.assertEqual(len(self.reg.http_calls), 1)
            self.assertEqual(
                self.reg.http_calls[0][2]["ConsumerDetails"]["DeliveryAddress"]["Street"],
                "Keizersgracht",
            )

            # Customer moves -> address updated on partner
            partner.write({"street": "Davisstraat 38-1", "zip": "1057TL", "city": "Amsterdam"})

            # Trying to push first delivery again (even manually/forced) MUST NOT send it again!
            self.assertIs(pk1.action_send_renewal_to_monta(), True)
            self.assertEqual(len(self.reg.http_calls), 1, "Already-sent first delivery must NEVER be sent again")

            # Next renewal delivery on the SAME subscription order IS sent with the NEW address!
            inv2 = self.env["account.move"].create({
                "name": "INV/S7-SUB1/R2",
                "move_type": "out_invoice",
                "state": "posted",
                "invoice_origin": "S7-SUB1",
                "invoice_date": date(2027, 3, 1),
            })
            self.env["account.move.line"].create({
                "move_id": inv2.id,
                "product_id": self.coffee.id,
                "quantity": 1.0,
                "price_total": 25.0,
                "deferred_start_date": date(2027, 3, 1),
            })
            pk2 = self.env["stock.picking"].create({
                "sale_id": so.id,
                "partner_id": partner.id,
                "company_id": self.comp.id,
                "picking_type_id": self.out_type.id,
                "picking_type_code": "outgoing",
                "origin": f"S7-SUB1 (Subscription Renewal - {inv2.name})",
                "state": "assigned",
                "monta_pushed": False,
                "monta_renewal_invoice_id": inv2.id,
            })
            self.env["stock.move"].create({
                "picking_id": pk2.id,
                "product_id": self.coffee.id,
                "product_uom_qty": 1.0,
            })
            self.reg.http_responses.append((200, {"OrderId": "M-REN2"}))
            self.assertIs(pk2.with_context(monta_create_delivery=True).action_push_to_monta(), True)
            self.assertEqual(len(self.reg.http_calls), 2)
            ren_addr = self.reg.http_calls[1][2]["ConsumerDetails"]["DeliveryAddress"]
            self.assertEqual(ren_addr["Street"], "Davisstraat")
            self.assertEqual(ren_addr["HouseNumber"], "38")
            self.assertEqual(ren_addr["HouseNumberAddition"], "1")

        # ------------------------------------------------------------------
        # 8. Correction 6: manual/forced send, retry jobs, and re-broken address
        # ------------------------------------------------------------------
        def test_08_correction6_manual_forced_retry_and_rebroken_address(self):
            self.cfg.write({
                "use_improved_address_split": True,
                "enable_error_classification_and_tickets": False,
                "use_fixed_renewal_order_id": False,
            })
            partner = self._make_partner(zip="")
            so, pk = self._make_order_and_picking("S7-C6", partner=partner)

            # Manual / forced send from sale.order catches missing postcode (0 HTTP calls)
            res = so.action_manual_send_to_monta()
            self.assertIs(res, False)
            self.assertEqual(len(self.reg.http_calls), 0)
            self.assertEqual(pk.monta_push_state, "error")
            self.assertIn("postal code", (pk.monta_push_error or "").lower())
            self.assertEqual(len(self.reg.alerts), 1)

            # Address is corrected, push hits temporary 503 -> retry record created, alert key cleared!
            partner.write({"zip": "1015CR"})
            self.reg.http_responses.append((503, {"Message": "Service Unavailable"}))
            self.assertIs(pk.with_context(monta_create_delivery=True).action_push_to_monta(), False)
            self.assertEqual(len(self.reg.http_calls), 1)
            self.assertFalse(pk.monta_address_error_alert_key)

            # Address becomes incomplete AGAIN before the retry sends it!
            partner.write({"zip": ""})
            retry = self.env["monta.confirmation.retry"].create({
                "picking_id": pk.id,
                "operation_type": "outbound_push",
                "monta_ref": "S7-C6",
                "state": "pending",
            })
            # Clear needs_get_check so retry goes directly to pre-push address check (0 HTTP calls)
            pk.write({"monta_push_needs_get_check": False})
            ok = retry._execute_single_retry()
            self.assertIs(ok, False)
            self.assertEqual(len(self.reg.http_calls), 1, "Retry MUST NOT call Monta when address broke again")
            self.assertEqual(pk.monta_push_state, "error")
            self.assertIn("postal code", (pk.monta_push_error or "").lower())
            self.assertEqual(len(self.reg.alerts), 2, "Error & alert MUST show again after address broke again")

            # Also verify Step 2 ON (post-commit queue + 5-min pending cron retry) catches re-broken address!
            self.cfg.write({"use_fixed_renewal_order_id": True})
            p_s2 = self._make_partner(zip="")
            _so_s2, pk_s2 = self._make_order_and_picking("S7-C6-S2", partner=p_s2)
            calls_s2 = len(self.reg.http_calls)
            self.assertIs(pk_s2.with_context(monta_create_delivery=True).action_push_to_monta(), False)
            self.assertEqual(pk_s2.monta_push_state, "error")
            self.assertEqual(len(self.reg.http_calls), calls_s2)

            # Fix postcode -> queues pending; simulate address broken BEFORE pending cron executes it!
            p_s2.write({"zip": "1015CR"})
            self.assertEqual(pk_s2.with_context(monta_create_delivery=True).action_push_to_monta(), "queued")
            self.assertEqual(pk_s2.monta_push_state, "pending")
            # Clear postcommit callback (simulating crash/timeout before postcommit ran), break city, commit, then run cron
            self.cr.postcommit._funcs.clear()
            self.cr.postcommit.data.clear()
            p_s2.write({"city": ""})
            pk_s2.write({"monta_push_queued_at": datetime(2026, 12, 1, 0, 0, 0)})
            self.cr.commit()
            self.env["stock.picking"]._cron_monta_process_pending_pushes(limit=50)
            # Refresh from DB after cron committed in its own cursor
            fresh_env = _Step7Env(self.db, self.reg, cursor=self.reg.cursor())
            pk_s2_fresh = fresh_env["stock.picking"].browse(pk_s2.id)
            self.assertEqual(pk_s2_fresh.monta_push_state, "error")
            self.assertIn("city", (pk_s2_fresh.monta_push_error or "").lower())
            self.assertEqual(len(self.reg.http_calls), calls_s2, "Pending cron MUST NOT call Monta on broken address")

        # ------------------------------------------------------------------
        # 9. Correction 7 & Rule 4j: splitter exception falls back to legacy,
        #    sends order, and ZERO customer names or addresses in server log!
        # ------------------------------------------------------------------
        def test_09_correction7_splitter_crash_fallback_and_zero_pii_in_server_logs(self):
            self.cfg.write({"use_improved_address_split": True})
            secret_name = "Geheime Klantnaam XYZ"
            secret_street = "GeheimeGracht 42"
            secret_city = "GeheimeStad"
            partner = self._make_partner(
                name=secret_name,
                street=secret_street,
                zip="1015CR",
                city=secret_city,
            )
            so, pk = self._make_order_and_picking("S7-SAFE", partner=partner)

            handler = _ListLogHandler()
            loggers = [
                logging.getLogger(RealAddressMod.__name__),
                logging.getLogger(RealStockPicking.__module__),
                logging.getLogger(RealSaleOrder.__module__),
            ]
            for lg in loggers:
                lg.addHandler(handler)
                lg.setLevel(logging.DEBUG)
            self.addCleanup(lambda: [lg.removeHandler(handler) for lg in loggers])

            # Simulate unexpected exception inside split_street -> MUST fallback to legacy and SEND!
            self.reg.http_responses.append((200, {"OrderId": "M-SAFE"}))
            with patch.object(RealAddressMod, "split_street", side_effect=RuntimeError("boom")):
                ok = pk.with_context(monta_create_delivery=True).action_push_to_monta()

            self.assertIs(ok, True, "Splitter error must NEVER stop a parcel")
            self.assertEqual(len(self.reg.http_calls), 1)
            sent = self.reg.http_calls[0][2]["ConsumerDetails"]["DeliveryAddress"]
            self.assertEqual(sent["Street"], "GeheimeGracht")
            self.assertEqual(sent["HouseNumber"], "42")

            # Also trigger missing-field block and inspect all captured logs for PII
            p_bad = self._make_partner(
                name=secret_name,
                street=secret_street,
                zip="",
                city=secret_city,
            )
            _so2, pk2 = self._make_order_and_picking("S7-NOPII", partner=p_bad)
            pk2.with_context(monta_create_delivery=True).action_push_to_monta()

            all_logs = "\n".join(handler.records)
            self.assertIn(pk.name, all_logs, "Fallback log must include delivery name")
            self.assertNotIn(secret_name, all_logs, "Customer name must NEVER appear in server logs")
            self.assertNotIn(secret_street, all_logs, "Street must NEVER appear in server logs")
            self.assertNotIn(secret_city, all_logs, "City must NEVER appear in server logs")


# ==============================================================================
# Real Odoo 18 TransactionCase Integration Tests (tag: monta_step7)
# ==============================================================================
if HAS_ODOO:
    from odoo import Command
    from odoo.tests.common import TransactionCase, tagged
    from ..services.monta_client import MontaClient
    from ..utils import address as address_util

    @tagged("post_install", "-at_install", "monta_step7")
    class TestStep7AddressAndHouseNumberOdoo(TransactionCase):
        """
        Real Odoo 18 integration tests for Step 7:
          - Normal product (recurring_invoice=False) for normal orders
          - plan_id + recurring product (recurring_invoice=True) for subscriptions
          - procurement.group with sale_id on BOTH delivery and move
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
            self.ie = self.env.ref("base.ie")

            self.agent_user = self.env["res.users"].sudo().with_context(no_reset_password=True).create({
                "name": "QA Step7 Support Agent",
                "login": "qa_step7_agent",
                "email": "qa.step7.agent@moyeecoffee.com",
                "groups_id": [Command.set([self.env.ref("base.group_user").id])],
            })

            vals_norm = {
                "name": "QA Step7 Normal Coffee",
                "default_code": "QA-S7-NORM",
                "list_price": 20.0,
            }
            if "is_storable" in self.env["product.product"]._fields:
                vals_norm.update({"type": "consu", "is_storable": True})
            else:
                vals_norm["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals_norm["recurring_invoice"] = False
            self.normal_product = self.env["product.product"].sudo().create(vals_norm)

            vals_sub = {
                "name": "QA Step7 Sub Coffee",
                "default_code": "QA-S7-SUB",
                "list_price": 25.0,
            }
            if "is_storable" in self.env["product.product"]._fields:
                vals_sub.update({"type": "consu", "is_storable": True})
            else:
                vals_sub["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals_sub["recurring_invoice"] = True
            self.sub_product = self.env["product.product"].sudo().create(vals_sub)

            self.env["stock.quant"].sudo()._update_available_quantity(
                self.normal_product, self.stock_loc, 100.0
            )
            self.env["stock.quant"].sudo()._update_available_quantity(
                self.sub_product, self.stock_loc, 100.0
            )

            self.sub_plan = False
            if "sale.subscription.plan" in self.env:
                self.sub_plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if not self.sub_plan:
                    self.sub_plan = self.env["sale.subscription.plan"].sudo().create({
                        "name": "QA Step7 Monthly Plan",
                        "billing_period_value": 1,
                        "billing_period_unit": "month",
                    })

            self.cfg = self.env["monta.config"].sudo().get_singleton()
            self.cfg.write({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "qa_user",
                "password": "qa_password",
                "is_staging_mode": False,
                "enable_route_filter": False,
                "use_fixed_renewal_order_id": False,
                "validate_only_on_monta_shipped": True,
                "enable_error_classification_and_tickets": True,
                "use_improved_address_split": False,
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.set([self.company.id])],
                "alert_user_ids": [Command.set([self.agent_user.id])],
            })

            self.has_helpdesk = ("helpdesk.ticket" in self.env) and ("helpdesk.team" in self.env)
            self.hd_team = False
            if self.has_helpdesk:
                team_vals = {"name": "QA Step7 Customer Care"}
                if "company_id" in self.env["helpdesk.team"]._fields:
                    team_vals["company_id"] = self.company.id
                self.hd_team = self.env["helpdesk.team"].sudo().create(team_vals)
                stage_model = self.env["helpdesk.stage"].sudo()
                s_new_vals = {"name": "QA Step7 New", "sequence": 1, "fold": False}
                if "team_ids" in stage_model._fields:
                    s_new_vals["team_ids"] = [Command.set([self.hd_team.id])]
                self.hd_stage_new = stage_model.create(s_new_vals)
                if "stage_ids" in self.hd_team._fields:
                    self.hd_team.write({"stage_ids": [Command.set([self.hd_stage_new.id])]})
                self.cfg.write({"support_ticket_team_ref": str(self.hd_team.id)})

            self.http_calls = []
            self.http_queue = []

            def _fake_request(client_self, order, method, path, payload=None, headers=None):
                self.http_calls.append({"method": method, "path": path, "payload": copy.deepcopy(payload)})
                if self.http_queue:
                    return self.http_queue.pop(0)
                return 200, {"OrderId": f"M-{len(self.http_calls)}"}

            p_http = patch.object(MontaClient, "request", autospec=True, side_effect=_fake_request)
            p_http.start()
            self.addCleanup(p_http.stop)

        def _make_partner(self, **kwargs):
            vals = {
                "name": "QA Step7 Customer",
                "street": "Keizersgracht 12",
                "street2": "",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.nl.id,
                "phone": "0612345678",
                "mobile": "",
                "email": "qa.step7@example.com",
            }
            vals.update(kwargs)
            p_fields = self.env["res.partner"]._fields
            clean = {k: v for k, v in vals.items() if k in p_fields}
            return self.env["res.partner"].sudo().create(clean)

        def _make_so_and_picking(self, name, partner, partner_invoice=None, partner_shipping=None, is_sub=False, is_renewal=False):
            prod = self.sub_product if is_sub else self.normal_product
            so_vals = {
                "name": name,
                "partner_id": partner.id,
                "partner_invoice_id": (partner_invoice or partner).id,
                "partner_shipping_id": (partner_shipping or partner).id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod.id,
                    "product_uom_qty": 1.0,
                    "price_unit": prod.list_price,
                })],
            }
            if is_sub and self.sub_plan and "plan_id" in self.env["sale.order"]._fields:
                so_vals["plan_id"] = self.sub_plan.id
            so = self.env["sale.order"].sudo().create(so_vals)
            wvals = {"state": "sale"}
            if is_sub:
                if "subscription_state" in so._fields:
                    wvals["subscription_state"] = "3_progress"
                if "is_subscription" in so._fields:
                    wvals["is_subscription"] = True
            so.sudo().with_context(monta_skip_push=True).write(wvals)

            group = self.env["procurement.group"].sudo().create({
                "name": name,
                "sale_id": so.id,
            })
            origin = f"{so.name} (Subscription Renewal - INV/QA)" if is_renewal else so.name
            p = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": (partner_shipping or partner).id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "group_id": group.id,
                "origin": origin,
                "monta_pushed": False,
                "move_ids": [Command.create({
                    "name": prod.name,
                    "product_id": prod.id,
                    "product_uom_qty": 1.0,
                    "product_uom": prod.uom_id.id,
                    "location_id": self.stock_loc.id,
                    "location_dest_id": self.customer_loc.id,
                    "group_id": group.id,
                    "sale_line_id": so.order_line[0].id,
                })],
            })
            p.sudo().with_context(monta_skip_push=True).action_confirm()
            p.sudo().action_assign()
            return so, p.with_context(monta_skip_push=False)

        def test_real_01_switch_off_vs_on_missing_fields_invoice_fallback_and_renewal(self):
            # 1. Switch OFF -> exact legacy payload
            p_leg = self._make_partner(street="Davisstraat 38-1", zip="", city="", phone="", email="")
            so_leg, _pk_leg = self._make_so_and_picking("QA-S7-OFF", p_leg, is_sub=False)
            self.cfg.write({"use_improved_address_split": False})
            pl_off = so_leg._prepare_monta_order_payload()
            self.assertEqual(pl_off["ConsumerDetails"]["DeliveryAddress"]["PostalCode"], "0000AA")
            self.assertEqual(pl_off["ConsumerDetails"]["DeliveryAddress"]["City"], "TestCity")
            self.assertEqual(pl_off["ConsumerDetails"]["DeliveryAddress"]["PhoneNumber"], "0000000000")
            self.assertEqual(pl_off["ConsumerDetails"]["DeliveryAddress"]["EmailAddress"], "test@example.com")

            # 2. Switch ON -> missing postcode (IE) -> 0 HTTP calls, 1 ticket even after 3 retries, 0 emails
            self.cfg.write({"use_improved_address_split": True})
            p_ie = self._make_partner(street="12 O'Connell Street", zip="", city="Dublin", country_id=self.ie.id)
            so_ie, pk_ie = self._make_so_and_picking("QA-S7-IE", p_ie, is_sub=False)
            calls_before = len(self.http_calls)
            mail_before = self.env["mail.mail"].sudo().search([("email_to", "ilike", "qa.step7@example.com")])
            for _ in range(3):
                self.assertIs(pk_ie.with_context(monta_create_delivery=True).action_push_to_monta(), False)
            self.assertEqual(len(self.http_calls), calls_before)
            self.assertEqual(pk_ie.monta_push_state, "error")
            self.assertIn("postal code", (pk_ie.monta_push_error or "").lower())
            if self.has_helpdesk:
                self.assertTrue(pk_ie.monta_ticket_id)
                tickets = self.env["helpdesk.ticket"].sudo().search([("name", "ilike", "QA-S7-IE")])
                self.assertEqual(len(tickets), 1)
            mail_after = self.env["mail.mail"].sudo().search([("email_to", "ilike", "qa.step7@example.com")])
            self.assertEqual(len(mail_after - mail_before), 0)

            # Fix postcode -> Push to Monta works!
            p_ie.sudo().write({"zip": "D01 F5P2"})
            self.assertIs(pk_ie.action_send_renewal_to_monta(), True)
            self.assertTrue(pk_ie.monta_pushed)
            self.assertEqual(len(self.http_calls), calls_before + 1)

            # 3. Empty invoice address + no phone/email -> sent using delivery address; partner untouched
            p_inv_empty = self._make_partner(street="", street2="", zip="", city="", phone="", mobile="", email="")
            p_ship_ok = self._make_partner(street="Piet Heinkade 181-G", zip="1019HC", city="Amsterdam", phone="", mobile="", email="")
            so_inv, pk_inv = self._make_so_and_picking(
                "QA-S7-INV", p_ship_ok, partner_invoice=p_inv_empty, partner_shipping=p_ship_ok, is_sub=False
            )
            self.assertIs(pk_inv.with_context(monta_create_delivery=True).action_push_to_monta(), True)
            sent_inv = self.http_calls[-1]["payload"]["ConsumerDetails"]
            self.assertEqual(sent_inv["DeliveryAddress"]["Street"], "Piet Heinkade")
            self.assertEqual(sent_inv["DeliveryAddress"]["HouseNumber"], "181")
            self.assertEqual(sent_inv["DeliveryAddress"]["HouseNumberAddition"], "G")
            self.assertEqual(sent_inv["InvoiceAddress"], sent_inv["DeliveryAddress"])
            self.assertNotIn("PhoneNumber", sent_inv["DeliveryAddress"])
            self.assertNotIn("EmailAddress", sent_inv["DeliveryAddress"])
            self.assertFalse(p_inv_empty.street)
            self.assertFalse(p_inv_empty.zip)

            # 4. Subscription: first delivery sent -> address changed -> first NOT sent again -> renewal uses new address
            p_sub = self._make_partner(street="Keizersgracht 12", zip="1015CR", city="Amsterdam")
            so_sub, pk_first = self._make_so_and_picking("QA-S7-SUB", p_sub, is_sub=True, is_renewal=True)
            self.assertIs(pk_first.with_context(monta_create_delivery=True).action_push_to_monta(), True)
            calls_after_first = len(self.http_calls)

            p_sub.sudo().write({"street": "Davisstraat 38-1", "zip": "1057TL"})
            self.assertIs(pk_first.action_send_renewal_to_monta(), True)
            self.assertEqual(len(self.http_calls), calls_after_first, "First delivery must not be sent again")

            group2 = self.env["procurement.group"].sudo().create({"name": "QA-S7-SUB-R2", "sale_id": so_sub.id})
            pk_ren = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": p_sub.id,
                "company_id": self.company.id,
                "sale_id": so_sub.id,
                "group_id": group2.id,
                "origin": f"{so_sub.name} (Subscription Renewal - INV/R2)",
                "monta_pushed": False,
                "move_ids": [Command.create({
                    "name": self.sub_product.name,
                    "product_id": self.sub_product.id,
                    "product_uom_qty": 1.0,
                    "product_uom": self.sub_product.uom_id.id,
                    "location_id": self.stock_loc.id,
                    "location_dest_id": self.customer_loc.id,
                    "group_id": group2.id,
                    "sale_line_id": so_sub.order_line[0].id,
                })],
            })
            pk_ren.sudo().with_context(monta_skip_push=True).action_confirm()
            pk_ren.sudo().action_assign()
            self.assertIs(pk_ren.with_context(monta_skip_push=False, monta_create_delivery=True).action_push_to_monta(), True)
            self.assertEqual(len(self.http_calls), calls_after_first + 1)
            ren_d = self.http_calls[-1]["payload"]["ConsumerDetails"]["DeliveryAddress"]
            self.assertEqual(ren_d["Street"], "Davisstraat")
            self.assertEqual(ren_d["HouseNumber"], "38")
            self.assertEqual(ren_d["HouseNumberAddition"], "1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
