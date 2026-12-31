# -*- coding: utf-8 -*-
"""
Step 8 (Issue 9) Comprehensive Verification Suite — Remove Pickup Points
=========================================================================

Tests BOTH:
  1. Simulated local unit tests (`python3 -m unittest tests/test_step8_remove_pickup_points.py`)
  2. Real Odoo 18 TransactionCase & HttpCase tests (`odoo-bin --test-enable --test-tags monta_step8`)

Covers every Step 8 requirement and all 7 adjustments:
  - Pickup block, JS, CSS, and routes get_pickup_points & select_pickup_point removed (404).
  - Delivery speed (two_day / next_day) and packaging (deposit / single_use) keep exact same prices.
  - Database fields & old values preserved; enable_pickup_points & pickup_allowed_partner_ids hidden;
    is_monta_pickup_allowed is always False.
  - Switch home_delivery_only (default OFF):
      OFF: no checkout notice, no warning, 0 reused-contact searches, carts untouched,
           checkout HTML has no notice and no warning, button hidden/blocked,
           Pickup Subscriptions list still viewable read-only.
      ON:  checkout notice + NL/DE translations; warning for "300 PBA", keywords,
           and reused confirmed (state='sale') pickup contact; NO warning for
           "Kerkstraat 12", "Postkantoorstraat", business office address,
           cancelled/draft pickup contact, or customer's own main address.
  - Open website carts cleanup:
      - Draft/sent website cart with pickup point + complete main address -> cleared & switched.
      - Incomplete main address -> shipper fields cleared, pickup contact kept + warning shown.
      - Guest cart (public user partner_id) -> only shipper fields cleared; public address never used.
      - Cart with payment in progress (pending/authorized/done) -> NOT cleaned.
      - Confirmed order -> NOT changed.
      - Checkout safety: exception in cleanup rolled back by savepoint, logs only order name,
        super() still runs with all *args, **kwargs preserved.
  - Renewal of a pickup subscription before button is used: exact same Monta payload as before.
  - "Change to home delivery" button & wizard:
      - Sales Manager / Monta Admin only.
      - Address changed, shipper fields cleared, unsent deliveries updated, sent deliveries untouched.
      - Never edits res.partner; one internal log note; zero emails; zero Monta HTTP calls.
      - Preserves price, taxes, fiscal position, pricelist, carrier, and next invoice date.
      - Cross-country change stops with VAT message.
      - Open delivery with monta_push_state='pending' or open send/cancel retry stops.
      - Incomplete new address stops; pickup-looking new address warns in wizard.
      - After shipper code is cleared, Step 7 address check runs on next delivery push.
  - Manual partner_shipping_id edit while monta_shipper_code stays: warning banner flag active +
    ONE internal log note, zero emails.
  - Pickup Subscriptions list: running (3_progress) and paused (4_paused) with monta_shipper_code
    and next_invoice_date.
"""
import copy
import importlib
import logging
import os
import re
import types
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime
from unittest.mock import patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

NOTICE_EN = "We deliver to home and business addresses, not to pickup points."
NOTICE_NL = "We bezorgen op huis- en bedrijfsadressen, niet bij afhaalpunten."
NOTICE_DE = "Wir liefern an Privat- und Firmenadressen, nicht an Abholstationen."

WARNING_EN = "This looks like a pickup point. Please choose a home or business address."
WARNING_NL = "Dit lijkt een afhaalpunt te zijn. Kies een huis- of bedrijfsadres."
WARNING_DE = "Das sieht nach einer Abholstation aus. Bitte wählen Sie eine Privat- oder Firmenadresse."

SPEED_TITLE_EN = "Choose your delivery speed"
SPEED_TITLE_NL = "Kies je bezorgsnelheid"
SPEED_TITLE_DE = "Wählen Sie Ihre Liefergeschwindigkeit"

TWO_DAY_EN = "Standard: 2-day delivery"
TWO_DAY_NL = "Standaard: bezorging in 2 dagen"
TWO_DAY_DE = "Standard: Lieferung in 2 Tagen"

TWO_DAY_DESC_EN = "Delivered within 2 business days"
TWO_DAY_DESC_NL = "Bezorgd binnen 2 werkdagen"
TWO_DAY_DESC_DE = "Lieferung innerhalb von 2 Werktagen"

NEXT_DAY_EN = "Priority: Next day delivery"
NEXT_DAY_NL = "Prioriteit: bezorging de volgende dag"
NEXT_DAY_DE = "Priorität: Lieferung am nächsten Tag"

NEXT_DAY_DESC_EN = "Next business day — surcharge applies for next day delivery"
NEXT_DAY_DESC_NL = "Volgende werkdag, met toeslag"
NEXT_DAY_DESC_DE = "Nächster Werktag, mit Aufpreis"

try:
    import odoo as _real_odoo  # noqa: F401
    HAS_ODOO = hasattr(_real_odoo, "release")
except ImportError:
    HAS_ODOO = False


# ==============================================================================
# Static Asset, Route, XML, and i18n Checks (run in BOTH local & Odoo suites)
# ==============================================================================
class _Step8StaticMixin:
    def test_static_01_removed_pickup_routes_and_kept_delivery_packaging(self):
        ctrl_path = os.path.join(ROOT_DIR, "controllers", "monta_pickup.py")
        with open(ctrl_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("/shop/monta/get_pickup_points", src)
        self.assertNotIn("/shop/monta/select_pickup_point", src)
        self.assertNotIn("def get_pickup_points", src)
        self.assertNotIn("def select_pickup_point", src)
        self.assertIn("/shop/monta/select_delivery_type", src)
        self.assertIn("/shop/monta/select_packaging_type", src)
        self.assertIn("def select_delivery_type", src)
        self.assertIn("def select_packaging_type", src)
        self.assertIn("def shop_checkout(self, *args, **kwargs):", src)
        self.assertIn("def shop_payment(self, *args, **kwargs):", src)

    def test_static_02_checkout_template_js_css_cleaned_and_valid(self):
        tpl_path = os.path.join(ROOT_DIR, "views", "website_sale_templates.xml")
        js_path = os.path.join(ROOT_DIR, "static", "src", "js", "monta_pickup.js")
        css_path = os.path.join(ROOT_DIR, "static", "src", "css", "monta_pickup.css")
        cfg_view_path = os.path.join(ROOT_DIR, "views", "monta_config_views.xml")
        so_view_path = os.path.join(ROOT_DIR, "views", "sale_order_monta_sync_button.xml")
        wiz_view_path = os.path.join(ROOT_DIR, "views", "monta_change_home_delivery_wizard_views.xml")

        for xml_path in (tpl_path, cfg_view_path, so_view_path, wiz_view_path):
            ET.parse(xml_path)  # Must be well-formed XML

        with open(tpl_path, "r", encoding="utf-8") as fh:
            tpl = fh.read()
        self.assertNotIn("monta_use_pickup", tpl)
        self.assertNotIn("monta-pickup-box", tpl)
        self.assertNotIn("btn_search_monta_pickup", tpl)
        self.assertNotIn("monta_pickup_loading", tpl)
        self.assertIn("_monta_home_delivery_text('notice'", tpl)
        self.assertIn("_monta_home_delivery_text('warning'", tpl)
        self.assertIn("_monta_home_delivery_text('delivery_speed_title'", tpl)
        self.assertIn("_monta_home_delivery_text('two_day_label'", tpl)
        self.assertIn("_monta_home_delivery_text('two_day_tooltip'", tpl)
        self.assertIn("_monta_home_delivery_text('two_day_desc'", tpl)
        self.assertIn("_monta_home_delivery_text('next_day_label'", tpl)
        self.assertIn("_monta_home_delivery_text('next_day_tooltip'", tpl)
        self.assertIn("_monta_home_delivery_text('next_day_desc'", tpl)
        self.assertIn("monta_home_delivery_only_enabled", tpl)
        self.assertIn("monta_checkout_pickup_warning", tpl)
        self.assertIn('name="monta_delivery_speed"', tpl)
        self.assertIn('id="delivery_two_day"', tpl)
        self.assertIn('id="delivery_next_day"', tpl)
        self.assertIn("€ 0.00", tpl)
        self.assertIn("+ € 1.00", tpl)

        with open(js_path, "r", encoding="utf-8") as fh:
            js = fh.read()
        for removed_ref in (
            "monta_use_pickup",
            "monta-pickup-box",
            "monta_pickup_loading",
            "monta_pickup_street",
            "btn_search_monta_pickup",
            "get_pickup_points",
            "select_pickup_point",
        ):
            self.assertNotIn(removed_ref, js)
        self.assertIn("/shop/monta/select_delivery_type", js)
        self.assertIn("input.monta-delivery-radio", js)
        self.assertIn("preventMontaFieldsFromBeingSubmitted", js)

        with open(css_path, "r", encoding="utf-8") as fh:
            css = fh.read()
        self.assertNotIn(".monta-pickup-box", css)
        self.assertNotIn(".monta-pickup-card", css)
        self.assertIn(".monta-radio", css)
        self.assertIn(".monta-delivery-card", css)

        with open(cfg_view_path, "r", encoding="utf-8") as fh:
            cfg_xml = fh.read()
        self.assertIn('name="home_delivery_only"', cfg_xml)
        self.assertIn('name="enable_pickup_points" widget="boolean_toggle" invisible="1"', cfg_xml)
        self.assertIn('name="pickup_allowed_partner_ids" widget="many2many_tags" invisible="1"', cfg_xml)

    def test_static_03_no_po_files_and_python_translations_exact(self):
        self.assertFalse(os.path.exists(os.path.join(ROOT_DIR, "i18n", "nl.po")))
        self.assertFalse(os.path.exists(os.path.join(ROOT_DIR, "i18n", "de.po")))

        if HAS_ODOO:
            from ..utils import pickup_detection as pd
        else:
            pd = importlib.import_module("monta_pkg.utils.pickup_detection")

        self.assertEqual(pd.get_checkout_text("notice", "en_US"), NOTICE_EN)
        self.assertEqual(pd.get_checkout_text("notice", "en_GB"), NOTICE_EN)
        self.assertEqual(pd.get_checkout_text("notice", "nl_NL"), NOTICE_NL)
        self.assertEqual(pd.get_checkout_text("notice", "de_DE"), NOTICE_DE)
        self.assertEqual(pd.get_checkout_text("notice", "fr_FR"), NOTICE_EN)
        self.assertEqual(pd.get_checkout_text("notice", None), NOTICE_EN)

        self.assertEqual(pd.get_checkout_text("warning", "en_US"), WARNING_EN)
        self.assertEqual(pd.get_checkout_text("warning", "nl_NL"), WARNING_NL)
        self.assertEqual(pd.get_checkout_text("warning", "de_DE"), WARNING_DE)

        self.assertEqual(pd.get_checkout_text("delivery_speed_title", "en_US"), SPEED_TITLE_EN)
        self.assertEqual(pd.get_checkout_text("delivery_speed_title", "nl_NL"), SPEED_TITLE_NL)
        self.assertEqual(pd.get_checkout_text("delivery_speed_title", "de_DE"), SPEED_TITLE_DE)

        self.assertEqual(pd.get_checkout_text("two_day_label", "en_US"), TWO_DAY_EN)
        self.assertEqual(pd.get_checkout_text("two_day_label", "nl_NL"), TWO_DAY_NL)
        self.assertEqual(pd.get_checkout_text("two_day_label", "de_DE"), TWO_DAY_DE)
        self.assertEqual(pd.get_checkout_text("two_day_desc", "en_US"), TWO_DAY_DESC_EN)
        self.assertEqual(pd.get_checkout_text("two_day_desc", "nl_NL"), TWO_DAY_DESC_NL)
        self.assertEqual(pd.get_checkout_text("two_day_desc", "de_DE"), TWO_DAY_DESC_DE)

        self.assertEqual(pd.get_checkout_text("next_day_label", "en_US"), NEXT_DAY_EN)
        self.assertEqual(pd.get_checkout_text("next_day_label", "nl_NL"), NEXT_DAY_NL)
        self.assertEqual(pd.get_checkout_text("next_day_label", "de_DE"), NEXT_DAY_DE)
        self.assertEqual(pd.get_checkout_text("next_day_desc", "en_US"), NEXT_DAY_DESC_EN)
        self.assertEqual(pd.get_checkout_text("next_day_desc", "nl_NL"), NEXT_DAY_DESC_NL)
        self.assertEqual(pd.get_checkout_text("next_day_desc", "de_DE"), NEXT_DAY_DESC_DE)

        for lang in ("en_US", "nl_NL", "de_DE"):
            self.assertTrue(pd.get_checkout_text("two_day_tooltip", lang))
            self.assertTrue(pd.get_checkout_text("next_day_tooltip", lang))
        self.assertNotEqual(pd.get_checkout_text("two_day_tooltip", "nl_NL"), pd.get_checkout_text("two_day_tooltip", "en_US"))
        self.assertNotEqual(pd.get_checkout_text("two_day_tooltip", "de_DE"), pd.get_checkout_text("two_day_tooltip", "en_US"))
        self.assertNotEqual(pd.get_checkout_text("next_day_tooltip", "nl_NL"), pd.get_checkout_text("next_day_tooltip", "en_US"))
        self.assertNotEqual(pd.get_checkout_text("next_day_tooltip", "de_DE"), pd.get_checkout_text("next_day_tooltip", "en_US"))


# ==============================================================================
# Simulated Odoo Runtime (only used when running outside real Odoo)
# ==============================================================================
if not HAS_ODOO:
    from tests import test_step2_no_double_renewals as _s2
    from tests import test_step7_address_and_house_number as _s7

    _SimRecordSet = _s2._SimRecordSet
    _SimDB = _s2._SimDB
    _SimCursor = _s2._SimCursor
    _SimRegistry = _s2._SimRegistry

    _odoo_models_mod = importlib.import_module("odoo.models")
    if not hasattr(_odoo_models_mod, "TransientModel"):
        _odoo_models_mod.TransientModel = _odoo_models_mod.Model

    RealPickupUtil = importlib.import_module("monta_pkg.utils.pickup_detection")
    RealConfig = importlib.import_module("monta_pkg.models.monta_config").MontaConfig
    RealSaleOrder = importlib.import_module("monta_pkg.models.sale_order").SaleOrder
    RealSaleOrderFields = importlib.import_module("monta_pkg.models.sale_order_monta_fields").SaleOrder
    RealWizard = importlib.import_module("monta_pkg.models.monta_change_home_delivery_wizard").MontaChangeHomeDeliveryWizard
    RealStockPicking = importlib.import_module("monta_pkg.models.stock_picking").StockPicking
    RealRetry = importlib.import_module("monta_pkg.models.monta_confirmation_retry").MontaConfirmationRetry

    # Ensure Controller stub can be imported cleanly
    _odoo_mod = importlib.import_module("odoo")
    if not hasattr(_odoo_mod, "http"):
        class _DummyController:
            pass

        def _dummy_route(*args, **kwargs):
            def _dec(fn):
                fn._route_args = args
                fn._route_kwargs = kwargs
                return fn
            return _dec

        _http_mod = types.ModuleType("odoo.http")
        _http_mod.Controller = _DummyController
        _http_mod.route = _dummy_route
        _http_mod.request = None
        _odoo_mod.http = _http_mod
        import sys
        sys.modules["odoo.http"] = _http_mod

    # Provide a minimal parent WebsiteSale for controller tests
    class _SimBaseWebsiteSale(importlib.import_module("odoo.http").Controller):
        last_checkout_call = None
        last_payment_call = None

        def shop_checkout(self, *args, **kwargs):
            _SimBaseWebsiteSale.last_checkout_call = (args, kwargs)
            return ("checkout_ok", args, kwargs)

        def shop_payment(self, *args, **kwargs):
            _SimBaseWebsiteSale.last_payment_call = (args, kwargs)
            return ("payment_ok", args, kwargs)

    RealCtrlMod = importlib.import_module("monta_pkg.controllers.monta_pickup")

    class _SimFiscalPos(_SimRecordSet):
        _name = "account.fiscal.position"
        _fields = {"name": True}

    class _SimPricelist(_SimRecordSet):
        _name = "product.pricelist"
        _fields = {"name": True}

    class _SimCarrier(_SimRecordSet):
        _name = "delivery.carrier"
        _fields = {"name": True}

    class _SimTax(_SimRecordSet):
        _name = "account.tax"
        _fields = {"name": True}

    class _SimWebsite(_SimRecordSet):
        _name = "website"
        _fields = {"name": True, "user_id": True}

        @property
        def user_id(self):
            uid = self._raw().get("user_id")
            return self.env["res.users"].browse(uid) if uid else self.env["res.users"].browse()

    class _SimPaymentTx(_SimRecordSet):
        _name = "payment.transaction"
        _fields = {"sale_order_ids": True, "state": True}

    class _Step8User(_s7._s5._SimUser):
        _fields = dict(_s7._s5._SimUser._fields, **{"_groups": True, "_is_public": True, "partner_id": True})

        def _defaults(self):
            d = super()._defaults()
            d.update({"_groups": [], "_is_public": False, "partner_id": False})
            return d

        @property
        def partner_id(self):
            pid = self._raw().get("partner_id")
            return self.env["res.partner"].browse(pid) if pid else self.env["res.partner"].browse()

        def has_group(self, xmlid):
            if not self._ids:
                return False
            return xmlid in set(self._raw().get("_groups") or [])

        def _is_public(self):
            if not self._ids:
                return False
            return bool(self._raw().get("_is_public", False))

    class _Step8Partner(_s7._Step7Partner):
        _fields = dict(_s7._Step7Partner._fields, **{
            "parent_id": True,
            "commercial_partner_id": True,
            "type": True,
            "user_ids": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "parent_id": False,
                "commercial_partner_id": False,
                "type": "contact",
                "user_ids": [],
            })
            return d

        @property
        def parent_id(self):
            pid = self._raw().get("parent_id")
            return self.env["res.partner"].browse(pid) if pid else self.env["res.partner"].browse()

        @property
        def commercial_partner_id(self):
            cid = self._raw().get("commercial_partner_id") or self._raw().get("parent_id") or (self._ids[0] if self._ids else False)
            return self.env["res.partner"].browse(cid) if cid else self.env["res.partner"].browse()

        @property
        def user_ids(self):
            uids = self._raw().get("user_ids") or []
            return self.env["res.users"].browse(uids)

        def write(self, vals):
            self.env.cr._db.partner_writes.append((list(self._ids), dict(vals)))
            return super().write(vals)

    class _Step8Config(_s7._Step7Config):
        _fields = dict(_s7._Step7Config._fields, **{
            "home_delivery_only": True,
            "enable_next_day_delivery": True,
            "next_day_allowed_partner_ids": True,
            "enable_pickup_points": True,
            "pickup_allowed_partner_ids": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "home_delivery_only": False,
                "enable_next_day_delivery": True,
                "next_day_allowed_partner_ids": [],
                "enable_pickup_points": True,
                "pickup_allowed_partner_ids": [],
            })
            return d

        @property
        def next_day_allowed_partner_ids(self):
            return self.env["res.partner"].browse(self._raw().get("next_day_allowed_partner_ids") or [])

        @property
        def pickup_allowed_partner_ids(self):
            return self.env["res.partner"].browse(self._raw().get("pickup_allowed_partner_ids") or [])

        is_partner_allowed = RealConfig.is_partner_allowed

    class _Step8SaleOrderLine(_s7._Step7SaleOrderLine):
        _fields = dict(_s7._Step7SaleOrderLine._fields, **{
            "tax_id": True,
            "is_monta_surcharge": True,
            "is_monta_delivery_surcharge": True,
            "sequence": True,
            "product_uom": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "tax_id": [],
                "is_monta_surcharge": False,
                "is_monta_delivery_surcharge": False,
                "sequence": 10,
                "product_uom": False,
            })
            return d

        @property
        def tax_id(self):
            return self.env["account.tax"].browse(self._raw().get("tax_id") or [])

        def write(self, vals):
            vals = dict(vals)
            if "tax_id" in vals and isinstance(vals["tax_id"], list) and vals["tax_id"] and isinstance(vals["tax_id"][0], tuple):
                vals["tax_id"] = list(vals["tax_id"][0][2])
            return super().write(vals)

        def unlink(self):
            tbl = self.env.cr._state.setdefault(self._name, {})
            for i in list(self._ids):
                tbl.pop(i, None)
            return True

    class _Step8SaleOrder(_s7._Step7SaleOrder):
        _fields = dict(_s7._Step7SaleOrder._fields, **{
            "website_id": True,
            "fiscal_position_id": True,
            "pricelist_id": True,
            "carrier_id": True,
            "next_invoice_date": True,
            "transaction_ids": True,
            "monta_cleared_pickup_partner_id": True,
            "monta_packaging_type": True,
            "is_monta_delivery_allowed": True,
            "is_monta_next_day_allowed": True,
            "is_monta_pickup_allowed": True,
            "monta_home_delivery_only_enabled": True,
            "monta_can_change_to_home_delivery": True,
            "monta_pickup_shipper_warning": True,
            "monta_checkout_pickup_warning": True,
            "subscription_state": True,
            "plan_id": True,
            "monta_ship_without_mollie": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "website_id": False,
                "fiscal_position_id": False,
                "pricelist_id": False,
                "carrier_id": False,
                "next_invoice_date": False,
                "transaction_ids": [],
                "monta_cleared_pickup_partner_id": False,
                "monta_packaging_type": "deposit",
                "is_monta_delivery_allowed": False,
                "is_monta_next_day_allowed": False,
                "is_monta_pickup_allowed": False,
                "monta_home_delivery_only_enabled": False,
                "monta_can_change_to_home_delivery": False,
                "monta_pickup_shipper_warning": False,
                "monta_checkout_pickup_warning": False,
                "subscription_state": False,
                "plan_id": False,
                "monta_ship_without_mollie": False,
            })
            return d

        @property
        def website_id(self):
            wid = self._raw().get("website_id")
            return self.env["website"].browse(wid) if wid else self.env["website"].browse()

        @property
        def fiscal_position_id(self):
            fid = self._raw().get("fiscal_position_id")
            return self.env["account.fiscal.position"].browse(fid) if fid else self.env["account.fiscal.position"].browse()

        @property
        def pricelist_id(self):
            pid = self._raw().get("pricelist_id")
            return self.env["product.pricelist"].browse(pid) if pid else self.env["product.pricelist"].browse()

        @property
        def carrier_id(self):
            cid = self._raw().get("carrier_id")
            return self.env["delivery.carrier"].browse(cid) if cid else self.env["delivery.carrier"].browse()

        @property
        def transaction_ids(self):
            tids = self._raw().get("transaction_ids") or []
            return self.env["payment.transaction"].browse(tids)

        @property
        def monta_cleared_pickup_partner_id(self):
            pid = self._raw().get("monta_cleared_pickup_partner_id")
            return self.env["res.partner"].browse(pid) if pid else self.env["res.partner"].browse()

        @property
        def amount_total(self):
            return sum(
                float(getattr(l, "price_unit", 0.0) or 0.0) * float(getattr(l, "product_uom_qty", 1.0) or 1.0)
                for l in self.order_line
            )

        def __setattr__(self, name, value):
            if name in ("env", "_ids", "_name", "_context") or name.startswith("_"):
                return object.__setattr__(self, name, value)
            if name in self._fields and getattr(self, "_ids", None):
                self._raw()[name] = value
                return
            return object.__setattr__(self, name, value)

        def message_post(self, body="", **kwargs):
            self.env.cr._db.posted_notes.append((self.id, str(body), dict(kwargs)))
            return super().message_post(body=body, **kwargs)

        def search(self, domain, order=None, limit=None):
            self.env.cr._db.sale_order_searches.append(domain)
            return super().search(domain, order=order, limit=limit)

        def write(self, vals):
            manual_ship_warn_orders = []
            if (
                "partner_shipping_id" in vals
                and not self.env.context.get("monta_changing_to_home_delivery")
                and not self.env.context.get("monta_cleaning_pickup_cart")
                and not ("monta_shipper_code" in vals and not vals.get("monta_shipper_code"))
            ):
                new_ship_id = vals.get("partner_shipping_id") or False
                for order in self:
                    if order.state == "cancel":
                        continue
                    shipper_code = (order.monta_shipper_code or "").strip()
                    if not shipper_code:
                        continue
                    cur_ship_id = order.partner_shipping_id.id if order.partner_shipping_id else False
                    if new_ship_id == cur_ship_id:
                        continue
                    cfg = order._monta_config()
                    if cfg and getattr(cfg, "home_delivery_only", False):
                        manual_ship_warn_orders.append((order, shipper_code))

            res = super().write(vals)

            # Simulate sale_stock propagation + fiscal_position drift when partner_shipping_id changes
            if "partner_shipping_id" in vals and vals["partner_shipping_id"]:
                new_pid = vals["partner_shipping_id"]
                pk_tbl = self.env.cr._state.setdefault("stock.picking", {})
                so_tbl = self.env.cr._state.setdefault("sale.order", {})
                for order in self:
                    for pk in order.picking_ids:
                        if pk.state not in ("done", "cancel"):
                            pk_tbl[pk.id]["partner_id"] = new_pid
                    if getattr(self.env.cr._db, "simulate_fiscal_position_drift_to", False):
                        so_tbl[order.id]["fiscal_position_id"] = (
                            self.env.cr._db.simulate_fiscal_position_drift_to
                        )

            for order, shipper_code in manual_ship_warn_orders:
                order.message_post(
                    body=(
                        f"⚠️ Monta Integration: Delivery address was changed by hand, but Monta Shipper Code "
                        f"({shipper_code}) is still set. Parcels will still be sent to the "
                        f"pickup point until 'Change to home delivery' is used."
                    ),
                    subtype_xmlid="mail.mt_note",
                    partner_ids=[],
                )
            return res

        _compute_is_monta_delivery_allowed = RealSaleOrderFields._compute_is_monta_delivery_allowed
        _compute_monta_home_delivery_flags = RealSaleOrderFields._compute_monta_home_delivery_flags
        _compute_monta_checkout_pickup_warning = RealSaleOrderFields._compute_monta_checkout_pickup_warning
        _monta_home_delivery_text = RealSaleOrder._monta_home_delivery_text
        _monta_user_can_edit_ship_without_mollie = RealSaleOrder._monta_user_can_edit_ship_without_mollie
        _monta_user_can_change_to_home_delivery = RealSaleOrder._monta_user_can_change_to_home_delivery
        _monta_is_public_partner = RealSaleOrder._monta_is_public_partner
        _monta_partner_missing_address_fields = RealSaleOrder._monta_partner_missing_address_fields
        _monta_partner_is_complete_home_address = RealSaleOrder._monta_partner_is_complete_home_address
        _monta_partner_looks_like_pickup = RealSaleOrder._monta_partner_looks_like_pickup
        _monta_has_active_payment_transaction = RealSaleOrder._monta_has_active_payment_transaction
        _monta_clean_draft_pickup_cart = RealSaleOrder._monta_clean_draft_pickup_cart
        action_open_change_to_home_delivery_wizard = RealSaleOrder.action_open_change_to_home_delivery_wizard
        _monta_format_partner_address_summary = RealSaleOrder._monta_format_partner_address_summary
        _monta_change_to_home_delivery = RealSaleOrder._monta_change_to_home_delivery
        _monta_get_pickup_subscriptions = RealSaleOrder._monta_get_pickup_subscriptions
        action_open_pickup_subscriptions = RealSaleOrder.action_open_pickup_subscriptions
        _update_monta_packaging_surcharge = RealSaleOrder._update_monta_packaging_surcharge
        _update_monta_delivery_speed_surcharge = RealSaleOrder._update_monta_delivery_speed_surcharge

    class _Step8Wizard(_SimRecordSet):
        _name = "monta.change.home.delivery.wizard"
        _fields = {
            "sale_order_id": True,
            "customer_id": True,
            "commercial_partner_id": True,
            "current_shipping_id": True,
            "current_shipper_code": True,
            "partner_shipping_id": True,
            "pickup_address_warning": True,
            "incomplete_address_warning": True,
        }

        def __setattr__(self, name, value):
            if name in ("env", "_ids", "_name", "_context") or name.startswith("_"):
                return object.__setattr__(self, name, value)
            if name in self._fields and getattr(self, "_ids", None):
                self._raw()[name] = value
                return
            return object.__setattr__(self, name, value)

        @property
        def sale_order_id(self):
            sid = self._raw().get("sale_order_id")
            return self.env["sale.order"].browse(sid) if sid else self.env["sale.order"].browse()

        @property
        def partner_shipping_id(self):
            pid = self._raw().get("partner_shipping_id")
            return self.env["res.partner"].browse(pid) if pid else self.env["res.partner"].browse()

        _compute_address_warnings = RealWizard._compute_address_warnings
        action_confirm = RealWizard.action_confirm

    class _Step8Env(_s7._Step7Env):
        def __init__(self, db, registry, cursor=None, context=None, is_super=True, user_id=None):
            super().__init__(db, registry, cursor=cursor, context=context)
            self._is_super = is_super
            self._models["account.fiscal.position"] = _SimFiscalPos(self)
            self._models["product.pricelist"] = _SimPricelist(self)
            self._models["delivery.carrier"] = _SimCarrier(self)
            self._models["account.tax"] = _SimTax(self)
            self._models["website"] = _SimWebsite(self)
            self._models["payment.transaction"] = _SimPaymentTx(self)
            self._models["res.users"] = _Step8User(self)
            self._models["res.partner"] = _Step8Partner(self)
            self._models["monta.config"] = _Step8Config(self)
            self._models["sale.order"] = _Step8SaleOrder(self)
            self._models["sale.order.line"] = _Step8SaleOrderLine(self)
            self._models["monta.change.home.delivery.wizard"] = _Step8Wizard(self)
            if user_id is not None:
                self.user = self["res.users"].browse(user_id)

        def is_superuser(self):
            return self._is_super

        def with_user(self, user, is_super=False):
            return _Step8Env(
                self._db, self.registry, cursor=self.cr,
                context=dict(self.context), is_super=is_super, user_id=user.id,
            )

        def ref(self, xmlid, raise_if_not_found=True):
            if xmlid in getattr(self._db, "xmlids", {}):
                model_name, rec_id = self._db.xmlids[xmlid]
                return self[model_name].browse(rec_id)
            return super().ref(xmlid, raise_if_not_found=raise_if_not_found)

    class _Step8Cursor(_s7._Step7Cursor):
        def _make_env(self, ctx=None):
            return _Step8Env(self._db, self._registry, cursor=self, context=ctx or {})

    class _Step8Registry(_s7._Step7Registry):
        def cursor(self):
            return _Step8Cursor(self._db, self)

    class TestStep8PickupDetection(unittest.TestCase):
        """Pure-Python keyword detection & word-boundary checks."""

        def test_01_all_keywords_and_pba_separate_word(self):
            positives = [
                {"street2": "300 PBA"},
                {"street2": "PBA"},
                {"street2": "12-PBA"},
                {"company_name": "DHL Pakketautomaat"},
                {"company_name": "PostNL Pakketpunt Jumbo"},
                {"name": "DHL Servicepunt"},
                {"company_name": "PostNL punt Albert Heijn"},
                {"company_name": "PostNL-punt Primera"},
                {"company_name": "Postkantoor Amsterdam"},
                {"street": "Packstation 105"},
                {"company_name": "Hermes PaketShop"},
                {"street": "DHL Parcel Locker 42"},
            ]
            for kw in positives:
                with self.subTest(kw=kw):
                    self.assertTrue(RealPickupUtil.partner_matches_pickup_keywords(**kw))

        def test_02_no_false_positives_normal_streets_and_offices(self):
            negatives = [
                {"name": "Jan Jansen", "street": "Kerkstraat 12"},
                {"name": "Jan Jansen", "street": "Postkantoorstraat 12"},
                {"name": "Jan Jansen", "street": "Postkantoorplein 5"},
                {"name": "Acme B.V.", "company_name": "Acme Coffee Office B.V.", "street": "Herengracht 100", "street2": "Floor 3"},
                {"name": "Jan Jansen", "street": "Opbouwstraat 14", "street2": "300PBA"},
                {"name": "Jan Jansen", "street": "Keizersgracht 10", "street2": "PBA12"},
            ]
            for kw in negatives:
                with self.subTest(kw=kw):
                    self.assertFalse(RealPickupUtil.partner_matches_pickup_keywords(**kw))

    class TestStep8RemovePickupPointsSimulated(_Step8StaticMixin, unittest.TestCase):
        def setUp(self):
            self.db = _SimDB()
            self.db.partner_writes = []
            self.db.sale_order_searches = []
            self.db.posted_notes = []
            self.db.xmlids = {}
            self.db.simulate_fiscal_position_drift_to = False
            self.reg = _Step8Registry(self.db)
            self.cr = _Step8Cursor(self.db, self.reg)
            self.env = _Step8Env(self.db, self.reg, cursor=self.cr, is_super=True)

            self.nl = self.env["res.country"].create({"name": "Netherlands", "code": "NL"})
            self.be = self.env["res.country"].create({"name": "Belgium", "code": "BE"})
            self.company = self.env["res.company"].create({"name": "Moyee Coffee"})
            self.currency = self.env["res.currency"].create({"name": "EUR"})
            self.uom_unit = self.env["uom.uom"].create({"name": "Units"})
            self.fp_nl = self.env["account.fiscal.position"].create({"name": "NL Domestic"})
            self.fp_eu = self.env["account.fiscal.position"].create({"name": "EU B2C"})
            self.pricelist = self.env["product.pricelist"].create({"name": "EUR Public"})
            self.carrier = self.env["delivery.carrier"].create({"name": "PostNL Home"})
            self.tax9 = self.env["account.tax"].create({"name": "9% VAT"})

            # Public user & public partner
            self.pub_partner = self.env["res.partner"].create({
                "name": "Public user",
                "street": "Public Street 1",
                "zip": "1000AA",
                "city": "Amsterdam",
                "country_id": self.nl.id,
            })
            self.pub_partner.write({"commercial_partner_id": self.pub_partner.id})
            self.pub_user = self.env["res.users"].create({
                "name": "Public user",
                "partner_id": self.pub_partner.id,
                "_groups": ["base.group_public"],
                "_is_public": True,
            })
            self.pub_partner.write({"user_ids": [self.pub_user.id]})
            self.db.xmlids["base.public_partner"] = ("res.partner", self.pub_partner.id)
            self.db.xmlids["base.public_user"] = ("res.users", self.pub_user.id)
            self.website = self.env["website"].create({"name": "Moyee Shop", "user_id": self.pub_user.id})

            # Internal users: Salesperson vs Sales Manager vs Monta Admin
            self.salesperson = self.env["res.users"].create({
                "name": "Salesperson",
                "_groups": ["base.group_user", "sales_team.group_sale_salesman"],
            })
            self.sales_manager = self.env["res.users"].create({
                "name": "Sales Manager",
                "_groups": ["base.group_user", "sales_team.group_sale_manager"],
            })
            self.monta_admin = self.env["res.users"].create({
                "name": "Monta Admin",
                "_groups": ["base.group_user", "base.group_system"],
            })

            self.product = self.env["product.product"].create({
                "name": "Moyee Espresso 1kg",
                "default_code": "MOY-ESP-1KG",
                "list_price": 20.0,
                "uom_id": self.uom_unit.id,
            })

            self.cfg = self.env["monta.config"].create({
                "enabled": True,
                "home_delivery_only": False,
                "enable_next_day_delivery": True,
                "enable_pickup_points": True,
                "use_improved_address_split": True,
                "enable_error_classification_and_tickets": False,
                "validate_only_on_monta_shipped": True,
                "enable_route_filter": False,
                "allowed_company_ids": [self.company.id],
            })
            self.db.partner_writes.clear()

        def _make_partner(self, **kwargs):
            vals = {
                "name": "Anna Visser",
                "company_name": "",
                "parent_id": False,
                "type": "contact",
                "street": "Kerkstraat 12",
                "street2": "",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.nl.id,
                "phone": "0612345678",
                "mobile": "",
                "email": "anna@example.com",
                "user_ids": [],
            }
            vals.update(kwargs)
            p = self.env["res.partner"].create(vals)
            if not vals.get("commercial_partner_id"):
                comm_id = vals["parent_id"] if vals.get("parent_id") else p.id
                self.env.cr._state["res.partner"][p.id]["commercial_partner_id"] = comm_id
            return p

        def _make_order(self, name, partner, partner_shipping=None, state="sale",
                        website=None, shipper_code=False, shipper_options=False,
                        sub_state=False, next_invoice_date=False):
            so = self.env["sale.order"].create({
                "name": name,
                "state": state,
                "company_id": self.company.id,
                "currency_id": self.currency.id,
                "partner_id": partner.id,
                "partner_invoice_id": partner.id,
                "partner_shipping_id": (partner_shipping or partner).id,
                "website_id": website.id if website else False,
                "fiscal_position_id": self.fp_nl.id,
                "pricelist_id": self.pricelist.id,
                "carrier_id": self.carrier.id,
                "next_invoice_date": next_invoice_date,
                "monta_shipper_code": shipper_code,
                "monta_shipper_options": shipper_options,
                "subscription_state": sub_state,
                "is_subscription": bool(sub_state),
                "monta_delivery_type": "two_day",
                "monta_packaging_type": "deposit",
            })
            self.env["sale.order.line"].create({
                "order_id": so.id,
                "product_id": self.product.id,
                "name": self.product.name,
                "product_uom_qty": 1.0,
                "price_unit": 20.0,
                "tax_id": [self.tax9.id],
            })
            return so

        def _make_picking(self, so, name, partner=None, state="assigned",
                          monta_pushed=False, monta_push_state=False, origin=None):
            pk = self.env["stock.picking"].create({
                "name": name,
                "origin": origin or so.name,
                "sale_id": so.id,
                "company_id": self.company.id,
                "picking_type_code": "outgoing",
                "state": state,
                "partner_id": (partner or so.partner_shipping_id).id,
                "monta_pushed": monta_pushed,
                "monta_push_state": monta_push_state,
                "monta_bun_import": False,
            })
            self.env["stock.move"].create({
                "picking_id": pk.id,
                "product_id": self.product.id,
                "product_uom_qty": 1.0,
                "state": state,
            })
            return pk

        def test_01_switch_default_off_and_is_pickup_allowed_always_false(self):
            # Default on field definition is False
            f_def = RealConfig.home_delivery_only
            default_val = getattr(f_def, "default", getattr(f_def, "kwargs", {}).get("default", None))
            self.assertIs(default_val, False)
            # Even with legacy enable_pickup_points=True, is_monta_pickup_allowed is ALWAYS False
            self.cfg.write({"enable_pickup_points": True, "home_delivery_only": False})
            p = self._make_partner(street2="300 PBA")
            so = self._make_order("S8-OFF", p, state="draft", website=self.website, shipper_code="DHLservicepunt")
            so._compute_is_monta_delivery_allowed()
            self.assertFalse(so.is_monta_pickup_allowed)
            self.assertTrue(so.is_monta_delivery_allowed)

            # Switch OFF: no warning, ZERO sale.order searches, cart NOT cleaned
            self.db.sale_order_searches.clear()
            so._compute_monta_home_delivery_flags()
            so._compute_monta_checkout_pickup_warning()
            self.assertFalse(so.monta_home_delivery_only_enabled)
            self.assertFalse(so.monta_checkout_pickup_warning)
            self.assertEqual(len(self.db.sale_order_searches), 0)

            self.assertFalse(so._monta_clean_draft_pickup_cart())
            self.assertEqual(so.monta_shipper_code, "DHLservicepunt")

        def test_02_delivery_speed_and_packaging_prices_unchanged(self):
            p = self._make_partner()
            so = self._make_order("S8-PRICE", p, state="draft", website=self.website)
            self.assertAlmostEqual(so.amount_total, 20.0)

            # Next day adds 1.00
            so.write({"monta_delivery_type": "next_day"})
            so._update_monta_delivery_speed_surcharge()
            self.assertAlmostEqual(so.amount_total, 21.0)

            # Single-use packaging adds 0.25
            so.write({"monta_packaging_type": "single_use"})
            so._update_monta_packaging_surcharge()
            self.assertAlmostEqual(so.amount_total, 21.25)

            # Back to two_day + deposit -> exact 20.00 again
            so.write({"monta_delivery_type": "two_day", "monta_packaging_type": "deposit"})
            so._update_monta_delivery_speed_surcharge()
            so._update_monta_packaging_surcharge()
            self.assertAlmostEqual(so.amount_total, 20.0)

        def test_03_checkout_warnings_keywords_reused_contact_and_performance(self):
            self.cfg.write({"home_delivery_only": True})
            main_p = self._make_partner(name="Piet", street="Kerkstraat 12")
            pickup_p = self._make_partner(
                name="Piet", parent_id=main_p.id, type="delivery",
                street="Stationsplein 1", street2="", zip="1012AB", city="Amsterdam",
            )
            pba_p = self._make_partner(
                name="Piet", parent_id=main_p.id, type="delivery",
                street="Hoofdstraat 5", street2="300 PBA",
            )
            postkantoorstraat_p = self._make_partner(name="Piet", street="Postkantoorstraat 12")
            office_p = self._make_partner(
                name="Office Reception", company_name="Acme Coffee B.V.",
                street="Herengracht 100", street2="3e etage",
            )

            # 1. Cancelled & draft orders with shipper_code on pickup_p must NOT trigger reused-contact warning
            self._make_order("S8-CAN", main_p, partner_shipping=pickup_p, state="cancel", shipper_code="DHLservicepunt")
            self._make_order("S8-DRF", main_p, partner_shipping=pickup_p, state="draft", shipper_code="DHLservicepunt")
            cart_check = self._make_order("S8-CART1", main_p, partner_shipping=pickup_p, state="draft", website=self.website)
            self.db.sale_order_searches.clear()
            cart_check._compute_monta_checkout_pickup_warning()
            self.assertFalse(cart_check.monta_checkout_pickup_warning)
            self.assertEqual(len(self.db.sale_order_searches), 1, "At most ONE search per checkout page")

            # 2. Confirmed (state='sale') order on pickup_p -> triggers warning!
            self._make_order("S8-CONF", main_p, partner_shipping=pickup_p, state="sale", shipper_code="DHLservicepunt")
            self.db.sale_order_searches.clear()
            cart_check._compute_monta_checkout_pickup_warning()
            self.assertTrue(cart_check.monta_checkout_pickup_warning)
            self.assertEqual(len(self.db.sale_order_searches), 1)

            # 3. Customer's own main address used on confirmed order with shipper_code -> NO warning (0 searches!)
            self._make_order("S8-MAIN-PU", main_p, partner_shipping=main_p, state="sale", shipper_code="PAK")
            cart_main = self._make_order("S8-CART-MAIN", main_p, partner_shipping=main_p, state="draft", website=self.website)
            self.db.sale_order_searches.clear()
            cart_main._compute_monta_checkout_pickup_warning()
            self.assertFalse(cart_main.monta_checkout_pickup_warning)
            self.assertEqual(len(self.db.sale_order_searches), 0)

            # 4. "300 PBA" -> warning (in-memory, 0 searches!)
            cart_pba = self._make_order("S8-CART-PBA", main_p, partner_shipping=pba_p, state="draft", website=self.website)
            self.db.sale_order_searches.clear()
            cart_pba._compute_monta_checkout_pickup_warning()
            self.assertTrue(cart_pba.monta_checkout_pickup_warning)
            self.assertEqual(len(self.db.sale_order_searches), 0)

            # 5. "Postkantoorstraat 12" & business office -> NO warning
            cart_pkstr = self._make_order("S8-CART-PKSTR", postkantoorstraat_p, state="draft", website=self.website)
            cart_pkstr._compute_monta_checkout_pickup_warning()
            self.assertFalse(cart_pkstr.monta_checkout_pickup_warning)

            cart_office = self._make_order("S8-CART-OFF", office_p, state="draft", website=self.website)
            cart_office._compute_monta_checkout_pickup_warning()
            self.assertFalse(cart_office.monta_checkout_pickup_warning)

            # 6. List-view order flags run ZERO DB searches even for multiple rows
            self.db.sale_order_searches.clear()
            many = self.env["sale.order"].browse([cart_check.id, cart_main.id, cart_pba.id, cart_office.id])
            many._compute_monta_home_delivery_flags()
            self.assertEqual(len(self.db.sale_order_searches), 0)

        def test_04_cart_cleanup_complete_incomplete_guest_payment_and_confirmed(self):
            self.cfg.write({"home_delivery_only": True})
            main_ok = self._make_partner(name="Lotte", street="Kerkstraat 12", zip="1015CR", city="Amsterdam")
            pickup_ok = self._make_partner(name="Lotte", parent_id=main_ok.id, type="delivery", street="Station 1")
            cart1 = self._make_order(
                "S8-CLN1", main_ok, partner_shipping=pickup_ok, state="draft",
                website=self.website, shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
            )
            self.assertTrue(cart1._monta_clean_draft_pickup_cart())
            self.assertFalse(cart1.monta_shipper_code)
            self.assertFalse(cart1.monta_shipper_options)
            self.assertEqual(cart1.partner_shipping_id.id, main_ok.id)
            self.assertAlmostEqual(cart1.amount_total, 20.0)
            self.assertEqual(cart1.carrier_id.id, self.carrier.id)

            # Incomplete customer main address -> shipper fields cleared, pickup contact kept + warning ON!
            main_inc = self._make_partner(name="Bas", street="", zip="", city="")
            pickup_inc = self._make_partner(name="Bas", parent_id=main_inc.id, type="delivery", street="Markt 5")
            cart2 = self._make_order(
                "S8-CLN2", main_inc, partner_shipping=pickup_inc, state="sent",
                website=self.website, shipper_code="PAK", shipper_options='[]',
            )
            self.assertTrue(cart2._monta_clean_draft_pickup_cart())
            self.assertFalse(cart2.monta_shipper_code)
            self.assertEqual(cart2.partner_shipping_id.id, pickup_inc.id)
            self.assertEqual(cart2.monta_cleared_pickup_partner_id.id, pickup_inc.id)
            cart2._compute_monta_checkout_pickup_warning()
            self.assertTrue(cart2.monta_checkout_pickup_warning)

            # Adjustment 1: Guest cart (public user partner_id) -> clear shipper fields ONLY, never use public partner
            guest_pickup = self._make_partner(name="Guest Pickup", street="Brink 4", zip="1234AB", city="Utrecht")
            cart_guest = self._make_order(
                "S8-GUEST", self.pub_partner, partner_shipping=guest_pickup, state="draft",
                website=self.website, shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
            )
            self.assertTrue(cart_guest._monta_clean_draft_pickup_cart())
            self.assertFalse(cart_guest.monta_shipper_code)
            self.assertFalse(cart_guest.monta_shipper_options)
            self.assertEqual(cart_guest.partner_shipping_id.id, guest_pickup.id)
            self.assertNotEqual(cart_guest.partner_shipping_id.id, self.pub_partner.id)

            # Adjustment 3: Cart with payment transaction in pending/authorized/done -> NOT cleaned!
            for tx_state in ("pending", "authorized", "done"):
                cart_pay = self._make_order(
                    f"S8-PAY-{tx_state}", main_ok, partner_shipping=pickup_ok, state="draft",
                    website=self.website, shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
                )
                tx = self.env["payment.transaction"].create({
                    "sale_order_ids": [cart_pay.id],
                    "state": tx_state,
                })
                self.env.cr._state["sale.order"][cart_pay.id]["transaction_ids"].append(tx.id)
                self.assertFalse(cart_pay._monta_clean_draft_pickup_cart())
                self.assertEqual(cart_pay.monta_shipper_code, "DHLservicepunt")
                self.assertEqual(cart_pay.partner_shipping_id.id, pickup_ok.id)

            # Confirmed order -> NEVER cleaned
            so_conf = self._make_order(
                "S8-CONF-NO", main_ok, partner_shipping=pickup_ok, state="sale",
                website=self.website, shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
            )
            self.assertFalse(so_conf._monta_clean_draft_pickup_cart())
            self.assertEqual(so_conf.monta_shipper_code, "DHLservicepunt")
            self.assertEqual(so_conf.partner_shipping_id.id, pickup_ok.id)

        def test_05_checkout_controller_safety_savepoint_and_kwargs(self):
            self.cfg.write({"home_delivery_only": True})
            secret_p = self._make_partner(name="Geheime Klant", street="Geheimelaan 99")
            cart = self._make_order("S8-BOOM", secret_p, state="draft", website=self.website, shipper_code="PAK")

            class _TestCheckout(RealCtrlMod.MontaWebsiteSaleCheckout, _SimBaseWebsiteSale):
                pass

            fake_website = types.SimpleNamespace(sale_get_order=lambda: cart)
            fake_req = types.SimpleNamespace(website=fake_website, env=self.env)

            class _Cap(logging.Handler):
                def __init__(self):
                    super().__init__()
                    self.msgs = []
                def emit(self, record):
                    self.msgs.append(self.format(record))

            cap = _Cap()
            ctrl_logger = logging.getLogger("monta_pkg.controllers.monta_pickup")
            ctrl_logger.addHandler(cap)
            try:
                with patch.object(RealCtrlMod, "request", fake_req), \
                     patch.object(_Step8SaleOrder, "_monta_clean_draft_pickup_cart", side_effect=RuntimeError("db fail")):
                    ctrl = _TestCheckout()
                    r1 = ctrl.shop_checkout("pos1", try_skip_step=True, custom_arg="keep_me")
                    r2 = ctrl.shop_payment("pos2", another_kw="keep_me_too")
            finally:
                ctrl_logger.removeHandler(cap)

            self.assertEqual(r1, ("checkout_ok", ("pos1",), {"try_skip_step": True, "custom_arg": "keep_me"}))
            self.assertEqual(r2, ("payment_ok", ("pos2",), {"another_kw": "keep_me_too"}))
            joined = "\n".join(cap.msgs)
            self.assertIn("S8-BOOM", joined)
            self.assertNotIn("Geheime Klant", joined)
            self.assertNotIn("Geheimelaan", joined)

        def test_06_pickup_subscription_renewal_unchanged_and_list_viewable_when_off(self):
            main_p = self._make_partner(name="Eva Bakker", street="Kerkstraat 12")
            pickup_p = self._make_partner(
                name="Eva Bakker", parent_id=main_p.id, type="delivery",
                company_name="", street="Dorpsstraat 1", street2="300 PBA",
                zip="1234AB", city="Utrecht",
            )
            sub_run = self._make_order(
                "SUB-RUN", main_p, partner_shipping=pickup_p, state="sale",
                shipper_code="DHLservicepunt", shipper_options='[{"ShipperCode":"DHLservicepunt","Code":"point","Value":"NL-123"}]',
                sub_state="3_progress", next_invoice_date=date(2027, 1, 15),
            )
            sub_pause = self._make_order(
                "SUB-PAUSE", main_p, partner_shipping=pickup_p, state="sale",
                shipper_code="PAK", shipper_options='[]',
                sub_state="4_paused", next_invoice_date=date(2027, 2, 1),
            )
            self._make_order(
                "SUB-CHURN", main_p, partner_shipping=pickup_p, state="sale",
                shipper_code="PAK", sub_state="6_churn",
            )
            self._make_order(
                "SUB-HOME", main_p, partner_shipping=main_p, state="sale",
                shipper_code=False, sub_state="3_progress",
            )

            # Option (b): Pickup Subscriptions list is viewable even when home_delivery_only is OFF!
            self.cfg.write({"home_delivery_only": False})
            found = self.env["sale.order"]._monta_get_pickup_subscriptions()
            self.assertEqual(set(found.ids), {sub_run.id, sub_pause.id})

            # Renewal payload with home_delivery_only ON (before button is used) is identical to OFF
            pl_before = sub_run._prepare_monta_order_payload()
            self.cfg.write({"home_delivery_only": True})
            pl_after = sub_run._prepare_monta_order_payload()
            self.assertEqual(pl_before, pl_after)
            self.assertEqual(pl_after["ShipperCodes"], ["DHLservicepunt"])
            self.assertEqual(pl_after["ShipperOptions"][0]["Value"], "NL-123")

        def test_07_change_to_home_delivery_button_guards_financials_pickings_and_step7(self):
            from odoo.exceptions import AccessError, UserError

            self.cfg.write({"home_delivery_only": True})
            main_p = self._make_partner(name="Tom de Vries", street="Davisstraat 38-1", zip="1057TL", city="Amsterdam")
            pickup_p = self._make_partner(
                name="Tom de Vries", parent_id=main_p.id, type="delivery",
                street="Station 2", street2="300 PBA", zip="1012AB", city="Amsterdam",
            )
            be_p = self._make_partner(
                name="Tom BE", parent_id=main_p.id, type="delivery",
                street="Meir 10", zip="2000", city="Antwerpen", country_id=self.be.id,
            )
            incomplete_p = self._make_partner(
                name="Tom Incomplete", parent_id=main_p.id, type="delivery",
                street="Kerkstraat 1", zip="", city="Amsterdam",
            )
            other_customer = self._make_partner(name="Other Customer", street="Andereweg 5")

            so = self._make_order(
                "SUB-CHANGE", main_p, partner_shipping=pickup_p, state="sale",
                shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
                sub_state="3_progress", next_invoice_date=date(2027, 1, 20),
            )
            pk_sent_open = self._make_picking(so, "WH/OUT/SENT", partner=pickup_p, state="assigned", monta_pushed=True, monta_push_state="sent")
            pk_unsent = self._make_picking(so, "WH/OUT/UNSENT", partner=pickup_p, state="assigned", monta_pushed=False, monta_push_state=False)

            # 1. Salesperson blocked
            env_sp = self.env.with_user(self.salesperson, is_super=False)
            with self.assertRaises(AccessError):
                env_sp["sale.order"].browse(so.id)._monta_change_to_home_delivery(main_p)

            env_mgr = self.env.with_user(self.sales_manager, is_super=False)
            so_mgr = env_mgr["sale.order"].browse(so.id)

            # 2. Incomplete address blocked
            with self.assertRaises(UserError):
                so_mgr._monta_change_to_home_delivery(incomplete_p)

            # 3. Other customer's address blocked
            with self.assertRaises(UserError):
                so_mgr._monta_change_to_home_delivery(other_customer)

            # 4. Cross-country blocked with exact VAT message
            with self.assertRaises(UserError) as ctx_vat:
                so_mgr._monta_change_to_home_delivery(be_p)
            self.assertIn("another country", str(ctx_vat.exception))
            self.assertIn("finance", str(ctx_vat.exception).lower())

            # 5. Open delivery pending push -> blocked!
            self.env.cr._state["stock.picking"][pk_unsent.id]["monta_push_state"] = "pending"
            with self.assertRaises(UserError) as ctx_pend:
                so_mgr._monta_change_to_home_delivery(main_p)
            self.assertIn("being sent to Monta", str(ctx_pend.exception))
            self.env.cr._state["stock.picking"][pk_unsent.id]["monta_push_state"] = False

            # 6. Open send/cancel retry -> blocked!
            retry = self.env["monta.confirmation.retry"].create({
                "picking_id": pk_unsent.id,
                "operation_type": "outbound_push",
                "state": "pending",
            })
            with self.assertRaises(UserError) as ctx_ret:
                so_mgr._monta_change_to_home_delivery(main_p)
            self.assertIn("being sent to Monta", str(ctx_ret.exception))
            self.env.cr._state["monta.confirmation.retry"][retry.id]["state"] = "resolved"

            # 7. Wizard warnings: warns on pickup-looking address, errors on incomplete
            wiz = env_mgr["monta.change.home.delivery.wizard"].create({
                "sale_order_id": so.id,
                "partner_shipping_id": pickup_p.id,
            })
            wiz._compute_address_warnings()
            self.assertTrue(wiz.pickup_address_warning)
            self.assertFalse(wiz.incomplete_address_warning)

            # 8. Execute change with simulated fiscal_position drift -> financials preserved,
            #    sent delivery UNTOUCHED, unsent delivery updated, 0 res.partner writes, 1 internal note, 0 emails, 0 HTTP
            self.db.simulate_fiscal_position_drift_to = self.fp_eu.id
            self.db.partner_writes.clear()
            mail_before = len(self.env.cr._state.get("mail.mail", {}))
            notes_before = len([n for n in self.db.posted_notes if n[0] == so.id])
            http_before = len(self.reg.http_calls)

            so_mgr._monta_change_to_home_delivery(main_p)

            self.assertEqual(so.partner_shipping_id.id, main_p.id)
            self.assertFalse(so.monta_shipper_code)
            self.assertFalse(so.monta_shipper_options)
            self.assertEqual(so.fiscal_position_id.id, self.fp_nl.id, "Fiscal position must stay unchanged")
            self.assertEqual(so.pricelist_id.id, self.pricelist.id)
            self.assertEqual(so.carrier_id.id, self.carrier.id)
            self.assertEqual(so.next_invoice_date, date(2027, 1, 20))
            self.assertAlmostEqual(so.amount_total, 20.0)
            self.assertEqual(so.order_line[0].tax_id.ids, [self.tax9.id])
            self.assertEqual(pk_sent_open.partner_id.id, pickup_p.id, "Already-sent delivery MUST stay untouched")
            self.assertEqual(pk_unsent.partner_id.id, main_p.id, "Unsent delivery updated")
            self.assertEqual(len(self.db.partner_writes), 0, "Never edit res.partner")
            self.assertEqual(len(self.env.cr._state.get("mail.mail", {})), mail_before, "No email sent")
            self.assertEqual(len(self.reg.http_calls), http_before, "No push to Monta")
            so_notes = [n for n in self.db.posted_notes if n[0] == so.id]
            self.assertEqual(len(so_notes) - notes_before, 1, "Exactly one internal log note")
            self.assertEqual(so_notes[-1][2].get("subtype_xmlid"), "mail.mt_note")
            self.assertEqual(so_notes[-1][2].get("partner_ids"), [])

            # 9. After clearing shipper code, Step 7 address check & improved split NOW run!
            missing, warns = so._monta_check_address_before_push(cfg=self.cfg)
            self.assertEqual(missing, [])
            self.assertEqual(warns, [])
            pl = so._prepare_monta_order_payload()
            self.assertNotIn("ShipperCodes", pl)
            self.assertEqual(pl["ConsumerDetails"]["DeliveryAddress"]["Street"], "Davisstraat")
            self.assertEqual(pl["ConsumerDetails"]["DeliveryAddress"]["HouseNumber"], "38")
            self.assertEqual(pl["ConsumerDetails"]["DeliveryAddress"]["HouseNumberAddition"], "1")

        def test_08_manual_partner_shipping_change_logs_one_warning_no_email(self):
            self.cfg.write({"home_delivery_only": True})
            main_p = self._make_partner(name="Sander", street="Kerkstraat 12")
            pickup_p = self._make_partner(name="Sander", parent_id=main_p.id, type="delivery", street="Station 1")
            so = self._make_order(
                "S8-MANUAL", main_p, partner_shipping=pickup_p, state="sale",
                shipper_code="DHLservicepunt",
            )
            so._compute_monta_home_delivery_flags()
            self.assertTrue(so.monta_pickup_shipper_warning)

            mail_before = len(self.env.cr._state.get("mail.mail", {}))
            notes_before = len([n for n in self.db.posted_notes if n[0] == so.id])
            so.write({"partner_shipping_id": main_p.id})

            so_notes = [n for n in self.db.posted_notes if n[0] == so.id]
            self.assertEqual(len(so_notes) - notes_before, 1)
            self.assertEqual(so_notes[-1][2].get("subtype_xmlid"), "mail.mt_note")
            self.assertEqual(so_notes[-1][2].get("partner_ids"), [])
            self.assertIn("DHLservicepunt", so_notes[-1][1])
            self.assertEqual(len(self.env.cr._state.get("mail.mail", {})), mail_before)

        def test_09_markup_log_note_escaping_and_home_delivery_text_method(self):
            from monta_pkg.utils.html_markup import Markup
            self.cfg.write({"home_delivery_only": True})
            p_xss = self._make_partner(name="<b>Test</b>", street="Kerkstraat 12", zip="1015CR", city="Amsterdam")
            p_pick = self._make_partner(name="<b>Test</b>", parent_id=p_xss.id, type="delivery", street="Station 1")
            so = self._make_order(
                "S8-XSS", p_xss, partner_shipping=p_pick, state="sale",
                shipper_code="DHLservicepunt",
            )
            env_mgr = self.env.with_user(self.sales_manager, is_super=False)
            self.db.posted_notes.clear()
            env_mgr["sale.order"].browse(so.id)._monta_change_to_home_delivery(p_xss)
            self.assertEqual(len(self.db.posted_notes), 1)
            raw_body = self.db.posted_notes[0][1]
            self.assertIn("<br/>", raw_body)
            self.assertNotIn("&lt;br", raw_body)
            self.assertIn("&lt;b&gt;Test&lt;/b&gt;", raw_body)
            self.assertNotIn("<b>Test</b>", raw_body)

            # Verify _monta_home_delivery_text handles explicit lang, context lang, fallback, and never raises
            self.assertEqual(so._monta_home_delivery_text("notice", lang="nl_NL"), NOTICE_NL)
            self.assertEqual(so._monta_home_delivery_text("notice", lang="de_DE"), NOTICE_DE)
            self.assertEqual(so.with_context(lang="nl_NL")._monta_home_delivery_text("warning"), WARNING_NL)
            self.assertEqual(so.with_context(lang="de_DE")._monta_home_delivery_text("delivery_speed_title"), SPEED_TITLE_DE)
            self.assertEqual(so.with_context(lang="fr_FR")._monta_home_delivery_text("notice"), NOTICE_EN)
            self.assertEqual(so._monta_home_delivery_text("unknown_key", lang="nl_NL"), "")
            self.assertIsInstance(Markup("a<br/>{}").format("<b>x</b>"), Markup)


# ==============================================================================
# Real Odoo 18 Integration Tests (tag: monta_step8)
# ==============================================================================
if HAS_ODOO:
    from odoo import Command
    from odoo.exceptions import AccessError, UserError
    from odoo.tests.common import HttpCase, TransactionCase, tagged
    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step8")
    class TestStep8RemovePickupPointsOdoo(_Step8StaticMixin, TransactionCase):
        """
        Real Odoo 18 integration tests for Step 8:
          - enable_route_filter = False
          - no_reset_password = True
          - Normal (non-recurring) product for normal orders
          - plan_id + recurring product for subscriptions
          - procurement.group with sale_id on delivery and move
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
            self.be = self.env.ref("base.be")
            self.website = self.env["website"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            if not self.website:
                self.website = self.env["website"].sudo().create({
                    "name": "QA Step8 Website",
                    "company_id": self.company.id,
                })

            self.salesperson = self.env["res.users"].sudo().with_context(no_reset_password=True).create({
                "name": "QA Step8 Salesperson",
                "login": "qa_step8_salesperson",
                "email": "qa.step8.sp@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_salesman").id,
                ])],
            })
            self.sales_manager = self.env["res.users"].sudo().with_context(no_reset_password=True).create({
                "name": "QA Step8 Sales Manager",
                "login": "qa_step8_manager",
                "email": "qa.step8.mgr@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_manager").id,
                ])],
            })

            vals_norm = {
                "name": "QA Step8 Normal Coffee",
                "default_code": "QA-S8-NORM",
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
                "name": "QA Step8 Sub Coffee",
                "default_code": "QA-S8-SUB",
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
                        "name": "QA Step8 Monthly Plan",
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
                "home_delivery_only": False,
                "enable_next_day_delivery": True,
                "enable_pickup_points": True,
                "use_improved_address_split": True,
                "validate_only_on_monta_shipped": True,
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.set([self.company.id])],
            })

            self.http_calls = []

            def _fake_request(client_self, order, method, path, payload=None, headers=None):
                self.http_calls.append({"method": method, "path": path, "payload": copy.deepcopy(payload)})
                return 200, {"OrderId": f"M-{len(self.http_calls)}"}

            p_http = patch.object(MontaClient, "request", autospec=True, side_effect=_fake_request)
            p_http.start()
            self.addCleanup(p_http.stop)

        def _make_partner(self, **kwargs):
            vals = {
                "name": "QA Step8 Customer",
                "company_name": "",
                "street": "Kerkstraat 12",
                "street2": "",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.nl.id,
                "phone": "0612345678",
                "email": "qa.step8@example.com",
            }
            vals.update(kwargs)
            p_fields = self.env["res.partner"]._fields
            clean = {k: v for k, v in vals.items() if k in p_fields}
            return self.env["res.partner"].sudo().create(clean)

        def _make_order(self, name, partner, partner_shipping=None, is_sub=False,
                        state="sale", sub_state="3_progress", website=None,
                        shipper_code=False, shipper_options=False, next_invoice_date=False):
            prod = self.sub_product if is_sub else self.normal_product
            so_vals = {
                "name": name,
                "partner_id": partner.id,
                "partner_invoice_id": partner.id,
                "partner_shipping_id": (partner_shipping or partner).id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod.id,
                    "product_uom_qty": 1.0,
                    "price_unit": prod.list_price,
                })],
            }
            if website and "website_id" in self.env["sale.order"]._fields:
                so_vals["website_id"] = website.id
            if is_sub and self.sub_plan and "plan_id" in self.env["sale.order"]._fields:
                so_vals["plan_id"] = self.sub_plan.id
            so = self.env["sale.order"].sudo().create(so_vals)
            wvals = {
                "state": state,
                "monta_shipper_code": shipper_code,
                "monta_shipper_options": shipper_options,
            }
            if is_sub:
                if "subscription_state" in so._fields:
                    wvals["subscription_state"] = sub_state
                if "is_subscription" in so._fields:
                    wvals["is_subscription"] = True
                if next_invoice_date and "next_invoice_date" in so._fields:
                    wvals["next_invoice_date"] = next_invoice_date
            so.sudo().with_context(monta_skip_push=True, skip_monta_write_hook=True).write(wvals)
            return so

        def _make_picking(self, so, name, partner=None, monta_pushed=False, monta_push_state=False, is_renewal=False):
            prod = so.order_line[0].product_id
            group = self.env["procurement.group"].sudo().create({
                "name": name,
                "sale_id": so.id,
            })
            origin = f"{so.name} (Subscription Renewal - INV/QA)" if is_renewal else so.name
            pk = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": (partner or so.partner_shipping_id).id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "group_id": group.id,
                "origin": origin,
                "monta_pushed": monta_pushed,
                "monta_push_state": monta_push_state,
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
            pk.sudo().with_context(monta_skip_push=True).action_confirm()
            pk.sudo().action_assign()
            return pk.with_context(monta_skip_push=False)

        def test_real_01_checkout_pricing_and_switch_off_vs_on_warnings(self):
            p_main = self._make_partner(street="Kerkstraat 12")
            p_pba = self._make_partner(parent_id=p_main.id, type="delivery", street="Dorpsstraat 1", street2="300 PBA")
            p_reused = self._make_partner(parent_id=p_main.id, type="delivery", street="Stationsplein 2")
            p_pkstr = self._make_partner(street="Postkantoorstraat 12")
            p_office = self._make_partner(name="Office Desk", company_name="Moyee Office B.V.", street="Herengracht 100")

            # Pricing: normal / next_day + deposit / single_use
            cart = self._make_order("QA-S8-PRICE", p_main, state="draft", website=self.website)
            base_total = cart.amount_total
            cart.sudo().write({"monta_delivery_type": "next_day"})
            cart._update_monta_delivery_speed_surcharge()
            next_day_total = cart.amount_total
            self.assertGreater(next_day_total, base_total)
            cart.sudo().write({"monta_packaging_type": "single_use"})
            cart._update_monta_packaging_surcharge()
            both_total = cart.amount_total
            self.assertGreater(both_total, next_day_total)
            cart.sudo().write({"monta_delivery_type": "two_day", "monta_packaging_type": "deposit"})
            cart._update_monta_delivery_speed_surcharge()
            cart._update_monta_packaging_surcharge()
            self.assertAlmostEqual(cart.amount_total, base_total, places=2)

            # Switch OFF: is_monta_pickup_allowed always False, no notice/warning, cart untouched
            self.cfg.write({"home_delivery_only": False, "enable_pickup_points": True})
            cart_pba = self._make_order(
                "QA-S8-OFF-CART", p_main, partner_shipping=p_pba, state="draft",
                website=self.website, shipper_code="DHLservicepunt", shipper_options='[]',
            )
            self.assertFalse(cart_pba.is_monta_pickup_allowed)
            self.assertFalse(cart_pba.monta_home_delivery_only_enabled)
            self.assertFalse(cart_pba.monta_checkout_pickup_warning)
            self.assertFalse(cart_pba._monta_clean_draft_pickup_cart())
            self.assertEqual(cart_pba.monta_shipper_code, "DHLservicepunt")

            # Switch ON: warnings & non-warnings
            self.cfg.write({"home_delivery_only": True})
            cart_pba.invalidate_recordset()
            self.assertTrue(cart_pba.monta_home_delivery_only_enabled)
            self.assertTrue(cart_pba.monta_checkout_pickup_warning)

            # Cancelled / draft order on p_reused must NOT trigger warning
            self._make_order("QA-S8-CAN", p_main, partner_shipping=p_reused, state="cancel", shipper_code="PAK")
            self._make_order("QA-S8-DRF", p_main, partner_shipping=p_reused, state="draft", shipper_code="PAK")
            cart_reused = self._make_order("QA-S8-REUSED", p_main, partner_shipping=p_reused, state="draft", website=self.website)
            self.assertFalse(cart_reused.monta_checkout_pickup_warning)

            # Confirmed order on p_reused DOES trigger warning
            self._make_order("QA-S8-CONF", p_main, partner_shipping=p_reused, state="sale", shipper_code="PAK")
            cart_reused.invalidate_recordset()
            self.assertTrue(cart_reused.monta_checkout_pickup_warning)

            # Main address used on confirmed order with shipper code -> NO warning
            self._make_order("QA-S8-MAIN-PU", p_main, partner_shipping=p_main, state="sale", shipper_code="PAK")
            cart_main = self._make_order("QA-S8-MAIN", p_main, partner_shipping=p_main, state="draft", website=self.website)
            self.assertFalse(cart_main.monta_checkout_pickup_warning)

            # Postkantoorstraat & business office -> NO warning
            self.assertFalse(self._make_order("QA-S8-PKS", p_pkstr, state="draft", website=self.website).monta_checkout_pickup_warning)
            self.assertFalse(self._make_order("QA-S8-BIZ", p_office, state="draft", website=self.website).monta_checkout_pickup_warning)

        def test_real_02_cart_cleanup_guest_payment_confirmed_and_translations(self):
            self.cfg.write({"home_delivery_only": True})
            p_main = self._make_partner(street="Kerkstraat 12", zip="1015CR", city="Amsterdam")
            p_pick = self._make_partner(parent_id=p_main.id, type="delivery", street="Station 1")

            # Complete main address -> cleared & switched
            cart = self._make_order(
                "QA-S8-CLN", p_main, partner_shipping=p_pick, state="draft",
                website=self.website, shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
            )
            self.assertTrue(cart._monta_clean_draft_pickup_cart())
            self.assertFalse(cart.monta_shipper_code)
            self.assertFalse(cart.monta_shipper_options)
            self.assertEqual(cart.partner_shipping_id, p_main)

            # Guest cart (public user) -> only shipper fields cleared, public partner NOT used as delivery address
            pub_partner = (
                self.website.user_id.partner_id
                if self.website and self.website.user_id and self.website.user_id.partner_id
                else self.env.ref("base.public_partner")
            )
            guest_ship = self._make_partner(name="Guest Pickup", street="Markt 3", zip="3511AB", city="Utrecht")
            cart_guest = self._make_order(
                "QA-S8-GUEST", pub_partner, partner_shipping=guest_ship, state="draft",
                website=self.website, shipper_code="PAK", shipper_options='[]',
            )
            self.assertTrue(cart_guest._monta_clean_draft_pickup_cart())
            self.assertFalse(cart_guest.monta_shipper_code)
            self.assertFalse(cart_guest.monta_shipper_options)
            self.assertEqual(cart_guest.partner_shipping_id, guest_ship)

            # Confirmed order -> NOT cleaned
            so_conf = self._make_order(
                "QA-S8-CONF-CLN", p_main, partner_shipping=p_pick, state="sale",
                website=self.website, shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
            )
            self.assertFalse(so_conf._monta_clean_draft_pickup_cart())
            self.assertEqual(so_conf.monta_shipper_code, "DHLservicepunt")

            # QWeb template rendering: switch OFF -> no notice/warning; switch ON -> EN/NL/DE texts
            # Also verify payment-in-progress cart is NOT cleaned (if payment.transaction exists)
            if "payment.transaction" in self.env:
                provider = self.env["payment.provider"].sudo().search([], limit=1)
                if provider:
                    cart_pay = self._make_order(
                        "QA-S8-PAY-CLN", p_main, partner_shipping=p_pick, state="draft",
                        website=self.website, shipper_code="DHLservicepunt", shipper_options='[{"Code":"x"}]',
                    )
                    tx_vals = {
                        "provider_id": provider.id,
                        "amount": cart_pay.amount_total or 20.0,
                        "currency_id": cart_pay.currency_id.id,
                        "partner_id": p_main.id,
                        "reference": "QA-S8-TX-PEND",
                        "state": "pending",
                        "sale_order_ids": [Command.set([cart_pay.id])],
                    }
                    pm = self.env["payment.method"].sudo().search([], limit=1)
                    if pm and "payment_method_id" in self.env["payment.transaction"]._fields:
                        tx_vals["payment_method_id"] = pm.id
                    self.env["payment.transaction"].sudo().create(tx_vals)
                    self.assertFalse(cart_pay._monta_clean_draft_pickup_cart())
                    self.assertEqual(cart_pay.monta_shipper_code, "DHLservicepunt")

            # Verify live checkout HTML block via QWeb rendering (switch OFF vs ON, EN/NL/DE)
            # No _update_translations and no try/except hiding errors.
            view = self.env.ref("Monta-Odoo-Integration.monta_pickup_widget_inject")
            p_pba_render = self._make_partner(parent_id=p_main.id, type="delivery", street="Dorpsstraat 1", street2="300 PBA")
            cart_render = self._make_order(
                "QA-S8-RENDER", p_main, partner_shipping=p_pba_render, state="draft", website=self.website
            )

            # Extract the inner <t> snippet from view arch_db and render via ir.qweb
            from lxml import etree as lxml_etree

            def _render_snippet(lang_code):
                arch = view.arch_db
                root = lxml_etree.fromstring(arch.encode("utf-8"))
                xpath_el = root.find(".//xpath")
                inner_xml = "".join(
                    lxml_etree.tostring(ch, encoding="unicode") for ch in xpath_el
                )
                qweb_arch = f"<div>{inner_xml}</div>"
                rendered = self.env["ir.qweb"].with_context(lang=lang_code)._render(
                    lxml_etree.fromstring(qweb_arch.encode("utf-8")),
                    {"website_sale_order": cart_render.with_context(lang=lang_code)},
                )
                return str(rendered)

            # Switch OFF -> HTML has NO notice and NO warning, delivery speed still rendered
            self.cfg.write({"home_delivery_only": False})
            cart_render.invalidate_recordset()
            html_off = _render_snippet("en_US")
            self.assertNotIn(NOTICE_EN, html_off)
            self.assertNotIn(WARNING_EN, html_off)
            self.assertNotIn("monta_use_pickup", html_off)
            self.assertIn(SPEED_TITLE_EN, html_off)
            self.assertIn(TWO_DAY_EN, html_off)

            # Switch ON -> EN, NL, DE rendered HTML show exact notice, warning, and delivery speed texts
            self.cfg.write({"home_delivery_only": True})
            cart_render.invalidate_recordset()

            html_en = _render_snippet("en_US")
            self.assertIn(NOTICE_EN, html_en)
            self.assertIn(WARNING_EN, html_en)
            self.assertIn(SPEED_TITLE_EN, html_en)
            self.assertIn(TWO_DAY_EN, html_en)
            self.assertIn(TWO_DAY_DESC_EN, html_en)
            self.assertIn(NEXT_DAY_EN, html_en)
            self.assertIn(NEXT_DAY_DESC_EN, html_en)

            html_nl = _render_snippet("nl_NL")
            self.assertIn(NOTICE_NL, html_nl)
            self.assertIn(WARNING_NL, html_nl)
            self.assertIn(SPEED_TITLE_NL, html_nl)
            self.assertIn(TWO_DAY_NL, html_nl)
            self.assertIn(TWO_DAY_DESC_NL, html_nl)
            self.assertIn(NEXT_DAY_NL, html_nl)
            self.assertIn(NEXT_DAY_DESC_NL, html_nl)

            html_de = _render_snippet("de_DE")
            self.assertIn(NOTICE_DE, html_de)
            self.assertIn(WARNING_DE, html_de)
            self.assertIn(SPEED_TITLE_DE, html_de)
            self.assertIn(TWO_DAY_DE, html_de)
            self.assertIn(TWO_DAY_DESC_DE, html_de)
            self.assertIn(NEXT_DAY_DE, html_de)
            self.assertIn(NEXT_DAY_DESC_DE, html_de)

        def test_real_03_pickup_subscription_renewal_button_vat_pending_and_manual_note(self):
            p_main = self._make_partner(street="Davisstraat 38-1", zip="1057TL", city="Amsterdam")
            p_pick = self._make_partner(parent_id=p_main.id, type="delivery", street="Station 1", street2="300 PBA")
            p_be = self._make_partner(parent_id=p_main.id, type="delivery", street="Meir 10", zip="2000", city="Antwerpen", country_id=self.be.id)
            p_inc = self._make_partner(parent_id=p_main.id, type="delivery", street="Kerkstraat 1", zip="", city="Amsterdam")

            sub_run = self._make_order(
                "QA-S8-SUB-RUN", p_main, partner_shipping=p_pick, is_sub=True,
                state="sale", sub_state="3_progress",
                shipper_code="DHLservicepunt",
                shipper_options='[{"ShipperCode":"DHLservicepunt","Code":"point","Value":"NL-99"}]',
                next_invoice_date=date(2027, 1, 15),
            )
            sub_pause = self._make_order(
                "QA-S8-SUB-PAUSE", p_main, partner_shipping=p_pick, is_sub=True,
                state="sale", sub_state="4_paused",
                shipper_code="PAK",
                next_invoice_date=date(2027, 2, 1),
            )

            # Switch OFF: Pickup Subscriptions list still viewable read-only
            self.cfg.write({"home_delivery_only": False})
            pu_subs = self.env["sale.order"]._monta_get_pickup_subscriptions()
            self.assertIn(sub_run, pu_subs)
            self.assertIn(sub_pause, pu_subs)

            # Renewal payload identical before/after switch ON (until button is used)
            pl_off = sub_run._prepare_monta_order_payload()
            self.cfg.write({"home_delivery_only": True})
            pl_on = sub_run._prepare_monta_order_payload()
            self.assertEqual(pl_off, pl_on)
            self.assertEqual(pl_on["ShipperCodes"], ["DHLservicepunt"])

            # Deliveries: one already sent (open), one unsent
            pk_sent = self._make_picking(sub_run, "QA-S8-SENT", partner=p_pick, monta_pushed=True, monta_push_state="sent", is_renewal=True)
            pk_unsent = self._make_picking(sub_run, "QA-S8-UNSENT", partner=p_pick, monta_pushed=False, monta_push_state=False, is_renewal=True)

            # Manual partner_shipping_id edit while shipper code stays -> 1 internal note, 0 emails
            mail_before = self.env["mail.mail"].sudo().search_count([])
            notes_before = len(sub_pause.message_ids)
            sub_pause.sudo().write({"partner_shipping_id": p_main.id})
            self.assertEqual(len(sub_pause.message_ids) - notes_before, 1)
            self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mail_before)

            # Button permissions & guards
            with self.assertRaises(AccessError):
                sub_run.with_user(self.salesperson)._monta_change_to_home_delivery(p_main)
            with self.assertRaises(UserError):
                sub_run.with_user(self.sales_manager)._monta_change_to_home_delivery(p_inc)
            with self.assertRaises(UserError) as ctx_vat:
                sub_run.with_user(self.sales_manager)._monta_change_to_home_delivery(p_be)
            self.assertIn("another country", str(ctx_vat.exception))

            # Pending delivery blocks change
            pk_unsent.sudo().write({"monta_push_state": "pending"})
            with self.assertRaises(UserError) as ctx_pend:
                sub_run.with_user(self.sales_manager)._monta_change_to_home_delivery(p_main)
            self.assertIn("being sent to Monta", str(ctx_pend.exception))
            pk_unsent.sudo().write({"monta_push_state": False})

            # Open send/cancel retry also blocks change
            retry = self.env["monta.confirmation.retry"].sudo().create({
                "picking_id": pk_unsent.id,
                "operation_type": "outbound_push",
                "state": "pending",
            })
            with self.assertRaises(UserError) as ctx_retry:
                sub_run.with_user(self.sales_manager)._monta_change_to_home_delivery(p_main)
            self.assertIn("being sent to Monta", str(ctx_retry.exception))
            retry.sudo().write({"state": "resolved"})

            # Successful change to home delivery preserves financials, leaves sent delivery untouched
            orig_total = sub_run.amount_total
            orig_fp = sub_run.fiscal_position_id
            orig_pl = sub_run.pricelist_id
            orig_next = getattr(sub_run, "next_invoice_date", False)
            orig_taxes = sub_run.order_line[0].tax_id.ids
            calls_before = len(self.http_calls)
            mail_before = self.env["mail.mail"].sudo().search_count([])
            notes_before = len(sub_run.message_ids)

            sub_run.with_user(self.sales_manager)._monta_change_to_home_delivery(p_main)

            self.assertEqual(sub_run.partner_shipping_id, p_main)
            self.assertFalse(sub_run.monta_shipper_code)
            self.assertFalse(sub_run.monta_shipper_options)
            self.assertAlmostEqual(sub_run.amount_total, orig_total, places=2)
            self.assertEqual(sub_run.fiscal_position_id, orig_fp)
            self.assertEqual(sub_run.pricelist_id, orig_pl)
            if "next_invoice_date" in sub_run._fields:
                self.assertEqual(sub_run.next_invoice_date, orig_next)
            self.assertEqual(sub_run.order_line[0].tax_id.ids, orig_taxes)
            self.assertEqual(pk_sent.partner_id, p_pick, "Already-sent delivery MUST stay untouched")
            self.assertEqual(pk_unsent.partner_id, p_main, "Unsent delivery updated")
            self.assertEqual(len(self.http_calls), calls_before)
            self.assertEqual(self.env["mail.mail"].sudo().search_count([]), mail_before)
            self.assertEqual(len(sub_run.message_ids) - notes_before, 1)

            # After clearing shipper code, Step 7 address split & pre-push validation run!
            missing_ok, _warns_ok = sub_run._monta_check_address_before_push(cfg=self.cfg)
            self.assertEqual(missing_ok, [])
            pl_home = sub_run._prepare_monta_order_payload()
            self.assertNotIn("ShipperCodes", pl_home)
            self.assertEqual(pl_home["ConsumerDetails"]["DeliveryAddress"]["Street"], "Davisstraat")
            self.assertEqual(pl_home["ConsumerDetails"]["DeliveryAddress"]["HouseNumber"], "38")
            self.assertEqual(pl_home["ConsumerDetails"]["DeliveryAddress"]["HouseNumberAddition"], "1")

        def test_real_04_change_to_home_delivery_log_note_html_and_escaping(self):
            self.cfg.write({"home_delivery_only": True})
            p_xss = self._make_partner(
                name="<b>Test</b>",
                street="Kerkstraat 12",
                zip="1015CR",
                city="Amsterdam",
            )
            p_pick = self._make_partner(
                name="<b>Test</b>",
                parent_id=p_xss.id,
                type="delivery",
                street="Station 1",
                zip="1012AB",
                city="Amsterdam",
            )
            so = self._make_order(
                "QA-S8-LOG-HTML",
                p_xss,
                partner_shipping=p_pick,
                is_sub=False,
                state="sale",
                shipper_code="DHLservicepunt",
                shipper_options='[{"Code":"x"}]',
            )
            msgs_before = so.message_ids
            so.with_user(self.sales_manager)._monta_change_to_home_delivery(p_xss)
            new_msgs = so.message_ids - msgs_before
            self.assertEqual(len(new_msgs), 1)
            body = str(new_msgs[0].body or "")
            self.assertIn("<br", body, "Log note must contain real <br> HTML tag")
            self.assertNotIn("&lt;br", body, "Log note must NOT escape <br> tag as text")
            self.assertIn("&lt;b&gt;Test&lt;/b&gt;", body, "Customer name HTML must be escaped")
            self.assertNotIn("<b>Test</b>", body, "Raw customer HTML tag must NOT appear unescaped")

    @tagged("post_install", "-at_install", "monta_step8")
    class TestStep8RemovedRoutesHttpOdoo(HttpCase):
        def test_real_http_01_removed_pickup_routes_return_404(self):
            for path in ("/shop/monta/get_pickup_points", "/shop/monta/select_pickup_point"):
                res = self.url_open(
                    path,
                    data='{"jsonrpc":"2.0","method":"call","params":{},"id":1}',
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(res.status_code, 404, f"Expected 404 for removed route {path}")
