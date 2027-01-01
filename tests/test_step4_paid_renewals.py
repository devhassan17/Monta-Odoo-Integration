# -*- coding: utf-8 -*-
"""
Step 4 (Issue 1) Comprehensive Verification Suite
==================================================

Tests BOTH:
  1. Simulated local unit tests (`python3 -m unittest tests/test_step4_paid_renewals.py`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step4`)

Covers all Step 4 requirements, Changes A & B, and all 6 review corrections:
  - Renewal run via _cron_recurring_create_invoice() with a fake Mollie class in BOTH
    load orders (Monta before Mollie AND Monta after Mollie)
  - Accepted Mollie charge today (open/pending/authorized/paid) -> 1 delivery with
    monta_mollie_payment_id stored
  - Change B (one payment, one delivery): 2nd invoice on same day with reused
    last_payment_id -> no delivery, on list (cancelled delivery also blocks reuse)
  - Change A + Correction 1 (checkout proof): first invoice of new subscription trusts
    done/authorized transaction OR paid/in_payment invoice (no mandate needed),
    strictly rejects 'pending' transaction (bank transfer) and unpaid invoices
  - Correction 2 ("Send coffee" without deferred_start_date when fixed number is ON):
    creates extra delivery (monta_is_extra_delivery=True, -EXTRA<n>) and sends it;
    monta_send_coffee_as_extra flag selects the -EXTRA confirmation dialog
  - Correction 3 (button counts extra, done, and cancelled deliveries too):
    refuses with exact message naming the delivery and
    "To send it again, duplicate that delivery and mark it as extra."
  - Correction 4 (only physical-product invoices on the list): service/fee-only
    invoices produce no delivery, no log note, and are NOT placed on the list
  - Correction 5 (factual notes with old dates/statuses): writes
    "No Mollie charge today. Last charge: YYYY-MM-DD, <status>." — never "payment refused"
  - Correction 6 (monta_ship_without_mollie): tracking=True, editable only by Sales
    Managers (sales_team.group_sale_manager) and Monta Admins (base.group_system);
    "Subscriptions Without Valid Mandate" shows order, customer, next_invoice_date,
    last invoice, and last invoice payment status
  - Payment link days later after skipped renewal -> no auto delivery, stays on list,
    staff click "Send coffee" -> 1 delivery, leaves list
  - Pending SEPA fails days later -> nothing changes for that delivery
  - Midnight rollover & UTC vs Europe/Amsterdam timezone comparison
  - Missing Mollie module or missing field -> fail closed without crashing _post()
  - Old invoices from before Step 4 kept off "Invoice without coffee" list
  - Switch OFF (default False) preserves pre-Step-4 behaviour
"""
import copy
import importlib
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
    from tests import test_step2_no_double_renewals as _s2

    _SimRecordSet = _s2._SimRecordSet
    _SimDB = _s2._SimDB
    _SimCursor = _s2._SimCursor
    _SimRegistry = _s2._SimRegistry
    _SimCompany = _s2._SimCompany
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

    RealAccountMove = importlib.import_module("monta_pkg.models.account_move").AccountMove
    RealSaleOrder = importlib.import_module("monta_pkg.models.sale_order").SaleOrder
    RealSubSync = importlib.import_module("monta_pkg.models.monta_subscription_sync").MontaSubscriptionSync
    RealConfig = importlib.import_module("monta_pkg.models.monta_config").MontaConfig
    RealStockPicking = importlib.import_module("monta_pkg.models.stock_picking").StockPicking
    _odoo_exc = sys.modules["odoo.exceptions"]
    if not hasattr(_odoo_exc, "AccessError"):
        class AccessError(Exception):
            pass
        _odoo_exc.AccessError = AccessError
    SimAccessError = _odoo_exc.AccessError
    SimUserError = _odoo_exc.UserError

    class _SimUser:
        def __init__(self, uid=2, name="Test User", groups=None, is_super=False):
            self.id = uid
            self.name = name
            self._groups = set(groups or ["base.group_user"])
            self._is_super = is_super

        def has_group(self, xmlid):
            return xmlid in self._groups

    class _SimPaymentTx(_SimRecordSet):
        _name = "payment.transaction"
        _fields = {
            "reference": True,
            "provider_reference": True,
            "state": True,
            "sale_order_ids": True,
            "invoice_ids": True,
        }

        def _defaults(self):
            return {"state": "draft", "provider_reference": False, "reference": "TX"}

    class _Step4Partner(_s2._SimPartner):
        _fields = dict(_s2._SimPartner._fields, **{
            "mollie_customer_id": True,
            "mollie_mandate_id": True,
            "mollie_mandate_status": True,
        })

        def _defaults(self):
            return {
                "mollie_customer_id": False,
                "mollie_mandate_id": False,
                "mollie_mandate_status": False,
            }

    class _Step4Config(_s2._SimConfig):
        _fields = dict(_s2._SimConfig._fields, **{
            "warehouse_tz": True,
            "require_accepted_payment": True,
            "require_accepted_payment_since": True,
            "unshipped_alert_since": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "warehouse_tz": "Europe/Amsterdam",
                "require_accepted_payment": False,
                "require_accepted_payment_since": False,
                "unshipped_alert_since": False,
            })
            return d

        def write(self, vals):
            if vals.get("require_accepted_payment") and "require_accepted_payment_since" not in vals:
                now = sys.modules["odoo.fields"].Datetime.now()
                for rec in self:
                    if not rec.require_accepted_payment_since:
                        super(_Step4Config, rec).write({"require_accepted_payment_since": now})
            return super().write(vals)

    class _Step4Picking(_s2._SimStockPicking):
        _fields = dict(_s2._SimStockPicking._fields, **{
            "monta_mollie_payment_id": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d["monta_mollie_payment_id"] = False
            return d

        def message_post(self, body="", **kwargs):
            self.ensure_one()
            raw = self._raw()
            raw.setdefault("_messages_meta", []).append({"body": body, "kwargs": dict(kwargs)})
            raw.setdefault("_messages", []).append(str(body))
            self.env.cr._dirty_models.add(self._name)
            return True

    class _Step4SaleOrderBase(_s2._SimSaleOrder):
        """Base simulating Odoo's sale_subscription._cron_recurring_create_invoice."""
        _name = "sale.order"
        _fields = dict(_s2._SimSaleOrder._fields, **{
            "monta_ship_without_mollie": True,
            "monta_can_edit_ship_without_mollie": True,
            "monta_mollie_mandate_info": True,
            "monta_last_invoice_id": True,
            "monta_last_invoice_payment_state": True,
            "next_invoice_date": True,
            "last_payment_id": True,
            "mollie_last_payment_status": True,
            "mollie_last_charged_date": True,
            "mollie_customer_id": True,
            "mollie_mandate_id": True,
            "mollie_mandate_status": True,
            "transaction_ids": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "monta_ship_without_mollie": False,
                "next_invoice_date": False,
                "last_payment_id": False,
                "mollie_last_payment_status": False,
                "mollie_last_charged_date": False,
                "mollie_customer_id": False,
                "mollie_mandate_id": False,
                "mollie_mandate_status": False,
                "transaction_ids": [],
            })
            return d

        def message_post(self, body="", **kwargs):
            self.ensure_one()
            raw = self._raw()
            raw.setdefault("_messages_meta", []).append({"body": body, "kwargs": dict(kwargs)})
            raw.setdefault("_messages", []).append(str(body))
            self.env.cr._dirty_models.add(self._name)
            return True

        @property
        def transaction_ids(self):
            return self.env["payment.transaction"].browse(self._raw().get("transaction_ids") or [])

        @property
        def monta_last_invoice_id(self):
            iid = self._raw().get("monta_last_invoice_id")
            if isinstance(iid, _SimRecordSet):
                return iid
            return self.env["account.move"].browse(iid) if iid else self.env["account.move"].browse()

        def __setattr__(self, name, value):
            if name in self._fields and len(getattr(self, "_ids", ())) == 1:
                self._raw()[name] = value.id if isinstance(value, _SimRecordSet) and len(value) == 1 else (False if isinstance(value, _SimRecordSet) else value)
                return
            object.__setattr__(self, name, value)

        def _cron_recurring_create_invoice(self, *args, **kwargs):
            """Simulated Odoo sale_subscription._cron_recurring_create_invoice."""
            # Record the context seen at invoice posting time and post queued invoices
            handler = self.env.registry.recurring_invoice_factory
            if handler:
                return handler(self)
            return self.env["account.move"].browse()

    class _FakeMollieMixin:
        """
        Simulated third-party Mollie module extending _cron_recurring_create_invoice:
        charges first, writes last_payment_id / mollie_last_payment_status /
        mollie_last_charged_date on the order (or writes NOTHING on refusal / skip),
        then calls super().
        """

        def __setattr__(self, name, value):
            if name in self._fields and len(getattr(self, "_ids", ())) == 1:
                self._raw()[name] = value.id if isinstance(value, _SimRecordSet) and len(value) == 1 else (False if isinstance(value, _SimRecordSet) else value)
                return
            object.__setattr__(self, name, value)

        def _cron_recurring_create_invoice(self, *args, **kwargs):
            mollie_fn = self.env.registry.fake_mollie_charge
            if mollie_fn:
                mollie_fn(self)
            return super()._cron_recurring_create_invoice(*args, **kwargs)

    class _MontaSaleOrderMixin:
        _monta_user_can_edit_ship_without_mollie = RealSaleOrder._monta_user_can_edit_ship_without_mollie
        _compute_monta_can_edit_ship_without_mollie = RealSaleOrder._compute_monta_can_edit_ship_without_mollie
        _compute_monta_mandate_summary = RealSaleOrder._compute_monta_mandate_summary
        _monta_get_subscriptions_without_mandate = RealSaleOrder._monta_get_subscriptions_without_mandate
        action_open_subscriptions_without_mandate = RealSaleOrder.action_open_subscriptions_without_mandate
        _monta_find_active_subscriptions = RealSubSync._monta_find_active_subscriptions
        _monta_has_valid_mollie_mandate = RealSubSync._monta_has_valid_mollie_mandate
        _monta_find_existing_period_delivery_in_env = RealSubSync._monta_find_existing_period_delivery_in_env
        _monta_check_existing_delivery_both_cursors = RealSubSync._monta_check_existing_delivery_both_cursors
        _monta_create_subscription_delivery = RealSubSync._monta_create_subscription_delivery

        def __setattr__(self, name, value):
            if name in self._fields and len(getattr(self, "_ids", ())) == 1:
                self._raw()[name] = value.id if isinstance(value, _SimRecordSet) and len(value) == 1 else (False if isinstance(value, _SimRecordSet) else value)
                return
            object.__setattr__(self, name, value)

        def _cron_recurring_create_invoice(self, *args, **kwargs):
            # Invoke the REAL Monta SaleOrder._cron_recurring_create_invoice logic
            return super(
                _MontaSaleOrderMixin,
                self.with_context(
                    monta_renewal_run=True,
                    monta_renewal_run_started_utc=sys.modules["odoo.fields"].Datetime.now(),
                ),
            )._cron_recurring_create_invoice(*args, **kwargs)

        def create(self, vals):
            vals_list = vals if isinstance(vals, list) else [vals]
            if any(v.get("monta_ship_without_mollie") for v in vals_list if isinstance(v, dict)):
                if not self._monta_user_can_edit_ship_without_mollie():
                    raise SimAccessError("Only Sales Managers and Monta Admins can set 'Ship Without Mollie'.")
            return super().create(vals)

        def write(self, vals):
            if "monta_ship_without_mollie" in vals and not self._monta_user_can_edit_ship_without_mollie():
                new_val = bool(vals["monta_ship_without_mollie"])
                if any(bool(order.monta_ship_without_mollie) != new_val for order in self):
                    raise SimAccessError("Only Sales Managers and Monta Admins can edit 'Ship Without Mollie'.")
            return super().write(vals)

    # MRO 1: Monta loaded AFTER Mollie (Monta -> Mollie -> Base)
    class _Step4SaleOrderMontaAfterMollie(_MontaSaleOrderMixin, _FakeMollieMixin, _Step4SaleOrderBase):
        _name = "sale.order"

    # MRO 2: Monta loaded BEFORE Mollie (Mollie -> Monta -> Base)
    class _Step4SaleOrderMontaBeforeMollie(_FakeMollieMixin, _MontaSaleOrderMixin, _Step4SaleOrderBase):
        _name = "sale.order"

    class _Step4AccountMove(_s2._SimAccountMove):
        _fields = dict(_s2._SimAccountMove._fields, **{
            "monta_coffee_skipped": True,
            "monta_coffee_skip_reason": True,
            "monta_coffee_skipped_at": True,
            "monta_subscription_order_id": True,
            "monta_can_send_coffee": True,
            "monta_send_coffee_as_extra": True,
            "transaction_ids": True,
            "reversed_entry_id": True,
            "reversal_move_id": True,
            "reversal_move_ids": True,
            "debit_origin_id": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "monta_coffee_skipped": False,
                "monta_coffee_skip_reason": False,
                "monta_coffee_skipped_at": False,
                "monta_subscription_order_id": False,
                "transaction_ids": [],
                "reversed_entry_id": False,
                "reversal_move_id": False,
                "reversal_move_ids": [],
                "debit_origin_id": False,
            })
            return d

        def message_post(self, body="", **kwargs):
            self.ensure_one()
            raw = self._raw()
            raw.setdefault("_messages_meta", []).append({"body": body, "kwargs": dict(kwargs)})
            raw.setdefault("_messages", []).append(str(body))
            self.env.cr._dirty_models.add(self._name)
            return True

        @property
        def transaction_ids(self):
            return self.env["payment.transaction"].browse(self._raw().get("transaction_ids") or [])

        @property
        def monta_subscription_order_id(self):
            sid = self._raw().get("monta_subscription_order_id")
            if isinstance(sid, _SimRecordSet):
                return sid
            return self.env["sale.order"].browse(sid) if sid else self.env["sale.order"].browse()

        def __setattr__(self, name, value):
            if name in self._fields and len(getattr(self, "_ids", ())) == 1:
                self._raw()[name] = value.id if isinstance(value, _SimRecordSet) and len(value) == 1 else (False if isinstance(value, _SimRecordSet) else value)
                return
            object.__setattr__(self, name, value)

        _compute_monta_send_coffee_flags = RealAccountMove._compute_monta_send_coffee_flags
        _post = RealAccountMove._post
        action_monta_send_coffee = RealAccountMove.action_monta_send_coffee
        action_open_invoices_without_coffee = RealAccountMove.action_open_invoices_without_coffee
        _monta_invoice_has_physical_products = RealAccountMove._monta_invoice_has_physical_products
        _monta_get_subscription_so = RealAccountMove._monta_get_subscription_so
        _monta_find_any_delivery_for_invoice = RealAccountMove._monta_find_any_delivery_for_invoice
        _monta_find_first_invoice_unlinked_delivery = RealAccountMove._monta_find_first_invoice_unlinked_delivery
        _monta_renewal_delivery_exists = RealAccountMove._monta_renewal_delivery_exists
        _monta_find_delivery_with_payment_id = RealAccountMove._monta_find_delivery_with_payment_id
        _monta_is_first_checkout_invoice = RealAccountMove._monta_is_first_checkout_invoice
        _monta_has_first_delivery_payment_proof = RealAccountMove._monta_has_first_delivery_payment_proof
        _monta_valid_mollie_charge_dates = RealAccountMove._monta_valid_mollie_charge_dates
        _monta_check_renewal_mollie_payment = RealAccountMove._monta_check_renewal_mollie_payment
        _monta_record_coffee_skipped = RealAccountMove._monta_record_coffee_skipped
        _monta_check_mollie_mandate_detail = RealAccountMove._monta_check_mollie_mandate_detail
        _monta_has_valid_mollie_mandate = RealAccountMove._monta_has_valid_mollie_mandate

    class _Step4Env(_s2._SimEnv):
        def __init__(self, db, registry, cursor=None, context=None, user=None, so_cls=None):
            super().__init__(db, registry, cursor=cursor, context=context)
            self.user = user or _SimUser(uid=1, name="Admin", groups=["base.group_user", "base.group_system"], is_super=True)
            self._so_cls = so_cls or _Step4SaleOrderMontaAfterMollie
            self._models["res.partner"] = _Step4Partner(self)
            self._models["monta.config"] = _Step4Config(self)
            self._models["stock.picking"] = _Step4Picking(self)
            self._models["sale.order"] = self._so_cls(self)
            self._models["account.move"] = _Step4AccountMove(self)
            self._models["payment.transaction"] = _SimPaymentTx(self)

        def is_superuser(self):
            return bool(getattr(self.user, "_is_super", False))

        def with_user(self, user):
            return _Step4Env(
                self._db,
                self.registry,
                cursor=self.cr,
                context=dict(self.context),
                user=user,
                so_cls=self._so_cls,
            )

        def ref(self, xmlid, raise_if_not_found=True):
            if xmlid == "stock.stock_location_customers":
                locs = self["stock.location"].search([("usage", "=", "customer")], limit=1)
                return locs if locs else None
            return None

    class _Step4Cursor(_SimCursor):
        def __init__(self, db, registry, so_cls=None):
            super().__init__(db, registry)
            self._so_cls = so_cls

        def _make_env(self, ctx=None):
            return _Step4Env(self._db, self._registry, cursor=self, context=ctx or {}, so_cls=self._so_cls)

    class _Step4Registry(_SimRegistry):
        def __init__(self, db, so_cls=None):
            super().__init__(db)
            self._so_cls = so_cls or _Step4SaleOrderMontaAfterMollie
            self.fake_mollie_charge = None
            self.recurring_invoice_factory = None

        def cursor(self):
            return _Step4Cursor(self._db, self, so_cls=self._so_cls)

    # Patch _SimRecordSet.with_context to preserve Step4Env user & so_cls
    _orig_with_context = _SimRecordSet.with_context

    def _step4_with_context(self, *args, **kwargs):
        if isinstance(self.env, _Step4Env):
            ctx = dict(self.env.context)
            if args and isinstance(args[0], dict):
                ctx.update(args[0])
            ctx.update(kwargs)
            new_env = _Step4Env(
                self.env._db,
                self.env.registry,
                cursor=self.env.cr,
                context=ctx,
                user=self.env.user,
                so_cls=self.env._so_cls,
            )
            return self.__class__(new_env, list(self._ids))
        return _orig_with_context(self, *args, **kwargs)

    def _step4_sudo(self, flag=True):
        if isinstance(self.env, _Step4Env):
            user = _SimUser(uid=1, name="Superuser", groups=["base.group_user", "base.group_system"], is_super=True) if flag else self.env.user
            new_env = _Step4Env(
                self.env._db,
                self.env.registry,
                cursor=self.env.cr,
                context=dict(self.env.context),
                user=user,
                so_cls=self.env._so_cls,
            )
            return self.__class__(new_env, list(self._ids))
        return self

    def _step4_with_user(self, user):
        new_env = self.env.with_user(user)
        return self.__class__(new_env, list(self._ids))


    class TestStep4PaidRenewalsUnit(unittest.TestCase):
        """Local simulated tests covering every Step 4 rule and all 6 corrections."""

        def setUp(self):
            self._p_wc = patch.object(_SimRecordSet, "with_context", _step4_with_context)
            self._p_sudo = patch.object(_SimRecordSet, "sudo", _step4_sudo)
            self._p_wu = patch.object(_SimRecordSet, "with_user", _step4_with_user, create=True)
            self._p_wc.start()
            self._p_sudo.start()
            self._p_wu.start()
            self.addCleanup(self._p_wc.stop)
            self.addCleanup(self._p_sudo.stop)
            self.addCleanup(self._p_wu.stop)

            self._init_env(so_cls=_Step4SaleOrderMontaAfterMollie)

        def _init_env(self, so_cls=_Step4SaleOrderMontaAfterMollie):
            self.db = _SimDB()
            self.reg = _Step4Registry(self.db, so_cls=so_cls)
            self.cr = self.reg.cursor()
            self.env = _Step4Env(self.db, self.reg, cursor=self.cr, so_cls=so_cls)

            self.company = self.env["res.company"].create({"name": "Moyee Coffee"})
            self.uom = self.env["uom.uom"].create({"name": "Units"})
            self.coffee = self.env["product.product"].create({
                "name": "Moyee Espresso 1kg",
                "default_code": "ESP-1KG",
                "type": "consu",
                "uom_id": self.uom.id,
            })
            self.fee_service = self.env["product.product"].create({
                "name": "Late Payment Fee",
                "default_code": "FEE-01",
                "type": "service",
                "uom_id": self.uom.id,
            })
            self.src_loc = self.env["stock.location"].create({"name": "Monta/Stock", "usage": "internal"})
            self.dst_loc = self.env["stock.location"].create({"name": "Customers", "usage": "customer"})
            self.out_type = self.env["stock.picking.type"].create({
                "code": "outgoing",
                "company_id": self.company.id,
                "default_location_src_id": self.src_loc.id,
                "default_location_dest_id": self.dst_loc.id,
            })
            self.wh = self.env["stock.warehouse"].create({
                "name": "Monta WH",
                "company_id": self.company.id,
                "out_type_id": self.out_type.id,
                "lot_stock_id": self.src_loc.id,
            })
            self.cfg = self.env["monta.config"].create({
                "enabled": True,
                "use_fixed_renewal_order_id": True,
                "validate_only_on_monta_shipped": True,
                "require_accepted_payment": True,
                "warehouse_tz": "Europe/Amsterdam",
            })

        def _make_partner(self, name="Customer", cust_id="cst_1", mandate_id="mdt_1", mandate_status="valid"):
            return self.env["res.partner"].create({
                "name": name,
                "mollie_customer_id": cust_id,
                "mollie_mandate_id": mandate_id,
                "mollie_mandate_status": mandate_status,
            })

        def _make_sub_order(
            self,
            name="SUB001",
            partner=None,
            ship_without_mollie=False,
            last_payment_id=False,
            mollie_status=False,
            mollie_date=False,
            next_invoice_date=None,
        ):
            partner = partner or self._make_partner()
            so = self.env["sale.order"].create({
                "name": name,
                "state": "sale",
                "company_id": self.company.id,
                "partner_id": partner.id,
                "warehouse_id": self.wh.id,
                "is_subscription": True,
                "subscription_state": "3_progress",
                "monta_ship_without_mollie": ship_without_mollie,
                "last_payment_id": last_payment_id,
                "mollie_last_payment_status": mollie_status,
                "mollie_last_charged_date": mollie_date,
                "next_invoice_date": next_invoice_date or date(2026, 12, 31),
            })
            self.env["sale.order.line"].create({
                "order_id": so.id,
                "product_id": self.coffee.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
            })
            return so

        def _commit(self):
            self.cr.commit()
            self.cr._state = self.db.snapshot()

        def _make_invoice(
            self,
            so,
            name="INV/001",
            deferred_start=date(2027, 1, 15),
            product=None,
            qty=1.0,
            amount_total=25.0,
            payment_state="not_paid",
            create_date=None,
            post=False,
            ctx=None,
        ):
            prod = product or self.coffee
            so_line = so.order_line[:1]
            vals = {
                "name": name,
                "state": "draft",
                "move_type": "out_invoice",
                "invoice_origin": so.name,
                "invoice_date": date(2026, 12, 31),
                "amount_total": amount_total,
                "payment_state": payment_state,
                "sale_order_id": so.id,
            }
            if create_date is not None:
                vals["create_date"] = create_date
            inv = self.env["account.move"].create(vals)
            self.env["account.move.line"].create({
                "move_id": inv.id,
                "product_id": prod.id,
                "quantity": qty,
                "product_uom_id": self.uom.id,
                "sale_line_ids": [so_line.id] if so_line else [],
                "deferred_start_date": deferred_start,
            })
            if post:
                target = inv.with_context(**(ctx or {})) if ctx else inv
                target._post()
                self._commit()
            return inv

        def _make_prior_first_invoice_and_delivery(self, so, inv_name="INV/FIRST"):
            inv1 = self._make_invoice(so, name=inv_name, deferred_start=date(2026, 12, 1), payment_state="paid")
            inv1.write({"state": "posted"})
            p1 = self.env["stock.picking"].create({
                "sale_id": so.id,
                "partner_id": so.partner_id.id,
                "company_id": self.company.id,
                "picking_type_id": self.out_type.id,
                "picking_type_code": "outgoing",
                "origin": f"{so.name} (Subscription Renewal - {inv_name})",
                "state": "done",
                "monta_pushed": True,
                "monta_webshop_order_id": so.name,
                "monta_renewal_invoice_id": inv1.id,
                "monta_renewal_period_start": date(2026, 12, 1),
            })
            return inv1, p1

        def _outgoing_pickings(self, so):
            return self.env["stock.picking"].search([
                ("sale_id", "=", so.id),
                ("picking_type_code", "=", "outgoing"),
            ])

        def _invoice_messages(self, inv):
            return inv._raw().get("_messages_meta", [])

        def _order_messages(self, so):
            return so._raw().get("_messages_meta", [])

        # ------------------------------------------------------------------
        # 1. Context key via _cron_recurring_create_invoice in BOTH load orders
        # ------------------------------------------------------------------
        def test_01_renewal_run_both_load_orders_with_fake_mollie(self):
            today = sys.modules["odoo.fields"].Datetime.now().date()
            for label, so_cls in (
                ("Monta AFTER Mollie", _Step4SaleOrderMontaAfterMollie),
                ("Monta BEFORE Mollie", _Step4SaleOrderMontaBeforeMollie),
            ):
                with self.subTest(load_order=label):
                    self._init_env(so_cls=so_cls)
                    so = self._make_sub_order(name=f"SUB-MRO-{so_cls.__name__[:8]}")
                    self._make_prior_first_invoice_and_delivery(so)
                    seen_ctx = {}

                    def fake_mollie_charge(order_model):
                        # Mollie charges first and writes the three fields on the order
                        so.write({
                            "last_payment_id": "tr_mro_001",
                            "mollie_last_payment_status": "paid",
                            "mollie_last_charged_date": today,
                        })

                    def make_and_post_renewal(order_model):
                        seen_ctx["monta_renewal_run"] = order_model.env.context.get("monta_renewal_run")
                        inv = self._make_invoice(so, name="INV/RENEW-1", deferred_start=date(2027, 1, 15))
                        inv.with_context(order_model.env.context)._post()
                        return inv

                    self.reg.fake_mollie_charge = fake_mollie_charge
                    self.reg.recurring_invoice_factory = make_and_post_renewal

                    self.env["sale.order"]._cron_recurring_create_invoice()
                    self._commit()

                    self.assertTrue(seen_ctx.get("monta_renewal_run"), f"Context key missing in {label}")
                    picks = self._outgoing_pickings(so)
                    self.assertEqual(len(picks), 2, f"Expected initial + 1 renewal delivery in {label}")
                    renewal_pick = picks[1]
                    self.assertEqual(renewal_pick.monta_mollie_payment_id, "tr_mro_001")
                    self.assertTrue(renewal_pick.monta_pushed)

        # ------------------------------------------------------------------
        # 2. All 4 accepted Mollie renewal statuses (open/pending/authorized/paid)
        # ------------------------------------------------------------------
        def test_02_renewal_accepted_statuses_and_sepa_later_failure(self):
            today = sys.modules["odoo.fields"].Datetime.now().date()
            for idx, st in enumerate(("open", "pending", "authorized", "paid"), start=1):
                so = self._make_sub_order(name=f"SUB-ST-{idx}")
                self._make_prior_first_invoice_and_delivery(so)

                def charge(order_model, _so=so, _st=st, _idx=idx):
                    _so.write({
                        "last_payment_id": f"tr_acc_{_idx}",
                        "mollie_last_payment_status": _st,
                        "mollie_last_charged_date": today,
                    })

                created_inv = {}

                def post_inv(order_model, _so=so, _idx=idx):
                    inv = self._make_invoice(_so, name=f"INV/ACC-{_idx}", deferred_start=date(2027, _idx, 15))
                    created_inv["inv"] = inv
                    inv.with_context(order_model.env.context)._post()
                    return inv

                self.reg.fake_mollie_charge = charge
                self.reg.recurring_invoice_factory = post_inv
                self.env["sale.order"]._cron_recurring_create_invoice()
                self._commit()

                picks = self._outgoing_pickings(so)
                self.assertEqual(len(picks), 2, f"Status '{st}' must send coffee")
                self.assertEqual(picks[1].monta_mollie_payment_id, f"tr_acc_{idx}")
                self.assertFalse(created_inv["inv"].monta_coffee_skipped)

                # Pending SEPA fails days later -> nothing changes for that delivery
                if st == "pending":
                    so.write({"mollie_last_payment_status": "failed"})
                    self.assertTrue(picks[1].monta_pushed)
                    self.assertNotEqual(picks[1].state, "cancel")
                    self.assertEqual(picks[1].monta_mollie_payment_id, f"tr_acc_{idx}")
                    self.assertFalse(created_inv["inv"].monta_coffee_skipped)

        # ------------------------------------------------------------------
        # 3. Correction 5: Old values (no charge today) -> factual note with dates
        # ------------------------------------------------------------------
        def test_03_correction5_no_charge_today_old_values_factual_note(self):
            so = self._make_sub_order(
                name="SUB-OLD",
                last_payment_id="tr_last_month",
                mollie_status="paid",
                mollie_date=date(2026, 10, 22),
            )
            self._make_prior_first_invoice_and_delivery(so)
            created = {}

            # Mollie refuses or skips overdue order -> writes NOTHING on the order
            self.reg.fake_mollie_charge = lambda order_model: None

            def post_inv(order_model):
                inv = self._make_invoice(so, name="INV/NOCHG-1", deferred_start=date(2027, 1, 15))
                created["inv"] = inv
                inv.with_context(order_model.env.context)._post()
                return inv

            self.reg.recurring_invoice_factory = post_inv
            self.env["sale.order"]._cron_recurring_create_invoice()
            self._commit()

            inv = created["inv"]
            self.assertEqual(len(self._outgoing_pickings(so)), 1, "No renewal delivery when not charged today")
            self.assertTrue(inv.monta_coffee_skipped)
            self.assertIn("No Mollie charge today. Last charge: 2026-10-22, paid.", inv.monta_coffee_skip_reason)
            self.assertNotIn("refused", inv.monta_coffee_skip_reason.lower())

            # Internal log note only (mail.mt_note) on invoice and order
            inv_msgs = self._invoice_messages(inv)
            self.assertEqual(len(inv_msgs), 1)
            self.assertEqual(inv_msgs[0]["kwargs"].get("subtype_xmlid"), "mail.mt_note")
            self.assertIn("2026-10-22", inv_msgs[0]["body"])
            self.assertIn("paid", inv_msgs[0]["body"])
            self.assertNotIn("refused", inv_msgs[0]["body"].lower())

        # ------------------------------------------------------------------
        # 4. Change B: One payment, one delivery (same day 2nd invoice blocked)
        # ------------------------------------------------------------------
        def test_04_change_b_one_payment_one_delivery(self):
            today = sys.modules["odoo.fields"].Datetime.now().date()
            so = self._make_sub_order(name="SUB-ONEPAY")
            self._make_prior_first_invoice_and_delivery(so)
            invs = []

            def charge_once(order_model):
                # Order already charged today -> Mollie writes tr_same_day once, skips 2nd
                so.write({
                    "last_payment_id": "tr_same_day",
                    "mollie_last_payment_status": "paid",
                    "mollie_last_charged_date": today,
                })

            def post_two_invoices(order_model):
                inv_a = self._make_invoice(so, name="INV/SAME-A", deferred_start=date(2027, 1, 15))
                inv_a.with_context(order_model.env.context)._post()
                invs.append(inv_a)
                inv_b = self._make_invoice(so, name="INV/SAME-B", deferred_start=date(2027, 2, 15))
                inv_b.with_context(order_model.env.context)._post()
                invs.append(inv_b)

            self.reg.fake_mollie_charge = charge_once
            self.reg.recurring_invoice_factory = post_two_invoices
            self.env["sale.order"]._cron_recurring_create_invoice()
            self._commit()

            picks = self._outgoing_pickings(so)
            self.assertEqual(len(picks), 2, "Only ONE renewal delivery for one payment_id")
            self.assertEqual(picks[1].monta_mollie_payment_id, "tr_same_day")
            self.assertFalse(invs[0].monta_coffee_skipped)
            self.assertTrue(invs[1].monta_coffee_skipped)
            self.assertIn("tr_same_day", invs[1].monta_coffee_skip_reason)
            self.assertIn("already used", invs[1].monta_coffee_skip_reason)

            # Even if picks[1] is cancelled, tr_same_day still does NOT count again
            picks[1].write({"state": "cancel"})
            inv_c = self._make_invoice(so, name="INV/SAME-C", deferred_start=date(2027, 3, 15))
            inv_c.with_context(monta_renewal_run=True)._post()
            self.assertEqual(len(self._outgoing_pickings(so)), 2)
            self.assertTrue(inv_c.monta_coffee_skipped)

        # ------------------------------------------------------------------
        # 5. Change A + Correction 1: First delivery checkout proof (no pending!)
        # ------------------------------------------------------------------
        def test_05_change_a_and_correction1_first_delivery_checkout_proof(self):
            # Question 1: trust checkout payment even with NO Mollie mandate yet
            no_mandate_partner = self._make_partner(name="New Checkout", cust_id=False, mandate_id=False, mandate_status=False)

            # (a) Transaction 'done' -> sends coffee
            so_done = self._make_sub_order(name="SUB-CHK-DONE", partner=no_mandate_partner)
            tx_done = self.env["payment.transaction"].create({
                "state": "done",
                "provider_reference": "tr_chk_done",
            })
            so_done.write({"transaction_ids": [tx_done.id]})
            inv_done = self._make_invoice(so_done, name="INV/CHK-DONE", deferred_start=date(2027, 1, 1), post=True)
            self.assertEqual(len(self._outgoing_pickings(so_done)), 1)
            self.assertEqual(self._outgoing_pickings(so_done)[0].monta_mollie_payment_id, "tr_chk_done")
            self.assertFalse(inv_done.monta_coffee_skipped)

            # (b) Transaction 'authorized' -> sends coffee
            so_auth = self._make_sub_order(name="SUB-CHK-AUTH", partner=no_mandate_partner)
            tx_auth = self.env["payment.transaction"].create({
                "state": "authorized",
                "provider_reference": "tr_chk_auth",
            })
            so_auth.write({"transaction_ids": [tx_auth.id]})
            self._make_invoice(so_auth, name="INV/CHK-AUTH", deferred_start=date(2027, 1, 1), post=True)
            self.assertEqual(len(self._outgoing_pickings(so_auth)), 1)

            # (c) Invoice 'paid' or 'in_payment' without tx -> sends coffee
            for pay_st in ("paid", "in_payment"):
                so_p = self._make_sub_order(name=f"SUB-CHK-{pay_st.upper()}", partner=no_mandate_partner)
                self._make_invoice(so_p, name=f"INV/CHK-{pay_st}", deferred_start=date(2027, 1, 1), payment_state=pay_st, post=True)
                self.assertEqual(len(self._outgoing_pickings(so_p)), 1, f"Invoice {pay_st} must send first delivery")

            # (d) Correction 1: Transaction 'pending' (bank transfer) -> MUST NOT send coffee
            so_pend = self._make_sub_order(name="SUB-CHK-PEND", partner=no_mandate_partner)
            tx_pend = self.env["payment.transaction"].create({
                "state": "pending",
                "provider_reference": "tr_chk_pend",
            })
            so_pend.write({"transaction_ids": [tx_pend.id]})
            inv_pend = self._make_invoice(so_pend, name="INV/CHK-PEND", deferred_start=date(2027, 1, 1), payment_state="not_paid", post=True)
            self.assertEqual(len(self._outgoing_pickings(so_pend)), 0, "Pending bank transfer must NOT send coffee")
            self.assertTrue(inv_pend.monta_coffee_skipped)
            self.assertIn("pending", inv_pend.monta_coffee_skip_reason)

            # (e) Unpaid first invoice with no tx -> MUST NOT send coffee
            so_unpaid = self._make_sub_order(name="SUB-CHK-UNPAID", partner=no_mandate_partner)
            inv_unpaid = self._make_invoice(so_unpaid, name="INV/CHK-UNPAID", deferred_start=date(2027, 1, 1), payment_state="not_paid", post=True)
            self.assertEqual(len(self._outgoing_pickings(so_unpaid)), 0)
            self.assertTrue(inv_unpaid.monta_coffee_skipped)

        # ------------------------------------------------------------------
        # 6. Payment link days later + Manual invoice + Button + Corrections 2 & 3
        # ------------------------------------------------------------------
        def test_06_payment_link_later_and_button_corrections_2_and_3(self):
            so = self._make_sub_order(
                name="SUB-BTN",
                last_payment_id="tr_prev",
                mollie_status="paid",
                mollie_date=date(2026, 11, 1),
            )
            self._make_prior_first_invoice_and_delivery(so)

            # Skipped during renewal run -> on list
            inv = self._make_invoice(so, name="INV/LATE-PAY", deferred_start=date(2027, 1, 15))
            inv.with_context(monta_renewal_run=True)._post()
            self.assertEqual(len(self._outgoing_pickings(so)), 1)
            self.assertTrue(inv.monta_coffee_skipped)

            # Customer pays days later via payment link -> payment_state='paid', no _post() on out_invoice
            inv.write({"payment_state": "paid"})
            self.assertEqual(len(self._outgoing_pickings(so)), 1, "Payment link must NOT auto-create delivery")
            self.assertTrue(inv.monta_coffee_skipped, "Invoice must stay on 'Invoice without coffee' list")

            # Staff click "Send coffee" (has deferred_start_date -> normal fixed number)
            inv._compute_monta_send_coffee_flags()
            self.assertTrue(inv.monta_can_send_coffee)
            self.assertFalse(inv.monta_send_coffee_as_extra)

            inv.action_monta_send_coffee()
            self._commit()
            picks = self._outgoing_pickings(so)
            self.assertEqual(len(picks), 2)
            self.assertEqual(picks[1].monta_webshop_order_id, "SUB-BTN-20270115")
            self.assertFalse(picks[1].monta_is_extra_delivery)
            self.assertFalse(inv.monta_coffee_skipped, "Invoice must leave list once coffee is sent")

            # Button used twice -> refuses with exact message (Correction 3)
            with self.assertRaises(SimUserError) as ctx_dup:
                inv.action_monta_send_coffee()
            self.assertIn(picks[1].name, str(ctx_dup.exception))
            self.assertIn("To send it again, duplicate that delivery and mark it as extra.", str(ctx_dup.exception))

            # Correction 2: Manual invoice WITHOUT deferred_start_date while fixed number is ON
            inv_nodate = self._make_invoice(so, name="INV/MANUAL-NODATE", deferred_start=False, post=True)
            self.assertEqual(len(self._outgoing_pickings(so)), 2, "Manual invoice must NOT auto-send")
            self.assertTrue(inv_nodate.monta_coffee_skipped)

            inv_nodate._compute_monta_send_coffee_flags()
            self.assertTrue(inv_nodate.monta_can_send_coffee)
            self.assertTrue(inv_nodate.monta_send_coffee_as_extra, "Must flag -EXTRA for confirmation dialog")

            inv_nodate.action_monta_send_coffee()
            self._commit()
            picks = self._outgoing_pickings(so)
            self.assertEqual(len(picks), 3)
            extra_pick = picks[2]
            self.assertTrue(extra_pick.monta_is_extra_delivery)
            self.assertEqual(extra_pick.monta_webshop_order_id, "SUB-BTN-EXTRA1")
            self.assertEqual(extra_pick.monta_renewal_invoice_id.id, inv_nodate.id)
            self.assertTrue(extra_pick.monta_pushed)
            self.assertFalse(inv_nodate.monta_coffee_skipped)

            # Correction 3: Second click refuses EVEN THOUGH delivery is extra, done, or cancelled!
            inv_nodate._compute_monta_send_coffee_flags()
            self.assertFalse(inv_nodate.monta_can_send_coffee)
            for state_check in ("assigned", "done", "cancel"):
                extra_pick.write({"state": state_check})
                with self.assertRaises(SimUserError) as ctx_ex:
                    inv_nodate.action_monta_send_coffee()
                self.assertIn(extra_pick.name, str(ctx_ex.exception))
                self.assertIn(
                    "To send it again, duplicate that delivery and mark it as extra.",
                    str(ctx_ex.exception),
                )

            # Step 2 same-period check via button: 2nd invoice for 2027-01-15 refused
            inv_same_period = self._make_invoice(so, name="INV/SAME-PERIOD", deferred_start=date(2027, 1, 15), post=True)
            with self.assertRaises(SimUserError) as ctx_sp:
                inv_same_period.action_monta_send_coffee()
            self.assertIn(picks[1].name, str(ctx_sp.exception))
            self.assertIn("To send it again, duplicate that delivery and mark it as extra.", str(ctx_sp.exception))

        # ------------------------------------------------------------------
        # 7. Correction 4: Service/fee-only invoice -> no delivery, no note, not on list
        # ------------------------------------------------------------------
        def test_07_correction4_service_only_invoice_silent_and_not_on_list(self):
            so = self._make_sub_order(name="SUB-FEE")
            self._make_prior_first_invoice_and_delivery(so)
            inv_fee = self._make_invoice(
                so,
                name="INV/FEE-1",
                product=self.fee_service,
                deferred_start=date(2027, 1, 15),
                post=True,
            )
            self.assertEqual(len(self._outgoing_pickings(so)), 1)
            self.assertFalse(inv_fee.monta_coffee_skipped)
            self.assertEqual(len(self._invoice_messages(inv_fee)), 0, "No log note on service-only invoice")
            self.assertEqual(len(self._order_messages(so)), 0, "No log note on order for service-only invoice")

            inv_fee._compute_monta_send_coffee_flags()
            self.assertFalse(inv_fee.monta_can_send_coffee)
            with self.assertRaises(SimUserError):
                inv_fee.action_monta_send_coffee()

        # ------------------------------------------------------------------
        # 8. Old invoice reset to draft & confirmed again + pre-Step-4 baseline
        # ------------------------------------------------------------------
        def test_08_old_invoice_reset_to_draft_and_baseline_kept_off_list(self):
            self.cfg.write({"require_accepted_payment_since": datetime(2027, 1, 1, 0, 0, 0)})
            so = self._make_sub_order(name="SUB-FIN")
            inv1, _p1 = self._make_prior_first_invoice_and_delivery(so, inv_name="INV/OLD-1")

            # (a) Old delivered invoice reset to draft and confirmed again -> no delivery, not on list
            inv1.write({"state": "draft"})
            inv1._post()
            self.assertEqual(len(self._outgoing_pickings(so)), 1)
            self.assertFalse(inv1.monta_coffee_skipped)

            # (b) Pre-Step-4 historical undelivered invoice reset to draft and confirmed -> no delivery, NOT on list
            inv_hist = self._make_invoice(
                so,
                name="INV/HIST-2025",
                deferred_start=date(2025, 6, 1),
                create_date=datetime(2025, 6, 1, 10, 0, 0),
                post=True,
            )
            self.assertEqual(len(self._outgoing_pickings(so)), 1)
            self.assertFalse(inv_hist.monta_coffee_skipped, "Pre-Step-4 invoice must stay off the list")

        # ------------------------------------------------------------------
        # 9. Midnight rollover & UTC vs Europe/Amsterdam timezone
        # ------------------------------------------------------------------
        def test_09_midnight_rollover_and_utc_vs_amsterdam_tz(self):
            so = self._make_sub_order(name="SUB-TZ")
            inv = self._make_invoice(so, name="INV/TZ-1", deferred_start=date(2027, 1, 15))
            Move = self.env["account.move"]

            # 23:30 UTC on 2026-12-30 == 00:30 CET on 2026-12-31 in Europe/Amsterdam
            now_utc = datetime(2026, 12, 30, 23, 30, 0)
            for charged_d in (date(2026, 12, 30), date(2026, 12, 31)):
                so.write({
                    "last_payment_id": f"tr_tz_{charged_d.day}",
                    "mollie_last_payment_status": "paid",
                    "mollie_last_charged_date": charged_d,
                })
                ok, pid, _reason = Move._monta_check_renewal_mollie_payment(inv, so, self.cfg, now=now_utc)
                self.assertTrue(ok, f"Date {charged_d} must be accepted at {now_utc} UTC")

            # Run starts at 23:58 UTC (2026-12-30) and posts at 00:02 UTC (2026-12-31)
            so.write({
                "last_payment_id": "tr_mid_1",
                "mollie_last_payment_status": "paid",
                "mollie_last_charged_date": date(2026, 12, 30),
            })
            ok_mid, _, _ = Move.with_context(
                monta_renewal_run=True,
                monta_renewal_run_started_utc=datetime(2026, 12, 30, 23, 58, 0),
            )._monta_check_renewal_mollie_payment(inv, so, self.cfg, now=datetime(2026, 12, 31, 0, 2, 0))
            self.assertTrue(ok_mid)

            # Monta-before-Mollie midnight crossing (no run_started from yesterday, now=00:15 UTC)
            ok_grace, _, _ = Move._monta_check_renewal_mollie_payment(
                inv, so, self.cfg, now=datetime(2026, 12, 31, 0, 15, 0)
            )
            self.assertTrue(ok_grace)

            # Daytime 10:00 UTC -> yesterday (2026-12-30) is REJECTED
            ok_day, _, reason_day = Move._monta_check_renewal_mollie_payment(
                inv, so, self.cfg, now=datetime(2026, 12, 31, 10, 0, 0)
            )
            self.assertFalse(ok_day)
            self.assertIn("2026-12-30", reason_day)

        # ------------------------------------------------------------------
        # 10. Missing Mollie fields -> fail closed, no crash
        # ------------------------------------------------------------------
        def test_10_missing_mollie_fields_fails_closed(self):
            so = self._make_sub_order(name="SUB-NOMOLLIE")
            self._make_prior_first_invoice_and_delivery(so)
            orig_fields = dict(type(so)._fields)
            reduced = {k: v for k, v in orig_fields.items() if k != "mollie_last_charged_date"}
            with patch.object(type(so), "_fields", reduced):
                inv = self._make_invoice(so, name="INV/NOMOL-1", deferred_start=date(2027, 1, 15))
                inv.with_context(monta_renewal_run=True)._post()
            self.assertEqual(inv.state, "posted", "_post must never crash when Mollie field is missing")
            self.assertEqual(len(self._outgoing_pickings(so)), 1)
            self.assertTrue(inv.monta_coffee_skipped)
            self.assertIn("mollie_last_charged_date", inv.monta_coffee_skip_reason)

        # ------------------------------------------------------------------
        # 11. Correction 6: monta_ship_without_mollie ACL, tracking, mandate list
        # ------------------------------------------------------------------
        def test_11_correction6_ship_without_mollie_acl_tracking_and_mandate_list(self):
            # Verify tracking=True on real SaleOrder field definition
            f_def = RealSaleOrder.monta_ship_without_mollie
            has_tracking = bool(getattr(f_def, "tracking", False) or getattr(f_def, "kwargs", {}).get("tracking", False))
            self.assertTrue(has_tracking)

            bad_partner = self._make_partner(name="Bank Payer", cust_id="cst_x", mandate_id=False, mandate_status=False)
            good_partner = self._make_partner(name="Mollie Payer", cust_id="cst_ok", mandate_id="mdt_ok", mandate_status="valid")
            so_bank = self._make_sub_order(name="SUB-BANK", partner=bad_partner, next_invoice_date=date(2027, 2, 1))
            so_good = self._make_sub_order(name="SUB-GOOD", partner=good_partner, next_invoice_date=date(2027, 2, 5))
            self._make_prior_first_invoice_and_delivery(so_bank, inv_name="INV/BANK-0")

            # Regular salesperson cannot edit monta_ship_without_mollie
            salesperson = _SimUser(uid=10, name="Salesperson", groups=["base.group_user", "sales_team.group_sale_salesman"])
            sales_mgr = _SimUser(uid=11, name="Sales Manager", groups=["base.group_user", "sales_team.group_sale_manager"])
            monta_admin = _SimUser(uid=12, name="Monta Admin", groups=["base.group_user", "base.group_system"])

            so_as_sp = so_bank.with_user(salesperson)
            so_as_sp._compute_monta_can_edit_ship_without_mollie()
            self.assertFalse(so_as_sp.monta_can_edit_ship_without_mollie)
            with self.assertRaises(SimAccessError):
                so_as_sp.write({"monta_ship_without_mollie": True})

            # Sales Manager CAN edit it
            so_as_mgr = so_bank.with_user(sales_mgr)
            so_as_mgr._compute_monta_can_edit_ship_without_mollie()
            self.assertTrue(so_as_mgr.monta_can_edit_ship_without_mollie)
            so_as_mgr.write({"monta_ship_without_mollie": True})
            self.assertTrue(so_bank.monta_ship_without_mollie)

            # Monta Admin CAN edit it
            so_as_adm = so_bank.with_user(monta_admin)
            so_as_adm.write({"monta_ship_without_mollie": False})
            self.assertFalse(so_bank.monta_ship_without_mollie)
            so_as_adm.write({"monta_ship_without_mollie": True})

            # With monta_ship_without_mollie=True: renewal run sends coffee with NO mandate & NO Mollie charge
            inv_bank = self._make_invoice(so_bank, name="INV/BANK-1", deferred_start=date(2027, 2, 1))
            inv_bank.with_context(monta_renewal_run=True)._post()
            self._commit()
            self.assertEqual(len(self._outgoing_pickings(so_bank)), 2)

            # Manual invoice outside renewal run STILL waits for button even with monta_ship_without_mollie=True
            inv_bank_manual = self._make_invoice(so_bank, name="INV/BANK-MAN", deferred_start=date(2027, 3, 1), post=True)
            self.assertEqual(len(self._outgoing_pickings(so_bank)), 2)
            self.assertTrue(inv_bank_manual.monta_coffee_skipped)

            # List "Subscriptions Without Valid Mandate": includes so_bank, excludes so_good
            mollie_ok, invalid = self.env["sale.order"]._monta_get_subscriptions_without_mandate()
            self.assertTrue(mollie_ok)
            self.assertIn(so_bank.id, invalid.ids)
            self.assertNotIn(so_good.id, invalid.ids)

            so_bank._compute_monta_mandate_summary()
            self.assertEqual(so_bank.monta_last_invoice_id.id, inv_bank_manual.id)
            self.assertIn("Missing Mollie Mandate ID", so_bank.monta_mollie_mandate_info)

            act = self.env["sale.order"].action_open_subscriptions_without_mandate()
            self.assertEqual(act["res_model"], "sale.order")
            self.assertEqual(act["domain"], [("id", "in", [so_bank.id])])

        # ------------------------------------------------------------------
        # 12. Switch OFF: default is False, same behaviour as before Step 4
        # ------------------------------------------------------------------
        def test_12_switch_off_default_and_legacy_behaviour(self):
            f_def = RealConfig.require_accepted_payment
            default_val = getattr(f_def, "default", getattr(f_def, "kwargs", {}).get("default", None))
            self.assertIs(default_val, False)
            self.cfg.write({"require_accepted_payment": False})

            so_valid = self._make_sub_order(name="SUB-OFF-OK")
            self._make_prior_first_invoice_and_delivery(so_valid)
            # Manual invoice (no monta_renewal_run, no Mollie charge today) sends coffee when switch is OFF
            inv_off = self._make_invoice(so_valid, name="INV/OFF-1", deferred_start=date(2027, 1, 15), post=True)
            self.assertEqual(len(self._outgoing_pickings(so_valid)), 2)
            self.assertFalse(inv_off.monta_coffee_skipped)

            # Switch OFF: NO Mollie mandate check at all (matches live 1.2.08).
            # Renewal without mandate -> 1 delivery created and sent.
            bad_p = self._make_partner(name="No Mandate", cust_id=False, mandate_id=False, mandate_status=False)
            so_bad = self._make_sub_order(name="SUB-OFF-BAD", partner=bad_p)
            self._make_prior_first_invoice_and_delivery(so_bad)
            inv_bad = self._make_invoice(so_bad, name="INV/OFF-BAD", deferred_start=date(2027, 1, 15), post=True)
            self.assertEqual(len(self._outgoing_pickings(so_bad)), 2)
            self.assertFalse(inv_bad.monta_coffee_skipped)

            # Switch OFF + first invoice of a new subscription without mandate -> 1 delivery created and sent
            so_new_bad = self._make_sub_order(name="SUB-OFF-FIRST-BAD", partner=bad_p)
            inv_new_bad = self._make_invoice(so_new_bad, name="INV/OFF-FIRST", deferred_start=date(2027, 1, 15), post=True)
            self.assertEqual(len(self._outgoing_pickings(so_new_bad)), 1)
            self.assertFalse(inv_new_bad.monta_coffee_skipped)

            # Switch ON + no mandate -> skipped with a reason
            self.cfg.write({"require_accepted_payment": True})
            so_on_bad = self._make_sub_order(name="SUB-ON-BAD", partner=bad_p)
            self._make_prior_first_invoice_and_delivery(so_on_bad)
            inv_on_bad = self._make_invoice(
                so_on_bad,
                name="INV/ON-BAD",
                deferred_start=date(2027, 2, 15),
                post=True,
                ctx={"monta_renewal_run": True},
            )
            self.assertEqual(len(self._outgoing_pickings(so_on_bad)), 1)
            self.assertTrue(inv_on_bad.monta_coffee_skipped)
            self.assertTrue(inv_on_bad.monta_coffee_skip_reason)


# ==============================================================================
# Real Odoo 18 TransactionCase Integration Tests
# ==============================================================================
if HAS_ODOO:
    from odoo import Command, fields as odoo_fields
    from odoo.exceptions import AccessError, UserError
    from odoo.tests.common import TransactionCase, tagged
    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step4")
    class TestStep4PaidRenewalsOdoo(TransactionCase):
        """Real Odoo 18 integration tests for Step 4 (matching TestStep3DoneAndCancelOdoo setup)."""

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
                "name": "QA Step4 Customer",
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.env.ref("base.nl").id,
                "email": "qa.step4@example.com",
            })

            self.salesperson = self.env["res.users"].sudo().create({
                "name": "QA Step4 Salesperson",
                "login": "qa_step4_salesperson",
                "email": "qa.step4.sp@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_salesman").id,
                ])],
            })
            self.sales_manager = self.env["res.users"].sudo().create({
                "name": "QA Step4 Sales Manager",
                "login": "qa_step4_sales_mgr",
                "email": "qa.step4.mgr@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("sales_team.group_sale_manager").id,
                ])],
            })
            self.monta_admin = self.env["res.users"].sudo().create({
                "name": "QA Step4 Monta Admin",
                "login": "qa_step4_admin",
                "email": "qa.step4.admin@moyeecoffee.com",
                "groups_id": [Command.set([
                    self.env.ref("base.group_user").id,
                    self.env.ref("base.group_system").id,
                ])],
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
                "require_accepted_payment": True,
                "require_accepted_payment_since": False,
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.clear()],
                "warehouse_tz": "Europe/Amsterdam",
            })

            vals_prod = {"name": "QA Step4 Coffee", "default_code": "QA-STEP4-COF", "list_price": 20.0}
            if "is_storable" in self.env["product.product"]._fields:
                vals_prod.update({"type": "consu", "is_storable": True})
            else:
                vals_prod["type"] = "product"
            self.product = self.env["product.product"].sudo().create(vals_prod)
            self.service_product = self.env["product.product"].sudo().create({
                "name": "QA Step4 Admin Fee",
                "default_code": "QA-STEP4-FEE",
                "type": "service",
                "list_price": 5.0,
            })

            self.registry.enter_test_mode(self.env.cr)
            self.addCleanup(self.registry.leave_test_mode)

            self.client_calls = []

            def fake_client_request(client_self, order, method, path, payload=None, headers=None):
                self.client_calls.append((method, path, copy.deepcopy(payload)))
                return 200, {"OrderId": 44444, "WebshopOrderId": (payload or {}).get("WebshopOrderId")}

            p = patch.object(MontaClient, "request", autospec=True, side_effect=fake_client_request)
            p.start()
            self.addCleanup(p.stop)

        def _run_postcommit(self):
            self.env.flush_all()
            self.env.cr.postcommit.run()
            self.env.invalidate_all()

        def _make_sub_so(self, name, partner=None, ship_without_mollie=False):
            partner = partner or self.partner
            vals = {
                "name": name,
                "partner_id": partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "monta_ship_without_mollie": ship_without_mollie,
                "order_line": [Command.create({
                    "product_id": self.product.id,
                    "product_uom_qty": 1.0,
                    "price_unit": 20.0,
                })],
            }
            so = self.env["sale.order"].sudo().create(vals)
            wvals = {"state": "sale"}
            if "subscription_state" in so._fields:
                wvals["subscription_state"] = "3_progress"
            if "is_subscription" in so._fields:
                wvals["is_subscription"] = True
            so.sudo().with_context(monta_skip_push=True).write(wvals)
            return so

        def _commit(self):
            self.cr.commit()
            self.cr._state = self.db.snapshot()

        def _make_invoice(self, so, product=None, deferred_start=date(2027, 1, 15), post=False, ctx=None):
            prod = product or self.product
            line_vals = {
                "product_id": prod.id,
                "name": prod.name,
                "quantity": 1.0,
                "price_unit": prod.list_price or 20.0,
                "sale_line_ids": [Command.set(so.order_line[:1].ids)] if prod.id == self.product.id else [],
            }
            if deferred_start and "deferred_start_date" in self.env["account.move.line"]._fields:
                line_vals["deferred_start_date"] = deferred_start
                if "deferred_end_date" in self.env["account.move.line"]._fields:
                    line_vals["deferred_end_date"] = deferred_start + timedelta(days=30)
            inv = self.env["account.move"].sudo().create({
                "move_type": "out_invoice",
                "partner_id": so.partner_id.id,
                "company_id": self.company.id,
                "journal_id": self.sale_journal.id,
                "invoice_origin": so.name,
                "invoice_date": odoo_fields.Date.today(),
                "invoice_line_ids": [Command.create(line_vals)],
            })
            if post:
                target = inv.with_context(**(ctx or {})) if ctx else inv
                target.action_post()
                self._run_postcommit()
            return inv

        def _make_initial_delivery(self, so, inv):
            return self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": so.partner_id.id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "origin": f"{so.name} (Subscription Renewal - {inv.name})",
                "monta_pushed": True,
                "monta_push_state": "sent",
                "monta_webshop_order_id": so.name,
                "monta_renewal_invoice_id": inv.id,
                "monta_renewal_period_start": date(2026, 12, 1),
            })

        def _post_initial_invoice_and_delivery(self, so):
            """Post a real first invoice (getting a real sequence name) and attach its initial delivery."""
            inv0 = self._make_invoice(so, deferred_start=date(2026, 12, 1))
            inv0.action_post()
            self._run_postcommit()
            p0 = self._make_initial_delivery(so, inv0)
            inv0.sudo().write({"monta_coffee_skipped": False, "monta_coffee_skip_reason": False})
            return inv0, p0

        def test_real_01_cron_recurring_with_fake_mollie_and_one_payment_one_delivery(self):
            """
            Test the renewal run through _cron_recurring_create_invoice() itself with a
            fake Mollie class writing last_payment_id / mollie_last_payment_status /
            mollie_last_charged_date, plus Change B (one payment, one delivery) and
            Correction 5 (old date factual note).
            Safe whether or not the real Mollie module is installed on the DB.
            """
            so = self._make_sub_so("QA-S4-CRON")
            self._post_initial_invoice_and_delivery(so)

            so_cls = type(self.env["sale.order"])
            today = odoo_fields.Date.today()
            has_real_mollie_fields = all(
                f in so_cls._fields
                for f in ("last_payment_id", "mollie_last_payment_status", "mollie_last_charged_date")
            )
            mollie_state = {
                "last_payment_id": "tr_odoo_001",
                "mollie_last_payment_status": "paid",
                "mollie_last_charged_date": today,
            }
            created_invoices = []

            class FakeMollieModule:
                """Fake Mollie module that writes the 3 fields on the order before super()."""
                def __init__(self, charge_specs):
                    self.charge_specs = charge_specs

                def run_charge(self, order_rec):
                    spec = self.charge_specs.get(order_rec.id)
                    if not spec:
                        return
                    pay_id, pay_status, pay_date = spec
                    if has_real_mollie_fields:
                        order_rec.sudo().write({
                            "last_payment_id": pay_id,
                            "mollie_last_payment_status": pay_status,
                            "mollie_last_charged_date": pay_date,
                        })
                    else:
                        mollie_state["last_payment_id"] = pay_id
                        mollie_state["mollie_last_payment_status"] = pay_status
                        mollie_state["mollie_last_charged_date"] = pay_date

            fake_mollie = FakeMollieModule({so.id: ("tr_odoo_001", "paid", today)})

            def fake_base_create_recurring(order_self, *args, **kwargs):
                self.assertTrue(
                    order_self.env.context.get("monta_renewal_run"),
                    "_cron_recurring_create_invoice must pass monta_renewal_run=True to _post()",
                )
                # Fake Mollie charges first and writes the three fields on the order
                fake_mollie.run_charge(so)
                inv_a = self._make_invoice(so, deferred_start=date(2027, 1, 15))
                inv_a.with_context(order_self.env.context).action_post()
                created_invoices.append(inv_a)
                # Second invoice same day while Mollie skips second charge (same last_payment_id)
                inv_b = self._make_invoice(so, deferred_start=date(2027, 2, 15))
                inv_b.with_context(order_self.env.context).action_post()
                created_invoices.append(inv_b)
                return inv_a | inv_b

            # Neutralize any real third-party Mollie override in MRO so real Mollie API is never called
            extra_patches = []
            for base in so_cls.__mro__:
                if "_cron_recurring_create_invoice" in base.__dict__:
                    mod = getattr(base, "__module__", "") or ""
                    if "mollie" in mod.lower():
                        def _passthrough(s, *a, _base=base, **kw):
                            return super(_base, s)._cron_recurring_create_invoice(*a, **kw)
                        extra_patches.append(patch.object(base, "_cron_recurring_create_invoice", _passthrough))

            if not has_real_mollie_fields:
                patched_fields = dict(so_cls._fields)
                for fname in ("last_payment_id", "mollie_last_payment_status", "mollie_last_charged_date"):
                    patched_fields[fname] = True
                extra_patches.extend([
                    patch.object(so_cls, "_fields", patched_fields),
                    patch.object(so_cls, "last_payment_id", property(lambda s: mollie_state["last_payment_id"]), create=True),
                    patch.object(so_cls, "mollie_last_payment_status", property(lambda s: mollie_state["mollie_last_payment_status"]), create=True),
                    patch.object(so_cls, "mollie_last_charged_date", property(lambda s: mollie_state["mollie_last_charged_date"]), create=True),
                ])

            extra_patches.extend([
                patch.object(
                    type(self.env["account.move"]),
                    "_monta_check_mollie_mandate_detail",
                    return_value=(True, None),
                ),
                patch.object(so_cls, "_create_recurring_invoice", autospec=True, side_effect=fake_base_create_recurring),
            ])

            for p in extra_patches:
                p.start()
                self.addCleanup(p.stop)

            # Execute real sale.order._cron_recurring_create_invoice()!
            self.env["sale.order"]._cron_recurring_create_invoice()
            self._run_postcommit()

            picks = self.env["stock.picking"].sudo().search([
                ("sale_id", "=", so.id),
                ("picking_type_code", "=", "outgoing"),
            ], order="id asc")
            self.assertEqual(len(picks), 2, "Only ONE renewal delivery for one payment ID")
            self.assertEqual(picks[1].monta_mollie_payment_id, "tr_odoo_001")
            self.assertTrue(picks[1].monta_pushed)
            self.assertFalse(created_invoices[0].monta_coffee_skipped)
            self.assertTrue(created_invoices[1].monta_coffee_skipped)
            self.assertIn("tr_odoo_001", created_invoices[1].monta_coffee_skip_reason)

            # Correction 5: old date from last month -> factual note, never "refused"
            fake_mollie.charge_specs = {so.id: ("tr_old_oct", "paid", date(2026, 10, 22))}
            fake_mollie.run_charge(so)
            inv_old = self._make_invoice(so, deferred_start=date(2027, 3, 15))
            inv_old.with_context(monta_renewal_run=True).action_post()
            self._run_postcommit()
            self.assertTrue(inv_old.monta_coffee_skipped)
            self.assertIn("No Mollie charge today. Last charge: 2026-10-22, paid.", inv_old.monta_coffee_skip_reason)
            self.assertNotIn("refused", inv_old.monta_coffee_skip_reason.lower())

        def test_real_02_corrections_1_2_3_4_checkout_extra_button_and_service_only(self):
            # Correction 1: First delivery rejects 'pending' transaction, accepts 'done'
            so_chk = self._make_sub_so("QA-S4-CHK")
            inv_chk = self._make_invoice(so_chk, deferred_start=date(2027, 1, 1))
            if "payment.transaction" in self.env and "transaction_ids" in so_chk._fields:
                provider = self.env["payment.provider"].sudo().search([], limit=1)
                if provider:
                    pm = self.env["payment.method"].sudo().search([], limit=1)
                    tx_vals = {
                        "reference": "QA-S4-TX-PEND",
                        "provider_id": provider.id,
                        "amount": 20.0,
                        "currency_id": self.company.currency_id.id,
                        "partner_id": self.partner.id,
                        "state": "pending",
                        "sale_order_ids": [Command.set([so_chk.id])],
                    }
                    if pm and "payment_method_id" in self.env["payment.transaction"]._fields:
                        tx_vals["payment_method_id"] = pm.id
                    self.env["payment.transaction"].sudo().create(tx_vals)
                    inv_chk.action_post()
                    self._run_postcommit()
                    self.assertTrue(inv_chk.monta_coffee_skipped, "Pending checkout tx must NOT send coffee")
                    self.assertIn("pending", inv_chk.monta_coffee_skip_reason)

                    so_done = self._make_sub_so("QA-S4-CHKDONE")
                    tx_vals_done = dict(
                        tx_vals,
                        reference="QA-S4-TX-DONE",
                        state="done",
                        sale_order_ids=[Command.set([so_done.id])],
                    )
                    self.env["payment.transaction"].sudo().create(tx_vals_done)
                    inv_done = self._make_invoice(so_done, deferred_start=date(2027, 1, 1), post=True)
                    self.assertFalse(inv_done.monta_coffee_skipped)
                    self.assertEqual(
                        self.env["stock.picking"].sudo().search_count([
                            ("sale_id", "=", so_done.id),
                            ("picking_type_code", "=", "outgoing"),
                        ]),
                        1,
                    )

            # Correction 4: Service-only invoice -> no delivery, no note, not on list
            so_svc = self._make_sub_so("QA-S4-SVC")
            msgs_before = len(so_svc.message_ids)
            inv_svc = self._make_invoice(so_svc, product=self.service_product, deferred_start=date(2027, 1, 15), post=True)
            self.assertFalse(inv_svc.monta_coffee_skipped)
            self.assertEqual(len(so_svc.message_ids), msgs_before, "No log note for service-only invoice")
            self.assertFalse(inv_svc.monta_can_send_coffee)
            with self.assertRaises(UserError):
                inv_svc.action_monta_send_coffee()

            # Corrections 2 & 3: Button without deferred_start_date -> -EXTRA1, second click refused
            so_btn = self._make_sub_so("QA-S4-BTN")
            self._post_initial_invoice_and_delivery(so_btn)

            inv_nodate = self._make_invoice(so_btn, deferred_start=False, post=True)
            self.assertTrue(inv_nodate.monta_coffee_skipped)
            self.assertTrue(inv_nodate.monta_can_send_coffee)
            self.assertTrue(inv_nodate.monta_send_coffee_as_extra)

            inv_nodate.action_monta_send_coffee()
            self._run_postcommit()
            extra_pick = self.env["stock.picking"].sudo().search([
                ("monta_renewal_invoice_id", "=", inv_nodate.id),
            ], limit=1)
            self.assertTrue(extra_pick)
            self.assertTrue(extra_pick.monta_is_extra_delivery)
            self.assertEqual(extra_pick.monta_webshop_order_id, "QA-S4-BTN-EXTRA1")
            self.assertTrue(extra_pick.monta_pushed)
            self.assertFalse(inv_nodate.monta_coffee_skipped)

            with self.assertRaises(UserError) as ctx_dup:
                inv_nodate.action_monta_send_coffee()
            self.assertIn(extra_pick.name, str(ctx_dup.exception))
            self.assertIn("To send it again, duplicate that delivery and mark it as extra.", str(ctx_dup.exception))

        def test_real_03_correction6_ship_without_mollie_acl_tracking_and_views(self):
            so = self._make_sub_so("QA-S4-ACL")
            inv_last = self._make_invoice(so, deferred_start=date(2027, 1, 15), post=True)
            # Field has tracking=True
            self.assertTrue(self.env["sale.order"]._fields["monta_ship_without_mollie"].tracking)

            # Regular salesperson cannot edit
            with self.assertRaises(AccessError):
                so.with_user(self.salesperson).write({"monta_ship_without_mollie": True})

            # Sales Manager CAN edit
            so.with_user(self.sales_manager).write({"monta_ship_without_mollie": True})
            self.assertTrue(so.monta_ship_without_mollie)

            # Monta Admin CAN edit
            so.with_user(self.monta_admin).write({"monta_ship_without_mollie": False})
            self.assertFalse(so.monta_ship_without_mollie)

            # Last invoice & payment status computed cleanly for mandate list
            so.invalidate_recordset(["monta_last_invoice_id", "monta_last_invoice_payment_state"])
            self.assertEqual(so.monta_last_invoice_id.id, inv_last.id)
            self.assertEqual(so.monta_last_invoice_payment_state, inv_last.payment_state)

            # Views & server actions exist and return valid act_window dicts
            act_inv = self.env["account.move"].action_open_invoices_without_coffee()
            self.assertEqual(act_inv["res_model"], "account.move")
            act_sub = self.env["sale.order"].action_open_subscriptions_without_mandate()
            self.assertEqual(act_sub["res_model"], "sale.order")


if __name__ == "__main__":
    unittest.main(verbosity=2)
