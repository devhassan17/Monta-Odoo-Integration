# -*- coding: utf-8 -*-
"""
Step 6 (Issue 7) Comprehensive Verification Suite — Returned Parcels
====================================================================

Tests BOTH:
  1. Simulated local unit tests (`python3 -m unittest tests/test_step6_returned_parcels.py`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step6`)

Covers every Step 6 requirement and all 6 review corrections:
  - Correction 2: Ticket created ONLY at the transition into 'returned'
    (prev_group != 'returned'). Already-'returned' deliveries while switch was
    OFF never get a ticket later (even if open and re-synced).
  - Correction 3: Real Dutch Monta texts translated into simple English + next
    step in title & text while keeping the Dutch text; unknown text shown as-is:
      * "Levering mislukt, komt retour, geweigerd"
      * "Levering mislukt, komt retour, verhuisd"
      * "Levering mislukt, komt retour, onbekend of incorrect adres"
  - Correction 4: Open customer tickets found by partner, email, AND whole-word
    order number in subject (C7601 matches C7601, NEVER C76012); read-only.
  - Correction 5: Bulk "Mark Old Returns as Handled" and multi-select
    "Mark Selected as Handled" save who/when with ZERO chatter notes on
    deliveries, and write ONE line in monta.sale.log with the count.
  - Correction 6: When ticket creation fails (exception or no team/Helpdesk),
    sends ONE internal alert, shows "ticket could not be made" on the list, and
    the manual "Make ticket" button works (also for old returns).
  - NO OLD RETURNS: start date set on switch ON; already returned at FIRST check
    and sent before start date -> list only, 0 tickets; >30 days -> 0 tickets.
  - All 3 paths (Order sync, Delivery sync, Clean-up button) + concurrency ->
    at most 1 return ticket per parcel.
  - Existing Step 5 ticket (open per-delivery, open shared SKU, closed) -> always
    creates a NEW return ticket referencing the Step 5 ticket.
  - Paid status uses the invoice of THIS delivery (renewal / first sub / normal),
    never blindly the newest invoice.
  - Returned -> Delivered flip posts 1 note + activity on return ticket without
    closing it, marks Later Delivered, no duplicate notes.
  - No stock change, no refund, no new delivery; Step 1 closing of open delivery
    with status 'returned' still works identically.
"""
import importlib
import json
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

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
    _odoo_exc = sys.modules["odoo.exceptions"]
    SimAccessError = _odoo_exc.AccessError
    SimUserError = _odoo_exc.UserError

    RealStockPicking = importlib.import_module("monta_pkg.models.stock_picking").StockPicking
    RealConfig = importlib.import_module("monta_pkg.models.monta_config").MontaConfig
    RealStatusSyncSO = importlib.import_module("monta_pkg.models.monta_status_sync").SaleOrder
    RealStatusSyncPicking = importlib.import_module("monta_pkg.models.monta_status_sync").StockPicking
    MontaStatusResolver = importlib.import_module("monta_pkg.services.monta_status_resolver").MontaStatusResolver

    class _SimCountry(_SimRecordSet):
        _name = "res.country"
        _fields = {"name": True, "code": True}

    class _SimPaymentTx(_SimRecordSet):
        _name = "payment.transaction"
        _fields = {"state": True, "provider_reference": True, "reference": True}

    class _Step6User(_s5._SimUser):
        _fields = dict(_s5._SimUser._fields, **{"is_admin": True})

        def _defaults(self):
            d = super()._defaults()
            d["is_admin"] = False
            return d

        def has_group(self, xmlid):
            if xmlid == "base.group_system":
                return bool(self._raw().get("is_admin")) and not bool(self.share)
            if xmlid == "base.group_user":
                return not bool(self.share)
            return not bool(self.share)

    class _Step6Config(_s5._Step5Config):
        _fields = dict(_s5._Step5Config._fields, **{
            "enable_returned_parcel_tickets": True,
            "returned_parcel_tickets_since": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "enable_returned_parcel_tickets": False,
                "returned_parcel_tickets_since": False,
            })
            return d

        def write(self, vals):
            now = None
            if vals.get("enable_returned_parcel_tickets") and "returned_parcel_tickets_since" not in vals:
                now = now or sys.modules["odoo.fields"].Datetime.now()
                for rec in self:
                    if not rec.returned_parcel_tickets_since:
                        super().write({"returned_parcel_tickets_since": now})
            return super().write(vals)

        action_mark_old_returns_handled = RealConfig.action_mark_old_returns_handled

    class _Step6Partner(_s5._Step5Partner):
        _fields = dict(_s5._Step5Partner._fields, **{"street2": True, "country_id": True})

        @property
        def country_id(self):
            cid = self._raw().get("country_id")
            return self.env["res.country"].browse(cid) if cid else self.env["res.country"].browse()

    class _Step6MoveLine(_s2._SimAccountMoveLine):
        _fields = dict(_s2._SimAccountMoveLine._fields, **{"sale_line_ids": True})

    class _Step6Move(_s2._SimAccountMove):
        _fields = dict(_s2._SimAccountMove._fields, **{
            "payment_state": True,
            "amount_total": True,
            "amount_residual": True,
            "reversal_move_ids": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "payment_state": "not_paid",
                "amount_total": 25.0,
                "amount_residual": 25.0,
                "reversal_move_ids": [],
            })
            return d

        @property
        def reversal_move_ids(self):
            return self.env["account.move"].browse(self._raw().get("reversal_move_ids") or [])

    class _Step6SaleOrderLine(_s2._SimSaleOrderLine):
        _fields = dict(_s2._SimSaleOrderLine._fields, **{"invoice_lines": True})

        @property
        def invoice_lines(self):
            lines = []
            for ml in self.env["account.move.line"].search([]):
                sl_ids = ml._raw().get("sale_line_ids") or []
                if self.id in sl_ids:
                    lines.append(ml.id)
            return self.env["account.move.line"].browse(lines)

    class _Step6StockMove(_s2._SimStockMove):
        _fields = dict(_s2._SimStockMove._fields, **{"sale_line_id": True})

        @property
        def sale_line_id(self):
            sid = self._raw().get("sale_line_id")
            return self.env["sale.order.line"].browse(sid) if sid else self.env["sale.order.line"].browse()

    class _Step6SaleOrder(_s5._Step5SaleOrder):
        _fields = dict(_s5._Step5SaleOrder._fields, **{
            "partner_shipping_id": True,
            "partner_invoice_id": True,
            "monta_status": True,
            "monta_status_group": True,
            "monta_status_code": True,
            "monta_status_source": True,
            "monta_track_trace": True,
            "monta_last_sync": True,
            "monta_last_status_check": True,
            "monta_not_found": True,
            "monta_last_not_found_log_at": True,
            "monta_ship_without_mollie": True,
            "transaction_ids": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "partner_shipping_id": False,
                "partner_invoice_id": False,
                "monta_status": False,
                "monta_status_group": False,
                "monta_last_status_check": False,
                "monta_not_found": False,
                "monta_ship_without_mollie": False,
                "transaction_ids": [],
            })
            return d

        @property
        def partner_shipping_id(self):
            pid = self._raw().get("partner_shipping_id")
            return self.env["res.partner"].browse(pid) if pid else self.partner_id

        @property
        def partner_invoice_id(self):
            pid = self._raw().get("partner_invoice_id")
            return self.env["res.partner"].browse(pid) if pid else self.partner_id

        @property
        def transaction_ids(self):
            return self.env["payment.transaction"].browse(self._raw().get("transaction_ids") or [])

        _monta_in_test_mode = RealStatusSyncSO._monta_in_test_mode
        _monta_commit_cursor = RealStatusSyncSO._monta_commit_cursor
        _monta_maybe_commit = RealStatusSyncSO._monta_maybe_commit
        _monta_backfill_status_groups = RealStatusSyncSO._monta_backfill_status_groups
        _monta_get_base_pickings = RealStatusSyncSO._monta_get_base_pickings
        _monta_candidate_reference = RealStatusSyncSO._monta_candidate_reference
        _monta_select_sale_orders_for_status_sync = RealStatusSyncSO._monta_select_sale_orders_for_status_sync
        _monta_stamp_so_check_time = RealStatusSyncSO._monta_stamp_so_check_time
        _monta_sync_batch = RealStatusSyncSO._monta_sync_batch
        action_monta_sync_status = RealStatusSyncSO.action_monta_sync_status
        action_monta_cleanup_old_statuses = RealStatusSyncSO.action_monta_cleanup_old_statuses

    class _Step6Picking(_s5._Step5Picking):
        _fields = dict(_s5._Step5Picking._fields, **{
            "monta_status_code": True,
            "monta_track_trace": True,
            "monta_delivery_date": True,
            "monta_last_status_check": True,
            "monta_not_found": True,
            "monta_last_not_found_log_at": True,
            "monta_shipped_at": True,
            "date_done": True,
            "monta_mollie_payment_id": True,
            "monta_returned_at": True,
            "monta_return_ticket_id": True,
            "monta_return_ticket_ref": True,
            "monta_return_ticket_error": True,
            "monta_return_notified": True,
            "monta_return_handled": True,
            "monta_return_handled_by": True,
            "monta_return_handled_at": True,
            "monta_return_reopened_delivered": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "monta_status_code": False,
                "monta_track_trace": False,
                "monta_delivery_date": False,
                "monta_last_status_check": False,
                "monta_not_found": False,
                "monta_last_not_found_log_at": False,
                "monta_shipped_at": False,
                "date_done": False,
                "monta_mollie_payment_id": False,
                "monta_returned_at": False,
                "monta_return_ticket_id": 0,
                "monta_return_ticket_ref": False,
                "monta_return_ticket_error": False,
                "monta_return_notified": False,
                "monta_return_handled": False,
                "monta_return_handled_by": False,
                "monta_return_handled_at": False,
                "monta_return_reopened_delivered": False,
            })
            return d

        @property
        def monta_return_handled_by(self):
            uid = self._raw().get("monta_return_handled_by")
            return self.env["res.users"].browse(uid) if uid else self.env["res.users"].browse()

        def mapped(self, name):
            if name == "sale_id":
                so_ids = []
                for p in self:
                    so = p.sale_id
                    if so and so.id and so.id not in so_ids:
                        so_ids.append(so.id)
                return self.env["sale.order"].browse(so_ids)
            return super().mapped(name)

        def write(self, vals):
            if "monta_return_handled" in vals:
                if not self._monta_user_can_handle_returns():
                    raise SimAccessError("Only internal users can mark returned parcels as handled.")
                vals = dict(vals)
                if vals.get("monta_return_handled"):
                    if "monta_return_handled_by" not in vals:
                        vals["monta_return_handled_by"] = self.env.user.id if getattr(self.env, "user", False) else False
                    if "monta_return_handled_at" not in vals:
                        vals["monta_return_handled_at"] = sys.modules["odoo.fields"].Datetime.now()
                else:
                    vals.setdefault("monta_return_handled_by", False)
                    vals.setdefault("monta_return_handled_at", False)
            return super().write(vals)

        def _monta_validate_on_shipped_confirmation(self, webshop_order_id=None, meta=None):
            self.ensure_one()
            if self.state in ("done", "cancel"):
                return True
            if self.env.registry.block_close_low_stock:
                return False
            self.write({"state": "done", "date_done": sys.modules["odoo.fields"].Datetime.now()})
            return True

        _monta_user_can_handle_returns = RealStockPicking._monta_user_can_handle_returns
        _monta_translate_return_reason = RealStockPicking._monta_translate_return_reason
        _monta_get_parcel_sent_at = RealStockPicking._monta_get_parcel_sent_at
        _monta_get_delivery_address_text = RealStockPicking._monta_get_delivery_address_text
        _monta_format_invoice_payment_state = RealStockPicking._monta_format_invoice_payment_state
        _monta_is_subscription_order = RealStockPicking._monta_is_subscription_order
        _monta_get_delivery_payment_summary = RealStockPicking._monta_get_delivery_payment_summary
        _monta_find_customer_open_tickets = RealStockPicking._monta_find_customer_open_tickets
        _monta_get_step5_ticket_context = RealStockPicking._monta_get_step5_ticket_context
        _monta_build_and_create_return_ticket = RealStockPicking._monta_build_and_create_return_ticket
        _monta_handle_returned_parcel = RealStockPicking._monta_handle_returned_parcel
        _monta_handle_return_reopened_delivered = RealStockPicking._monta_handle_return_reopened_delivered
        _monta_handle_status_group_change = RealStockPicking._monta_handle_status_group_change
        _monta_post_internal_note = RealStockPicking._monta_post_internal_note
        action_open_monta_return_ticket = RealStockPicking.action_open_monta_return_ticket
        action_monta_create_return_ticket = RealStockPicking.action_monta_create_return_ticket
        action_monta_mark_return_handled = RealStockPicking.action_monta_mark_return_handled
        action_monta_unmark_return_handled = RealStockPicking.action_monta_unmark_return_handled
        _monta_mark_old_returns_handled = RealStockPicking._monta_mark_old_returns_handled
        action_open_returned_parcels = RealStockPicking.action_open_returned_parcels

        _monta_base_picking_sync_domain = RealStatusSyncPicking._monta_base_picking_sync_domain
        _monta_select_pickings_for_status_sync = RealStatusSyncPicking._monta_select_pickings_for_status_sync
        _monta_stamp_picking_check_time = RealStatusSyncPicking._monta_stamp_picking_check_time
        _monta_sync_batch = RealStatusSyncPicking._monta_sync_batch
        action_monta_sync_status = RealStatusSyncPicking.action_monta_sync_status

    class _Step6Env(_s5._Step5Env):
        def __init__(self, db, registry, cursor=None, context=None, user_id=None, superuser=True):
            super().__init__(db, registry, cursor=cursor, context=context)
            self._user_id = user_id
            self._superuser = superuser
            self._models["res.country"] = _SimCountry(self)
            self._models["payment.transaction"] = _SimPaymentTx(self)
            self._models["res.users"] = _Step6User(self)
            self._models["monta.config"] = _Step6Config(self)
            self._models["res.partner"] = _Step6Partner(self)
            self._models["account.move.line"] = _Step6MoveLine(self)
            self._models["account.move"] = _Step6Move(self)
            self._models["sale.order.line"] = _Step6SaleOrderLine(self)
            self._models["stock.move"] = _Step6StockMove(self)
            self._models["sale.order"] = _Step6SaleOrder(self)
            self._models["stock.picking"] = _Step6Picking(self)

        @property
        def user(self):
            if self._user_id:
                return self["res.users"].browse(self._user_id)
            return self["res.users"].search([], limit=1)

        def is_superuser(self):
            return bool(self._superuser)

        def ref(self, xmlid, raise_if_not_found=True):
            return False

    class _Step6Cursor(_s5._Step5Cursor):
        def _make_env(self, ctx=None):
            return _Step6Env(self._db, self._registry, cursor=self, context=ctx or {})

    class _Step6Registry(_s5._Step5Registry):
        def __init__(self, db, helpdesk_installed=True):
            super().__init__(db, helpdesk_installed=helpdesk_installed)
            self.block_close_low_stock = False
            self.resolver_responses = {}

        def cursor(self):
            return _Step6Cursor(self._db, self)

    _orig_wc6 = _SimRecordSet.with_context

    def _step6_with_context(self, *args, **kwargs):
        if isinstance(self.env, _Step6Env):
            ctx = dict(self.env.context)
            if args and isinstance(args[0], dict):
                ctx.update(args[0])
            ctx.update(kwargs)
            new_env = _Step6Env(
                self.env._db,
                self.env.registry,
                cursor=self.env.cr,
                context=ctx,
                user_id=self.env._user_id,
                superuser=self.env._superuser,
            )
            return self.__class__(new_env, list(self._ids))
        return _orig_wc6(self, *args, **kwargs)

    class TestStep6ReturnedParcelsUnit(unittest.TestCase):
        """Local simulated tests covering all Step 6 requirements and Corrections 2-6."""

        def setUp(self):
            self._p_wc = patch.object(_SimRecordSet, "with_context", _step6_with_context)
            self._p_wc.start()
            self.addCleanup(self._p_wc.stop)

            self._init_env(helpdesk_installed=True)

            # Patch MontaStatusResolver.__init__ and resolve() so zero real HTTP calls occur
            def _fake_resolver_init(rself, env, company=None):
                rself.env = env
                rself.company = company
                rself.wait_on_rate_limit = False

            def _fake_resolver_resolve(rself, ref):
                resp = self.reg.resolver_responses.get(ref)
                if callable(resp):
                    return resp(ref)
                if resp is None:
                    return None, {"not_found": True, "reason": "Not found"}
                return resp

            p1 = patch.object(MontaStatusResolver, "__init__", _fake_resolver_init)
            p2 = patch.object(MontaStatusResolver, "resolve", _fake_resolver_resolve)
            p1.start()
            p2.start()
            self.addCleanup(p1.stop)
            self.addCleanup(p2.stop)

        def _init_env(self, helpdesk_installed=True):
            self.db = _SimDB()
            self.reg = _Step6Registry(self.db, helpdesk_installed=helpdesk_installed)
            self.cr = self.reg.cursor()
            self.env = _Step6Env(self.db, self.reg, cursor=self.cr)

            self.nl = self.env["res.country"].create({"name": "Netherlands", "code": "NL"})
            self.comp_nl = self.env["res.company"].create({"name": "Moyee NL"})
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
                "company_id": self.comp_nl.id,
                "default_location_src_id": self.src_loc.id,
                "default_location_dest_id": self.dst_loc.id,
            })
            self.wh = self.env["stock.warehouse"].create({
                "name": "Monta WH",
                "company_id": self.comp_nl.id,
                "out_type_id": self.out_type.id,
                "lot_stock_id": self.src_loc.id,
            })

            self.admin_user = self.env["res.users"].create({
                "name": "Monta Admin",
                "login": "monta_admin",
                "email": "admin@moyeecoffee.com",
                "active": True,
                "share": False,
                "is_admin": True,
            })
            self.agent_user = self.env["res.users"].create({
                "name": "Support Agent",
                "login": "support_agent",
                "email": "agent@moyeecoffee.com",
                "active": True,
                "share": False,
                "is_admin": False,
            })
            self.portal_user = self.env["res.users"].create({
                "name": "Portal Customer",
                "login": "portal_cust",
                "email": "portal@customer.nl",
                "active": True,
                "share": True,
                "is_admin": False,
            })
            self.env._user_id = self.admin_user.id

            self.team_nl = None
            self.stage_new = None
            self.stage_closed = None
            if helpdesk_installed:
                self.stage_tmpl = self.env["mail.template"].create({
                    "name": "Helpdesk: Auto Reply",
                    "email_to": "{{ object.partner_email }}",
                })
                self.stage_new = self.env["helpdesk.stage"].create({
                    "name": "New",
                    "sequence": 1,
                    "fold": False,
                    "template_id": self.stage_tmpl.id,
                })
                self.stage_closed = self.env["helpdesk.stage"].create({
                    "name": "Closed (No Type Rule)",
                    "sequence": 3,
                    "fold": True,
                })
                self.team_nl = self.env["helpdesk.team"].create({
                    "name": "Customer Care",
                    "company_id": self.comp_nl.id,
                    "stage_ids": [self.stage_new.id, self.stage_closed.id],
                })

            self.cfg = self.env["monta.config"].create({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "u",
                "password": "p",
                "enable_error_classification_and_tickets": False,
                "enable_returned_parcel_tickets": False,
                "support_ticket_team_ref": str(self.team_nl.id) if self.team_nl else False,
                "allowed_company_ids": [self.comp_nl.id],
                "alert_user_ids": [self.agent_user.id],
            })

        def _env_as(self, user, superuser=False):
            return _Step6Env(self.db, self.reg, cursor=self.cr, user_id=user.id, superuser=superuser)

        def _make_delivery(
            self,
            name="C7601",
            wid=None,
            is_sub=False,
            is_renewal=False,
            state="done",
            sent_at=None,
            partner_name="Jan Jansen",
            partner_email="jan@customer.nl",
            street="Keizersgracht 12",
            zip_code="1015CR",
            city="Amsterdam",
            invoice=None,
            status_group=False,
            last_check=False,
        ):
            partner = self.env["res.partner"].create({
                "name": partner_name,
                "street": street,
                "zip": zip_code,
                "city": city,
                "country_id": self.nl.id,
                "email": partner_email,
                "phone": "0612345678",
            })
            so = self.env["sale.order"].create({
                "name": name,
                "state": "sale",
                "company_id": self.comp_nl.id,
                "partner_id": partner.id,
                "partner_shipping_id": partner.id,
                "partner_invoice_id": partner.id,
                "warehouse_id": self.wh.id,
                "is_subscription": is_sub,
            })
            sol = self.env["sale.order.line"].create({
                "order_id": so.id,
                "product_id": self.coffee.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
            })
            origin = f"{name} (Subscription Renewal - {invoice.name})" if (is_renewal and invoice) else (
                f"{name} (Subscription Renewal - INV/TEST)" if is_renewal else name
            )
            p = self.env["stock.picking"].create({
                "sale_id": so.id,
                "partner_id": partner.id,
                "company_id": self.comp_nl.id,
                "picking_type_id": self.out_type.id,
                "picking_type_code": "outgoing",
                "origin": origin,
                "state": state,
                "monta_pushed": True,
                "monta_webshop_order_id": wid or (f"{name}-20261201" if is_renewal else name),
                "monta_last_push": sent_at or sys.modules["odoo.fields"].Datetime.now(),
                "monta_renewal_invoice_id": invoice.id if invoice else False,
                "monta_status_group": status_group,
                "monta_last_status_check": last_check,
            })
            self.env["stock.move"].create({
                "picking_id": p.id,
                "product_id": self.coffee.id,
                "product_uom_qty": 1.0,
                "sale_line_id": sol.id,
            })
            return so, sol, p

        def _make_retour_response(self, raw_status, wid, tt="https://track.postnl.nl/12345", addr=None):
            order_obj = {"WebshopOrderId": wid, "DeliveryStatusDescription": raw_status}
            if addr:
                order_obj["ConsumerDetails"] = {"DeliveryAddress": addr}
            return (
                raw_status,
                {
                    "source": "orders",
                    "status_code": 99,
                    "track_trace": tt,
                    "delivery_date": False,
                    "delivery_message": raw_status,
                    "monta_order_ref": wid,
                    "monta_raw_status": raw_status,
                    "header_blocked": False,
                    "header_backorder": False,
                    "shipped_dt": "2026-12-20T10:00:00",
                    "status_raw": json.dumps({"order": order_obj}),
                },
            )

        # ------------------------------------------------------------------
        # 1. Switch default OFF + Correction 2 (ONLY AT THE CHANGE) + Step 5 OFF
        # ------------------------------------------------------------------
        def test_01_switch_default_off_and_correction2_only_at_change(self):
            f_def = RealConfig.enable_returned_parcel_tickets
            default_val = getattr(f_def, "default", getattr(f_def, "kwargs", {}).get("default", None))
            self.assertIs(default_val, False, "Step 6 switch MUST default to False")

            # Open delivery becomes 'returned' while Step 6 switch is OFF (and stays open due to low stock)
            self.reg.block_close_low_stock = True
            _so1, _sol1, p1 = self._make_delivery(
                "C7601", state="assigned", status_group="in_transit",
                last_check=datetime(2026, 12, 25, 10, 0, 0),
            )
            self.reg.resolver_responses["C7601"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C7601"
            )
            p1._monta_sync_batch()
            self.assertEqual(p1.monta_status_group, "returned")
            self.assertTrue(p1.monta_returned_at, "Parcel must be flagged for the Returned Parcels list")
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 0, "Switch OFF -> 0 tickets")

            # Correction 2: Turn Step 6 switch ON (while Step 5 stays OFF!).
            # Re-syncing the still-open already-'returned' delivery MUST NOT create a ticket!
            self.cfg.write({"enable_returned_parcel_tickets": True})
            self.assertTrue(self.cfg.returned_parcel_tickets_since, "Start date must auto-fill when switch turned ON")
            self.assertFalse(self.cfg.enable_error_classification_and_tickets, "Step 5 remains OFF")

            p1._monta_sync_batch()
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 0, "Already-'returned' delivery must NEVER get a ticket later")
            self.assertFalse(p1.monta_return_ticket_id)

            # A brand-new transition into 'returned' with Step 5 OFF + Step 6 ON DOES create 1 ticket!
            _so2, _sol2, p2 = self._make_delivery(
                "C7602", state="done", status_group="in_transit",
                last_check=datetime(2026, 12, 25, 10, 0, 0),
            )
            self.reg.resolver_responses["C7602"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C7602"
            )
            p2._monta_sync_batch()
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 1)
            self.assertTrue(p2.monta_return_ticket_id)

        # ------------------------------------------------------------------
        # 2. NO OLD RETURNS: first-check start-date cutoff & 30-day safety cap
        # ------------------------------------------------------------------
        def test_02_no_old_returns_first_check_cutoff_and_30d_cap(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            start_dt = now - timedelta(hours=1)
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": start_dt,
            })

            # Parcel A: sent 5 days ago (BEFORE start_dt), FIRST check -> already 'returned' -> 0 tickets!
            _so_a, _, p_a = self._make_delivery(
                "C-OLD-FIRST", sent_at=now - timedelta(days=5), status_group=False, last_check=False
            )
            # Parcel B: sent 45 days ago (>30d), even though NOT first check -> 0 tickets!
            _so_b, _, p_b = self._make_delivery(
                "C-OLD-45D", sent_at=now - timedelta(days=45), status_group="in_transit", last_check=now - timedelta(days=1)
            )
            # Parcel C: sent 5 days ago (BEFORE start_dt), previously checked as 'in_transit', NOW returned -> 1 ticket!
            _so_c, _, p_c = self._make_delivery(
                "C-TRANS-AFTER", sent_at=now - timedelta(days=5), status_group="in_transit", last_check=now - timedelta(hours=2)
            )
            # Parcel D: sent 10 minutes ago (AFTER start_dt), already returned at FIRST check -> 1 ticket!
            _so_d, _, p_d = self._make_delivery(
                "C-NEW-FIRST", sent_at=now - timedelta(minutes=10), status_group=False, last_check=False
            )

            for wid in ("C-OLD-FIRST", "C-OLD-45D", "C-TRANS-AFTER", "C-NEW-FIRST"):
                self.reg.resolver_responses[wid] = self._make_retour_response(
                    "Levering mislukt, komt retour, verhuisd", wid
                )

            (p_a + p_b + p_c + p_d)._monta_sync_batch()

            self.assertFalse(p_a.monta_return_ticket_id, "Old return at FIRST check before start date -> 0 tickets")
            self.assertTrue(p_a.monta_returned_at, "Old return still goes on the Returned Parcels list")
            self.assertFalse(p_b.monta_return_ticket_id, ">30 days old return -> 0 tickets")
            self.assertTrue(p_c.monta_return_ticket_id, "Transitioned to returned after go-live -> 1 ticket")
            self.assertTrue(p_d.monta_return_ticket_id, "Sent after start date -> 1 ticket")
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 2)

        # ------------------------------------------------------------------
        # 3. Correction 3: Real Dutch reasons in simple English + next step + unknown as-is
        # ------------------------------------------------------------------
        def test_03_correction3_reason_in_simple_words_real_dutch_texts(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(days=1),
            })

            cases = [
                (
                    "C-REFUSED",
                    "Levering mislukt, komt retour, geweigerd",
                    "Refused",
                    "Ask the customer if they still want the parcel.",
                ),
                (
                    "C-MOVED",
                    "Levering mislukt, komt retour, verhuisd",
                    "Customer moved",
                    "Ask for the new address.",
                ),
                (
                    "C-BADADDR",
                    "Levering mislukt, komt retour, onbekend of incorrect adres",
                    "Address unknown or wrong",
                    "Check the address with the customer.",
                ),
            ]
            for order_name, dutch_text, eng_reason, next_step in cases:
                with self.subTest(order=order_name):
                    _so, _, p = self._make_delivery(order_name, sent_at=now)
                    # Put a distinct address in Monta status_raw to prove we display the ACTUAL address used!
                    self.reg.resolver_responses[order_name] = self._make_retour_response(
                        dutch_text,
                        order_name,
                        tt=f"https://postnl.nl/track/{order_name}",
                        addr={
                            "FirstName": "Jan",
                            "LastName": "Jansen",
                            "Street": "Prinsengracht",
                            "HouseNumber": "99",
                            "HouseNumberAddition": "B",
                            "PostalCode": "1015DX",
                            "City": "Amsterdam",
                            "CountryCode": "NL",
                        },
                    )
                    p._monta_sync_batch()
                    t = self.env["helpdesk.ticket"].browse(p.monta_return_ticket_id)
                    self.assertTrue(t.exists())
                    self.assertIn(eng_reason, t.name)
                    self.assertIn(next_step, t.name)
                    self.assertIn(eng_reason, t.description)
                    self.assertIn(next_step, t.description)
                    self.assertIn(dutch_text, t.description)
                    self.assertIn("Prinsengracht 99 B", t.description)
                    self.assertIn(f"https://postnl.nl/track/{order_name}", t.description)

            # Unknown Dutch text -> shown as it is in title & body
            unk_text = "Retour afzender - niet afgehaald op pakketpunt"
            _so_u, _, p_u = self._make_delivery("C-UNK-RET", sent_at=now)
            self.reg.resolver_responses["C-UNK-RET"] = self._make_retour_response(unk_text, "C-UNK-RET")
            p_u._monta_sync_batch()
            t_u = self.env["helpdesk.ticket"].browse(p_u.monta_return_ticket_id)
            self.assertIn(unk_text, t_u.name)
            self.assertIn(unk_text, t_u.description)

        # ------------------------------------------------------------------
        # 4. All 3 sync paths (Order sync, Delivery sync, Clean-up) + concurrency
        # ------------------------------------------------------------------
        def test_04_all_three_paths_and_concurrent_sync_at_most_one_ticket(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(days=1),
            })

            # Path 1: Order sync -> 1 ticket; then Delivery sync on same picking -> STILL 1 ticket
            so1, _, p1 = self._make_delivery("C-PATH1", sent_at=now, state="assigned")
            self.reg.resolver_responses["C-PATH1"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-PATH1"
            )
            so1._monta_sync_batch()
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 1)
            t1_id = p1.monta_return_ticket_id
            self.assertTrue(t1_id)

            p1._monta_sync_batch()
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 1)
            self.assertEqual(p1.monta_return_ticket_id, t1_id)

            # Path 2: Delivery sync -> 1 ticket; re-sync -> STILL 1 ticket
            _so2, _, p2 = self._make_delivery("C-PATH2", wid="C-PATH2-20261220", is_sub=True, is_renewal=True, sent_at=now)
            self.reg.resolver_responses["C-PATH2-20261220"] = self._make_retour_response(
                "Levering mislukt, komt retour, verhuisd", "C-PATH2-20261220"
            )
            p2._monta_sync_batch()
            p2._monta_sync_batch()
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 2)

            # Path 3: Clean-up button -> old return gets 0, new return gets 1, second click -> still 1
            _so_old, _, p_old = self._make_delivery(
                "C-CLN-OLD", sent_at=now - timedelta(days=40), last_check=False
            )
            _so_new, _, p_new = self._make_delivery(
                "C-CLN-NEW", sent_at=now, last_check=False
            )
            self.reg.resolver_responses["C-CLN-OLD"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-CLN-OLD"
            )
            self.reg.resolver_responses["C-CLN-NEW"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-CLN-NEW"
            )
            self.env["sale.order"].action_monta_cleanup_old_statuses(batch_limit=50)
            self.assertFalse(p_old.monta_return_ticket_id)
            self.assertTrue(p_new.monta_return_ticket_id)
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 3)

            # Concurrency: if advisory lock is already held by another worker -> skips creating duplicate
            _so_c, _, p_c = self._make_delivery("C-CONC", sent_at=now)
            self.reg.resolver_responses["C-CONC"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-CONC"
            )
            with patch.object(_Step6Picking, "_monta_try_advisory_xact_lock", return_value=False):
                p_c._monta_handle_returned_parcel(was_first_check=False, raw_status="Levering mislukt, komt retour, geweigerd")
            self.assertFalse(p_c.monta_return_ticket_id)
            # When lock succeeds -> creates exactly 1
            p_c._monta_handle_returned_parcel(was_first_check=False, raw_status="Levering mislukt, komt retour, geweigerd")
            p_c._monta_handle_returned_parcel(was_first_check=False, raw_status="Levering mislukt, komt retour, geweigerd")
            self.assertTrue(p_c.monta_return_ticket_id)
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 4)

        # ------------------------------------------------------------------
        # 5. Step 5 existing ticket: open per-delivery, closed, and shared SKU
        # ------------------------------------------------------------------
        def test_05_step5_ticket_open_closed_and_shared_sku(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(days=1),
            })

            # (a) Open per-delivery Step 5 ticket -> NEW return ticket + 1 cross-ref note on open Step 5 ticket
            _so1, _, p1 = self._make_delivery("C-S5-OPEN", sent_at=now)
            t_s5_open = self.env["helpdesk.ticket"].create({
                "name": "Monta: C-S5-OPEN — Invalid postal code",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_new.id,
                "company_id": self.comp_nl.id,
            })
            p1.write({
                "monta_ticket_id": t_s5_open.id,
                "monta_ticket_ref": f"#{t_s5_open.id}",
                "monta_ticket_kind": "push_postcode",
            })
            self.reg.resolver_responses["C-S5-OPEN"] = self._make_retour_response(
                "Levering mislukt, komt retour, onbekend of incorrect adres", "C-S5-OPEN"
            )
            p1._monta_sync_batch()
            self.assertTrue(p1.monta_return_ticket_id)
            self.assertNotEqual(p1.monta_return_ticket_id, t_s5_open.id)
            self.assertEqual(p1.monta_ticket_id, t_s5_open.id, "Step 5 ticket link must stay intact")
            t_ret1 = self.env["helpdesk.ticket"].browse(p1.monta_return_ticket_id)
            self.assertIn(f"#{t_s5_open.id}", t_ret1.description)
            self.assertIn("still open", t_ret1.description)
            # Cross-reference note posted on open per-delivery Step 5 ticket, NOT closed
            self.assertEqual(len(t_s5_open._raw().get("_messages", [])), 1)
            self.assertIn(f"#{t_ret1.id}", t_s5_open._raw()["_messages"][0])
            self.assertFalse(t_s5_open.stage_id.fold)

            # (b) Closed Step 5 ticket -> NEW return ticket referencing closed ticket; closed ticket untouched!
            _so2, _, p2 = self._make_delivery("C-S5-CLOSED", sent_at=now)
            t_s5_closed = self.env["helpdesk.ticket"].create({
                "name": "Monta: C-S5-CLOSED — Invalid postal code",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_closed.id,
                "company_id": self.comp_nl.id,
            })
            p2.write({
                "monta_ticket_id": t_s5_closed.id,
                "monta_ticket_ref": f"#{t_s5_closed.id}",
                "monta_ticket_kind": "push_postcode",
            })
            self.reg.resolver_responses["C-S5-CLOSED"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-S5-CLOSED"
            )
            p2._monta_sync_batch()
            t_ret2 = self.env["helpdesk.ticket"].browse(p2.monta_return_ticket_id)
            self.assertNotEqual(t_ret2.id, t_s5_closed.id)
            self.assertIn(f"#{t_s5_closed.id}", t_ret2.description)
            self.assertIn("closed", t_ret2.description)
            self.assertEqual(len(t_s5_closed._raw().get("_messages", [])), 0, "Closed Step 5 ticket must NOT be touched")

            # (c) Shared open SKU ticket -> NEW return ticket; shared SKU ticket NOT polluted!
            _so3, _, p3 = self._make_delivery("C-S5-SKU", sent_at=now)
            t_s5_sku = self.env["helpdesk.ticket"].create({
                "name": "Monta: Unknown SKU BAD-SKU",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_new.id,
                "company_id": self.comp_nl.id,
            })
            p3.write({
                "monta_ticket_id": t_s5_sku.id,
                "monta_ticket_ref": f"#{t_s5_sku.id}",
                "monta_ticket_kind": "push_sku",
                "monta_ticket_sku": "BAD-SKU",
            })
            self.reg.resolver_responses["C-S5-SKU"] = self._make_retour_response(
                "Levering mislukt, komt retour, verhuisd", "C-S5-SKU"
            )
            p3._monta_sync_batch()
            self.assertNotEqual(p3.monta_return_ticket_id, t_s5_sku.id)
            self.assertEqual(len(t_s5_sku._raw().get("_messages", [])), 0, "Shared SKU ticket must NOT receive return note")

        # ------------------------------------------------------------------
        # 6. Paid or not: invoice of THIS delivery (never newest) + zero customer email
        # ------------------------------------------------------------------
        def test_06_paid_or_not_exact_invoice_and_zero_customer_email(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(days=1),
            })

            # (a) Renewal picking linked to INV-JAN (not_paid), while newer INV-FEB is paid!
            so_sub, sol_sub, p_first = self._make_delivery("C-SUB-PAY", is_sub=True, sent_at=now)
            inv_m1 = self.env["account.move"].create({
                "name": "INV/2026/0001",
                "move_type": "out_invoice",
                "state": "posted",
                "sale_order_id": so_sub.id,
                "invoice_origin": so_sub.name,
                "payment_state": "paid",
                "amount_total": 25.0,
                "amount_residual": 0.0,
                "create_date": now - timedelta(days=60),
            })
            inv_jan = self.env["account.move"].create({
                "name": "INV/2026/0002",
                "move_type": "out_invoice",
                "state": "posted",
                "sale_order_id": so_sub.id,
                "invoice_origin": so_sub.name,
                "payment_state": "not_paid",
                "amount_total": 25.0,
                "amount_residual": 25.0,
                "create_date": now - timedelta(days=30),
            })
            inv_feb = self.env["account.move"].create({
                "name": "INV/2026/0003",
                "move_type": "out_invoice",
                "state": "posted",
                "sale_order_id": so_sub.id,
                "invoice_origin": so_sub.name,
                "payment_state": "paid",
                "amount_total": 25.0,
                "amount_residual": 0.0,
                "create_date": now - timedelta(days=1),
            })
            p_ren = self.env["stock.picking"].create({
                "sale_id": so_sub.id,
                "partner_id": so_sub.partner_id.id,
                "company_id": self.comp_nl.id,
                "picking_type_id": self.out_type.id,
                "picking_type_code": "outgoing",
                "origin": f"{so_sub.name} (Subscription Renewal - {inv_jan.name})",
                "state": "done",
                "monta_pushed": True,
                "monta_webshop_order_id": "C-SUB-PAY-20261201",
                "monta_last_push": now,
                "monta_renewal_invoice_id": inv_jan.id,
                "monta_mollie_payment_id": "tr_mollie123",
            })
            self.reg.resolver_responses["C-SUB-PAY-20261201"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-SUB-PAY-20261201"
            )
            p_ren._monta_sync_batch()
            t_ren = self.env["helpdesk.ticket"].browse(p_ren.monta_return_ticket_id)
            self.assertIn("Not paid (INV/2026/0002", t_ren.description)
            self.assertNotIn("INV/2026/0003", t_ren.description, "Must NEVER use the newest invoice on a renewal")
            self.assertIn("tr_mollie123", t_ren.description)

            # (b) First delivery of subscription -> must use oldest invoice INV/2026/0001 (paid), not INV/2026/0003
            self.reg.resolver_responses["C-SUB-PAY"] = self._make_retour_response(
                "Levering mislukt, komt retour, verhuisd", "C-SUB-PAY"
            )
            p_first._monta_sync_batch()
            t_first = self.env["helpdesk.ticket"].browse(p_first.monta_return_ticket_id)
            self.assertIn("Paid (INV/2026/0001", t_first.description)
            self.assertNotIn("INV/2026/0003", t_first.description)

            # (c) Normal order -> uses move's sale_line_id linked invoice (partial)
            so_n, sol_n, p_n = self._make_delivery("C-NORM-PAY", is_sub=False, sent_at=now)
            inv_n = self.env["account.move"].create({
                "name": "INV/NORM/001",
                "move_type": "out_invoice",
                "state": "posted",
                "sale_order_id": so_n.id,
                "payment_state": "partial",
                "amount_total": 25.0,
                "amount_residual": 10.0,
            })
            self.env["account.move.line"].create({
                "move_id": inv_n.id,
                "product_id": self.coffee.id,
                "quantity": 1.0,
                "sale_line_ids": [sol_n.id],
            })
            self.reg.resolver_responses["C-NORM-PAY"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-NORM-PAY"
            )
            p_n._monta_sync_batch()
            t_n = self.env["helpdesk.ticket"].browse(p_n.monta_return_ticket_id)
            self.assertIn("Partially paid (INV/NORM/001, remaining 10.00 of 25.00", t_n.description)

            # Zero customer emails and zero followers across ALL created return tickets!
            self.assertEqual(len(self.env["mail.mail"].search([])), 0)
            for t in (t_ren, t_first, t_n):
                self.assertFalse(t.partner_id)
                self.assertFalse(t.partner_email)
                self.assertEqual(len(t.message_follower_ids), 0)

        # ------------------------------------------------------------------
        # 7. Correction 4: Customer open tickets by partner, email, AND whole-word order name
        # ------------------------------------------------------------------
        def test_07_correction4_customer_open_tickets_partner_email_and_whole_word_order(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(days=1),
            })

            so, _, p = self._make_delivery(
                "C7601", sent_at=now, partner_name="Klara Klant", partner_email="klara@coffee.nl"
            )
            # Ticket 1: open, same partner_id
            t1 = self.env["helpdesk.ticket"].create({
                "name": "Where is my coffee?",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_new.id,
                "company_id": self.comp_nl.id,
                "partner_id": so.partner_id.id,
            })
            # Ticket 2: open, no partner_id, matching partner_email (case-insensitive)
            t2 = self.env["helpdesk.ticket"].create({
                "name": "No delivery received",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_new.id,
                "company_id": self.comp_nl.id,
                "partner_email": "KLARA@coffee.nl",
            })
            # Ticket 3: open, different email/no partner, subject has whole-word "C7601"
            t3 = self.env["helpdesk.ticket"].create({
                "name": "Question about order C7601?",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_new.id,
                "company_id": self.comp_nl.id,
                "partner_email": "partner_spouse@other.nl",
            })
            # Ticket 4: open, subject has "C76012" -> MUST NOT MATCH C7601!
            t4_wrong_order = self.env["helpdesk.ticket"].create({
                "name": "Question about order C76012",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_new.id,
                "company_id": self.comp_nl.id,
                "partner_email": "other@other.nl",
            })
            # Ticket 5: closed ticket with C7601 -> MUST NOT MATCH!
            t5_closed = self.env["helpdesk.ticket"].create({
                "name": "Old closed ticket C7601",
                "team_id": self.team_nl.id,
                "stage_id": self.stage_closed.id,
                "company_id": self.comp_nl.id,
                "partner_id": so.partner_id.id,
            })

            self.reg.resolver_responses["C7601"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C7601"
            )
            p._monta_sync_batch()

            t_ret = self.env["helpdesk.ticket"].browse(p.monta_return_ticket_id)
            self.assertTrue(t_ret.exists())
            self.assertIn(f"#{t1.id}", t_ret.description)
            self.assertIn(f"#{t2.id}", t_ret.description)
            self.assertIn(f"#{t3.id}", t_ret.description)
            self.assertNotIn(f"#{t4_wrong_order.id}", t_ret.description, "C7601 MUST NOT match C76012")
            self.assertNotIn(f"#{t5_closed.id}", t_ret.description, "Closed customer ticket must not be listed")

            # Strict read-only: ZERO notes/changes on any of the existing customer tickets!
            for orig_t in (t1, t2, t3, t4_wrong_order, t5_closed):
                self.assertEqual(len(orig_t._raw().get("_messages", [])), 0)

        # ------------------------------------------------------------------
        # 8. Correction 5: List default filter, ACL, bulk handled WITHOUT chatter notes
        # ------------------------------------------------------------------
        def test_08_correction5_list_acl_and_bulk_handled_without_chatter_notes(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            start_dt = now - timedelta(days=2)
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": start_dt,
            })

            # Action has 'not_handled' as default filter
            act = self.env["stock.picking"].action_open_returned_parcels()
            self.assertEqual(act["context"].get("search_default_not_handled"), 1)

            # Create 3 returned parcels for multi-select test
            picks_sel = self.env["stock.picking"].browse()
            for i in range(1, 4):
                _s, _, p = self._make_delivery(
                    f"C-BULK-{i}", sent_at=now, status_group="returned"
                )
                picks_sel += p

            # Portal user CANNOT tick handled or run mark action
            portal_env = self._env_as(self.portal_user, superuser=False)
            with self.assertRaises(SimAccessError):
                portal_env["stock.picking"].browse(picks_sel[0].id).write({"monta_return_handled": True})
            with self.assertRaises(SimAccessError):
                portal_env["stock.picking"].browse(picks_sel.ids).action_monta_mark_return_handled()

            # Internal agent multi-selects 3 deliveries -> saves who/when, ZERO delivery notes, ONE Monta log line!
            agent_env = self._env_as(self.agent_user, superuser=False)
            logs_before = len(self.env["monta.sale.log"].search([("category", "=", "returned_parcels")]))
            agent_env["stock.picking"].browse(picks_sel.ids).action_monta_mark_return_handled()

            for p in picks_sel:
                self.assertTrue(p.monta_return_handled)
                self.assertEqual(p.monta_return_handled_by.id, self.agent_user.id)
                self.assertTrue(p.monta_return_handled_at)
                self.assertEqual(len(p._raw().get("_messages", [])), 0, "Bulk handled MUST NOT write notes on deliveries")

            logs_after = self.env["monta.sale.log"].search([("category", "=", "returned_parcels")])
            self.assertEqual(len(logs_after) - logs_before, 1, "Bulk handled must write ONE line in monta.sale.log")
            self.assertIn("(3)", logs_after[-1].name)

            # Admin "Mark Old Returns as Handled": marks old returns without ticket/error, skips new & failed!
            _so_o1, _, p_old1 = self._make_delivery("C-OLD-B1", sent_at=now - timedelta(days=10), status_group="returned")
            _so_o2, _, p_old2 = self._make_delivery("C-OLD-B2", sent_at=now - timedelta(days=20), status_group="returned")
            _so_nw, _, p_new_t = self._make_delivery("C-NEW-WT", sent_at=now, status_group="returned")
            p_new_t.write({"monta_return_ticket_id": 999})
            _so_fl, _, p_fail = self._make_delivery("C-FAIL-T", sent_at=now - timedelta(days=10), status_group="returned")
            p_fail.write({"monta_return_ticket_error": "ticket could not be made"})

            # Non-admin internal user CANNOT run admin bulk old-returns cleanup
            with self.assertRaises(SimAccessError):
                agent_env["stock.picking"]._monta_mark_old_returns_handled()

            logs_before2 = len(self.env["monta.sale.log"].search([("category", "=", "returned_parcels")]))
            admin_env = self._env_as(self.admin_user, superuser=False)
            admin_env["monta.config"].browse(self.cfg.id).action_mark_old_returns_handled()

            self.assertTrue(p_old1.monta_return_handled)
            self.assertTrue(p_old2.monta_return_handled)
            self.assertEqual(p_old1.monta_return_handled_by.id, self.admin_user.id)
            self.assertFalse(p_new_t.monta_return_handled, "New return with ticket must stay unhandled")
            self.assertFalse(p_fail.monta_return_handled, "Failed-ticket return must stay unhandled")
            self.assertEqual(len(p_old1._raw().get("_messages", [])), 0, "Old returns bulk MUST NOT write delivery notes")
            self.assertEqual(len(p_old2._raw().get("_messages", [])), 0)

            logs_after2 = self.env["monta.sale.log"].search([("category", "=", "returned_parcels")])
            self.assertEqual(len(logs_after2) - logs_before2, 1, "Must write ONE line in monta.sale.log")
            self.assertIn("(2)", logs_after2[-1].name)

        # ------------------------------------------------------------------
        # 9. Correction 6: Ticket fails -> alert + "ticket could not be made" + "Make ticket" button
        # ------------------------------------------------------------------
        def test_09_correction6_ticket_failure_alert_and_make_ticket_button(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(days=1),
            })

            # (a) Helpdesk.ticket.create raises exception -> ONE internal alert + reason "ticket could not be made"
            _so1, _, p1 = self._make_delivery("C-TFAIL-1", sent_at=now, state="assigned")
            self.reg.resolver_responses["C-TFAIL-1"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-TFAIL-1"
            )
            with patch.object(_s5._SimHelpdeskTicket, "create", side_effect=RuntimeError("Studio required field")):
                p1._monta_sync_batch()

            self.assertEqual(p1.monta_status_group, "returned")
            self.assertEqual(p1.state, "done", "Step 1 closing MUST STILL SUCCEED even when Helpdesk fails")
            self.assertFalse(p1.monta_return_ticket_id)
            self.assertEqual(p1.monta_return_ticket_error, "ticket could not be made")
            self.assertEqual(len(self.reg.alerts), 1, "Must send ONE internal alert on ticket failure")
            self.assertIn("ticket could not be made", self.reg.alerts[0]["body_text"])

            # (b) No team configured -> ONE internal alert + "ticket could not be made"
            self.cfg.write({"support_ticket_team_ref": False})
            _so2, _, p2 = self._make_delivery("C-NOTEAM", sent_at=now)
            self.reg.resolver_responses["C-NOTEAM"] = self._make_retour_response(
                "Levering mislukt, komt retour, verhuisd", "C-NOTEAM"
            )
            p2._monta_sync_batch()
            self.assertEqual(p2.monta_return_ticket_error, "ticket could not be made")
            self.assertEqual(len(self.reg.alerts), 2)

            # Fix team -> click "Make ticket" on p1 -> creates ticket & clears error!
            self.cfg.write({"support_ticket_team_ref": str(self.team_nl.id)})
            res = p1.action_monta_create_return_ticket()
            self.assertEqual(res["res_model"], "helpdesk.ticket")
            self.assertTrue(p1.monta_return_ticket_id)
            self.assertFalse(p1.monta_return_ticket_error, "Error must clear once ticket is made")
            t1 = self.env["helpdesk.ticket"].browse(p1.monta_return_ticket_id)
            self.assertIn("Refused", t1.name)

            # Clicking "Make ticket" twice refuses with UserError
            with self.assertRaises(SimUserError):
                p1.action_monta_create_return_ticket()

            # "Make ticket" also works for an OLD return that had no ticket!
            _so_old, _, p_old = self._make_delivery(
                "C-OLD-MANUAL", sent_at=now - timedelta(days=45), status_group="returned"
            )
            p_old.write({"monta_status": "Levering mislukt, komt retour, onbekend of incorrect adres"})
            res_old = p_old.action_monta_create_return_ticket()
            self.assertEqual(res_old["res_model"], "helpdesk.ticket")
            self.assertTrue(p_old.monta_return_ticket_id)
            t_old = self.env["helpdesk.ticket"].browse(p_old.monta_return_ticket_id)
            self.assertIn("Address unknown or wrong", t_old.name)

        # ------------------------------------------------------------------
        # 10. Returned -> Delivered flip + Step 1 close + ZERO stock/refund/new delivery
        # ------------------------------------------------------------------
        def test_10_returned_then_delivered_and_no_stock_refund_or_new_delivery(self):
            now = sys.modules["odoo.fields"].Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(days=1),
            })

            so, _, p = self._make_delivery("C-FLIP-1", sent_at=now, state="assigned")
            pickings_before = len(self.env["stock.picking"].search([]))
            moves_before = len(self.env["stock.move"].search([]))
            invoices_before = len(self.env["account.move"].search([]))

            self.reg.resolver_responses["C-FLIP-1"] = self._make_retour_response(
                "Levering mislukt, komt retour, geweigerd", "C-FLIP-1"
            )
            p._monta_sync_batch()

            # Step 1 closed the open delivery, Step 6 created 1 ticket, ZERO new pickings/moves/refunds
            self.assertEqual(p.state, "done")
            self.assertEqual(len(self.env["stock.picking"].search([])), pickings_before)
            self.assertEqual(len(self.env["stock.move"].search([])), moves_before)
            self.assertEqual(len(self.env["account.move"].search([])), invoices_before)

            t = self.env["helpdesk.ticket"].browse(p.monta_return_ticket_id)
            t.write({"user_id": self.agent_user.id})

            # Now Monta updates status to Delivered -> note + activity on ticket (NOT closed!), Later Delivered flag
            self.reg.resolver_responses["C-FLIP-1"] = self._make_retour_response(
                "Afgeleverd op huisadres", "C-FLIP-1"
            )
            p._monta_sync_batch()
            self.assertEqual(p.monta_status_group, "delivered")
            self.assertTrue(p.monta_return_reopened_delivered)
            self.assertFalse(p.monta_return_handled, "Must NOT auto-mark handled")
            self.assertFalse(t.stage_id.fold, "Return ticket MUST NOT be auto-closed")
            self.assertEqual(len(t._raw().get("_messages", [])), 1)
            self.assertIn("Delivered", t._raw()["_messages"][0])
            acts = self.env["mail.activity"].search([("res_model", "=", "helpdesk.ticket"), ("res_id", "=", t.id)])
            self.assertEqual(len(acts), 1)

            # Second sync with Delivered -> idempotent, NO duplicate note or activity!
            p._monta_sync_batch()
            self.assertEqual(len(t._raw().get("_messages", [])), 1)
            self.assertEqual(
                len(self.env["mail.activity"].search([("res_model", "=", "helpdesk.ticket"), ("res_id", "=", t.id)])),
                1,
            )


# ==============================================================================
# Real Odoo 18 TransactionCase Integration Tests
# ==============================================================================
if HAS_ODOO:
    from odoo import Command, fields as odoo_fields
    from odoo.exceptions import AccessError, UserError
    from odoo.tests.common import TransactionCase, tagged
    from ..services.monta_client import MontaClient
    from ..services.monta_status_resolver import MontaStatusResolver

    @tagged("post_install", "-at_install", "monta_step6")
    class TestStep6ReturnedParcelsOdoo(TransactionCase):
        """
        Real Odoo 18 integration tests for Step 6 (uses the corrected Step 5 setup:
        procurement.group with sale_id on delivery AND move, monta_skip_push=False,
        real helpdesk.ticket, and a folded stage without any Ticket Type rule).
        """

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.stock_loc = self.warehouse.lot_stock_id
            self.customer_loc = self.env.ref("stock.stock_location_customers")
            self.sale_journal = self.env["account.journal"].sudo().search(
                [("type", "=", "sale"), ("company_id", "=", self.company.id)], limit=1
            )
            self.partner = self.env["res.partner"].sudo().create({
                "name": "QA Step6 Customer",
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.env.ref("base.nl").id,
                "email": "qa.step6.customer@example.com",
                "phone": "0612345678",
            })
            self.agent_user = self.env["res.users"].sudo().create({
                "name": "QA Step6 Support Agent",
                "login": "qa_step6_agent",
                "email": "qa.step6.agent@moyeecoffee.com",
                "groups_id": [Command.set([self.env.ref("base.group_user").id])],
            })
            self.portal_user = self.env["res.users"].sudo().create({
                "name": "QA Step6 Portal User",
                "login": "qa_step6_portal",
                "email": "qa.step6.portal@example.com",
                "groups_id": [Command.set([self.env.ref("base.group_portal").id])],
            })

            vals_prod = {
                "name": "QA Step6 Coffee",
                "default_code": "QA-S6-COF",
                "list_price": 25.0,
            }
            if "is_storable" in self.env["product.product"]._fields:
                vals_prod.update({"type": "consu", "is_storable": True})
            else:
                vals_prod["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals_prod["recurring_invoice"] = True
            self.product = self.env["product.product"].sudo().create(vals_prod)

            vals_normal = {
                "name": "QA Step6 Coffee (One-Time)",
                "default_code": "QA-S6-COF-NORM",
                "list_price": 25.0,
            }
            if "is_storable" in self.env["product.product"]._fields:
                vals_normal.update({"type": "consu", "is_storable": True})
            else:
                vals_normal["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals_normal["recurring_invoice"] = False
            self.normal_product = self.env["product.product"].sudo().create(vals_normal)

            # Put plenty of stock on hand at self.stock_loc so Step 1 closing succeeds
            self.env["stock.quant"].sudo()._update_available_quantity(
                self.product, self.stock_loc, 100.0
            )
            self.env["stock.quant"].sudo()._update_available_quantity(
                self.normal_product, self.stock_loc, 100.0
            )

            self.sub_plan = False
            if "sale.subscription.plan" in self.env:
                self.sub_plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if not self.sub_plan:
                    self.sub_plan = self.env["sale.subscription.plan"].sudo().create({
                        "name": "QA Step6 Monthly Plan",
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
                "enable_error_classification_and_tickets": False,
                "enable_returned_parcel_tickets": False,
                "returned_parcel_tickets_since": False,
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.set([self.company.id])],
                "alert_user_ids": [Command.set([self.agent_user.id])],
                "warehouse_tz": "Europe/Amsterdam",
            })

            self.has_helpdesk = ("helpdesk.ticket" in self.env) and ("helpdesk.team" in self.env)
            self.hd_team = False
            self.hd_stage_new = False
            self.hd_stage_closed = False
            if self.has_helpdesk:
                ticket_model = self.env["ir.model"].sudo().search([("model", "=", "helpdesk.ticket")], limit=1)
                self.hd_template = self.env["mail.template"].sudo().create({
                    "name": "QA Step6 Auto Reply",
                    "model_id": ticket_model.id,
                    "subject": "Ticket Received: {{ object.name }}",
                    "email_to": "{{ object.partner_email or object.partner_id.email or '' }}",
                    "body_html": "<p>Auto reply.</p>",
                })
                team_vals = {"name": "QA Step6 Customer Care"}
                if "company_id" in self.env["helpdesk.team"]._fields:
                    team_vals["company_id"] = self.company.id
                self.hd_team = self.env["helpdesk.team"].sudo().create(team_vals)

                stage_model = self.env["helpdesk.stage"].sudo()
                s_new_vals = {"name": "QA Step6 New", "sequence": 1, "fold": False}
                if "team_ids" in stage_model._fields:
                    s_new_vals["team_ids"] = [Command.set([self.hd_team.id])]
                if "template_id" in stage_model._fields:
                    s_new_vals["template_id"] = self.hd_template.id
                self.hd_stage_new = stage_model.create(s_new_vals)

                # Folded stage WITHOUT any Ticket Type rule so closing never fails on staging
                s_closed_vals = {"name": "QA Step6 Closed", "sequence": 3, "fold": True}
                if "team_ids" in stage_model._fields:
                    s_closed_vals["team_ids"] = [Command.set([self.hd_team.id])]
                self.hd_stage_closed = stage_model.create(s_closed_vals)

                if "stage_ids" in self.hd_team._fields:
                    self.hd_team.write({
                        "stage_ids": [Command.set([self.hd_stage_new.id, self.hd_stage_closed.id])]
                    })
                self.cfg.write({"support_ticket_team_ref": str(self.hd_team.id)})

            self.resolver_map = {}

            def _fake_init(rself, env, company=None):
                rself.env = env
                rself.company = company or env.company
                rself.wait_on_rate_limit = False

            def _fake_resolve(rself, ref):
                if ref in self.resolver_map:
                    return self.resolver_map[ref]
                return None, {"not_found": True, "reason": "Not found"}

            p1 = patch.object(MontaStatusResolver, "__init__", _fake_init)
            p2 = patch.object(MontaStatusResolver, "resolve", _fake_resolve)
            p3 = patch.object(
                MontaClient,
                "request",
                autospec=True,
                side_effect=lambda client_self, order, method, path, payload=None, headers=None: (404, {}),
            )
            p1.start()
            p2.start()
            p3.start()
            self.addCleanup(p1.stop)
            self.addCleanup(p2.stop)
            self.addCleanup(p3.stop)

        def _make_sub_so_and_picking(self, name, wid=None, is_sub=True, sent_at=None, state_done=False):
            prod = self.product if is_sub else self.normal_product
            vals = {
                "name": name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod.id,
                    "product_uom_qty": 1.0,
                    "price_unit": 25.0,
                })],
            }
            if is_sub and self.sub_plan and "plan_id" in self.env["sale.order"]._fields:
                vals["plan_id"] = self.sub_plan.id
            so = self.env["sale.order"].sudo().create(vals)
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
            ref = wid or f"{name}-20270115"
            p = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "group_id": group.id,
                "origin": f"{so.name} (Subscription Renewal - INV/TEST)" if is_sub else so.name,
                "monta_pushed": True,
                "monta_webshop_order_id": ref,
                "monta_last_push": sent_at or odoo_fields.Datetime.now(),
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
            if state_done:
                for m in p.move_ids:
                    m.sudo().quantity = m.product_uom_qty
                p.sudo().with_context(skip_backorder=True, picking_label_report=False, monta_skip_push=True).button_validate()
            return so, p.with_context(monta_skip_push=False)

        def _retour_payload(self, raw_status, wid):
            return (
                raw_status,
                {
                    "source": "orders",
                    "status_code": 99,
                    "track_trace": f"https://postnl.nl/track/{wid}",
                    "delivery_date": False,
                    "delivery_message": raw_status,
                    "monta_order_ref": wid,
                    "monta_raw_status": raw_status,
                    "header_blocked": False,
                    "header_backorder": False,
                    "shipped_dt": "2026-12-20T10:00:00",
                    "status_raw": json.dumps({
                        "order": {
                            "WebshopOrderId": wid,
                            "DeliveryStatusDescription": raw_status,
                            "ConsumerDetails": {
                                "DeliveryAddress": {
                                    "FirstName": "QA",
                                    "LastName": "Customer",
                                    "Street": "Keizersgracht",
                                    "HouseNumber": "12",
                                    "PostalCode": "1015CR",
                                    "City": "Amsterdam",
                                    "CountryCode": "NL",
                                }
                            },
                        }
                    }),
                },
            )

        def test_real_01_dutch_reasons_correction2_customer_tickets_step5_and_zero_email(self):
            if not self.has_helpdesk:
                self.skipTest("Helpdesk module is not installed in this database.")

            now = odoo_fields.Datetime.now()
            mail_before = self.env["mail.mail"].sudo().search([
                ("email_to", "ilike", "qa.step6.customer@example.com")
            ])

            # Correction 2: Switch OFF -> parcel becomes returned -> 0 tickets; turn switch ON -> re-sync -> STILL 0 tickets
            _so_off, p_off = self._make_sub_so_and_picking("QA-S6-OFF", wid="QA-S6-OFF-20270115", sent_at=now, state_done=True)
            self.resolver_map["QA-S6-OFF-20270115"] = self._retour_payload(
                "Levering mislukt, komt retour, geweigerd", "QA-S6-OFF-20270115"
            )
            p_off._monta_sync_batch()
            self.assertEqual(p_off.monta_status_group, "returned")
            self.assertFalse(p_off.monta_return_ticket_id)

            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(hours=1),
            })
            p_off._monta_sync_batch()
            self.assertFalse(p_off.monta_return_ticket_id, "Already-'returned' delivery must never get a ticket later")

            # Correction 3: All 3 real Dutch texts + unknown text
            for code, dutch, eng, nxt in (
                ("QA-S6-R1", "Levering mislukt, komt retour, geweigerd", "Refused", "Ask the customer if they still want the parcel."),
                ("QA-S6-R2", "Levering mislukt, komt retour, verhuisd", "Customer moved", "Ask for the new address."),
                ("QA-S6-R3", "Levering mislukt, komt retour, onbekend of incorrect adres", "Address unknown or wrong", "Check the address with the customer."),
            ):
                _s, pk = self._make_sub_so_and_picking(code, wid=f"{code}-20270115", sent_at=now, state_done=True)
                self.resolver_map[f"{code}-20270115"] = self._retour_payload(dutch, f"{code}-20270115")
                pk._monta_sync_batch()
                self.assertTrue(pk.monta_return_ticket_id)
                t = self.env["helpdesk.ticket"].sudo().browse(pk.monta_return_ticket_id)
                self.assertIn(eng, t.name)
                self.assertIn(nxt, t.name)
                self.assertIn(dutch, t.description or "")
                self.assertFalse(t.partner_id)
                self.assertEqual(len(t.message_follower_ids), 0)

            # Correction 4: Open customer tickets by partner, email, and whole-word order number (QA7601 != QA76012)
            so_c, p_c = self._make_sub_so_and_picking("QA7601", wid="QA7601", is_sub=False, sent_at=now, state_done=True)
            Ticket = self.env["helpdesk.ticket"].sudo().with_context(
                mail_create_nosubscribe=True, tracking_disable=True, mail_notrack=True
            )
            t_open_match = Ticket.create({
                "name": "Missing parcel QA7601 please check",
                "team_id": self.hd_team.id,
                "stage_id": self.hd_stage_new.id,
                "company_id": self.company.id,
            })
            t_open_wrong = Ticket.create({
                "name": "Missing parcel QA76012 please check",
                "team_id": self.hd_team.id,
                "stage_id": self.hd_stage_new.id,
                "company_id": self.company.id,
            })
            # Also attach a CLOSED Step 5 ticket using our folded stage (no Ticket Type rule)
            t_s5_closed = Ticket.create({
                "name": "Monta: QA7601 — Old address error",
                "team_id": self.hd_team.id,
                "stage_id": self.hd_stage_new.id,
                "company_id": self.company.id,
            })
            t_s5_closed.write({"stage_id": self.hd_stage_closed.id})
            p_c.sudo().write({
                "monta_ticket_id": t_s5_closed.id,
                "monta_ticket_ref": p_c._monta_ticket_display_ref(t_s5_closed),
                "monta_ticket_kind": "push_postcode",
            })

            self.resolver_map["QA7601"] = self._retour_payload(
                "Levering mislukt, komt retour, geweigerd", "QA7601"
            )
            p_c._monta_sync_batch()
            t_ret = self.env["helpdesk.ticket"].sudo().browse(p_c.monta_return_ticket_id)
            self.assertTrue(t_ret.exists())
            self.assertNotEqual(t_ret.id, t_s5_closed.id)
            self.assertIn(p_c._monta_ticket_display_ref(t_open_match), t_ret.description or "")
            self.assertNotIn(p_c._monta_ticket_display_ref(t_open_wrong), t_ret.description or "")
            self.assertIn(p_c._monta_ticket_display_ref(t_s5_closed), t_ret.description or "")

            mail_after = self.env["mail.mail"].sudo().search([
                ("email_to", "ilike", "qa.step6.customer@example.com")
            ])
            self.assertEqual(len(mail_after - mail_before), 0, "ZERO emails may be sent to customer")

        def test_real_02_bulk_handled_ticket_failure_make_ticket_delivered_flip_and_step1_close(self):
            if not self.has_helpdesk:
                self.skipTest("Helpdesk module is not installed in this database.")

            now = odoo_fields.Datetime.now()
            self.cfg.write({
                "enable_returned_parcel_tickets": True,
                "returned_parcel_tickets_since": now - timedelta(hours=1),
            })

            # Step 1 closing an OPEN delivery with status 'returned' + ZERO new pickings/invoices
            so_open, p_open = self._make_sub_so_and_picking(
                "QA-S6-OPEN", wid="QA-S6-OPEN-20270115", sent_at=now, state_done=False
            )
            pick_count_before = self.env["stock.picking"].sudo().search_count([("sale_id", "=", so_open.id)])
            inv_count_before = self.env["account.move"].sudo().search_count([("invoice_origin", "=", so_open.name)])
            self.resolver_map["QA-S6-OPEN-20270115"] = self._retour_payload(
                "Levering mislukt, komt retour, geweigerd", "QA-S6-OPEN-20270115"
            )
            p_open._monta_sync_batch()
            self.assertEqual(p_open.state, "done", "Step 1 must still close open delivery when status is returned")
            self.assertTrue(p_open.monta_return_ticket_id)
            self.assertEqual(self.env["stock.picking"].sudo().search_count([("sale_id", "=", so_open.id)]), pick_count_before)
            self.assertEqual(self.env["account.move"].sudo().search_count([("invoice_origin", "=", so_open.name)]), inv_count_before)

            # Returned -> Delivered flip: note + activity, ticket NOT closed!
            t_open = self.env["helpdesk.ticket"].sudo().browse(p_open.monta_return_ticket_id)
            t_open.write({"user_id": self.agent_user.id})
            self.resolver_map["QA-S6-OPEN-20270115"] = self._retour_payload(
                "Afgeleverd op huisadres", "QA-S6-OPEN-20270115"
            )
            p_open._monta_sync_batch()
            self.assertEqual(p_open.monta_status_group, "delivered")
            self.assertTrue(p_open.monta_return_reopened_delivered)
            self.assertFalse(t_open.stage_id.fold)

            # Correction 6: Ticket fails -> "ticket could not be made", then "Make ticket" succeeds!
            _so_f, p_f = self._make_sub_so_and_picking(
                "QA-S6-FAIL", wid="QA-S6-FAIL-20270115", sent_at=now, state_done=True
            )
            self.resolver_map["QA-S6-FAIL-20270115"] = self._retour_payload(
                "Levering mislukt, komt retour, verhuisd", "QA-S6-FAIL-20270115"
            )
            with patch.object(type(self.env["helpdesk.ticket"]), "create", side_effect=RuntimeError("Studio boom")):
                p_f._monta_sync_batch()
            self.assertEqual(p_f.monta_return_ticket_error, "ticket could not be made")
            self.assertFalse(p_f.monta_return_ticket_id)

            res = p_f.action_monta_create_return_ticket()
            self.assertEqual(res["res_model"], "helpdesk.ticket")
            self.assertTrue(p_f.monta_return_ticket_id)
            self.assertFalse(p_f.monta_return_ticket_error)

            # Correction 5: Bulk handled WITHOUT chatter notes on deliveries + ONE monta.sale.log entry
            _so_o1, p_old1 = self._make_sub_so_and_picking(
                "QA-S6-OLD1", wid="QA-S6-OLD1-20270115", sent_at=now - timedelta(days=10), state_done=True
            )
            _so_o2, p_old2 = self._make_sub_so_and_picking(
                "QA-S6-OLD2", wid="QA-S6-OLD2-20270115", sent_at=now - timedelta(days=12), state_done=True
            )
            p_old1.sudo().write({"monta_status_group": "returned", "monta_returned_at": now - timedelta(days=5)})
            p_old2.sudo().write({"monta_status_group": "returned", "monta_returned_at": now - timedelta(days=5)})

            msgs_before_1 = len(p_old1.message_ids)
            msgs_before_2 = len(p_old2.message_ids)
            logs_before = self.env["monta.sale.log"].sudo().search_count([("category", "=", "returned_parcels")])

            # Portal user blocked
            with self.assertRaises(AccessError):
                p_old1.with_user(self.portal_user).action_monta_mark_return_handled()

            # Admin marks old returns handled at once
            self.cfg.action_mark_old_returns_handled()
            self.assertTrue(p_old1.monta_return_handled)
            self.assertTrue(p_old2.monta_return_handled)
            self.assertTrue(p_old1.monta_return_handled_by)
            self.assertTrue(p_old1.monta_return_handled_at)
            self.assertEqual(len(p_old1.message_ids), msgs_before_1, "Bulk handled must NOT post chatter note")
            self.assertEqual(len(p_old2.message_ids), msgs_before_2, "Bulk handled must NOT post chatter note")
            logs_after = self.env["monta.sale.log"].sudo().search_count([("category", "=", "returned_parcels")])
            self.assertEqual(logs_after - logs_before, 1, "Bulk handled must write ONE line in monta.sale.log")


if __name__ == "__main__":
    unittest.main(verbosity=2)
