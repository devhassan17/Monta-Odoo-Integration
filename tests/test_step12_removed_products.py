# -*- coding: utf-8 -*-
"""
Standalone pure-Python unit tests for Monta Integration 1.4.01:
Block removed products in renewal deliveries & last pre-send invoice checks.
Runs cleanly without Odoo installed, directly exercising the real production methods in
models/monta_subscription_sync.py and models/stock_picking.py.
"""
try:
    import odoo as _odoo  # noqa: F401
    _HAS_REAL_ODOO = hasattr(_odoo, "release")
except ImportError:
    _HAS_REAL_ODOO = False

if not _HAS_REAL_ODOO:
    import importlib.util
    import os
    import sys
    import types
    import unittest

    ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    def _ensure_stub_odoo():
        if "odoo" in sys.modules and hasattr(sys.modules["odoo"], "fields"):
            return
        odoo_mod = types.ModuleType("odoo")
        api_mod = types.ModuleType("odoo.api")
        fields_mod = types.ModuleType("odoo.fields")
        models_mod = types.ModuleType("odoo.models")
        exc_mod = types.ModuleType("odoo.exceptions")
        tools_mod = types.ModuleType("odoo.tools")

        api_mod.model = lambda fn: fn
        api_mod.depends = lambda *a, **kw: (lambda fn: fn)
        api_mod.constrains = lambda *a, **kw: (lambda fn: fn)
        api_mod.onchange = lambda *a, **kw: (lambda fn: fn)

        class _Field:
            def __init__(self, *a, **kw):
                self.args = a
                self.kwargs = kw

        for fname in ("Boolean", "Char", "Integer", "Float", "Text", "Html", "Date", "Datetime", "Selection", "Many2one", "One2many", "Many2many", "Monetary"):
            setattr(fields_mod, fname, _Field)

        class _Model:
            pass

        models_mod.Model = _Model
        models_mod.AbstractModel = _Model
        models_mod.TransientModel = _Model

        class AccessError(Exception):
            pass

        class UserError(Exception):
            pass

        class ValidationError(Exception):
            pass

        exc_mod.AccessError = AccessError
        exc_mod.UserError = UserError
        exc_mod.ValidationError = ValidationError
        tools_mod.html_escape = lambda s: str(s or "")

        odoo_mod.api = api_mod
        odoo_mod.fields = fields_mod
        odoo_mod.models = models_mod
        odoo_mod.exceptions = exc_mod
        odoo_mod.tools = tools_mod
        odoo_mod.SUPERUSER_ID = 1
        odoo_mod._ = lambda s, *a, **kw: s

        sys.modules["odoo"] = odoo_mod
        sys.modules["odoo.api"] = api_mod
        sys.modules["odoo.fields"] = fields_mod
        sys.modules["odoo.models"] = models_mod
        sys.modules["odoo.exceptions"] = exc_mod
        sys.modules["odoo.tools"] = tools_mod

    def _load_real_modules():
        _ensure_stub_odoo()
        pkg_name = "monta_v1401_pkg"
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [ROOT_DIR]
            sys.modules[pkg_name] = pkg
        for sub in ("utils", "models", "services"):
            full = f"{pkg_name}.{sub}"
            if full not in sys.modules:
                m = types.ModuleType(full)
                m.__path__ = [os.path.join(ROOT_DIR, sub)]
                sys.modules[full] = m

        def _load(mod_rel, name):
            full = f"{pkg_name}.{name}"
            if full in sys.modules:
                return sys.modules[full]
            spec = importlib.util.spec_from_file_location(full, os.path.join(ROOT_DIR, mod_rel))
            mod = importlib.util.module_from_spec(spec)
            sys.modules[full] = mod
            spec.loader.exec_module(mod)
            return mod

        _load("utils/html_markup.py", "utils.html_markup")
        _load("utils/sku.py", "utils.sku")
        _load("utils/pack.py", "utils.pack")
        sp_mod = _load("models/stock_picking.py", "models.stock_picking")
        sub_mod = _load("models/monta_subscription_sync.py", "models.monta_subscription_sync")
        return sp_mod, sub_mod

    RealSPMod, RealSubMod = _load_real_modules()

    class _DummySavepoint:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _DummyCr:
        def savepoint(self):
            return _DummySavepoint()

        def execute(self, *a, **kw):
            return None

    class _DummyCurrency:
        def round(self, amount):
            return round(float(amount or 0.0), 2)

        def is_zero(self, amount):
            return abs(self.round(amount)) < 1e-6

    class _DummyUom:
        def __init__(self, uid, name, factor_inv=1.0):
            self.id = uid
            self.name = name
            self.factor_inv = float(factor_inv)

        def _compute_quantity(self, qty, to_uom, round=True, rounding_method="HALF-UP"):
            # Base unit is factor_inv == 1.0
            res = float(qty) * self.factor_inv / float(to_uom.factor_inv)
            return res

    class _DummyProduct:
        _name = "product.product"

        def __init__(self, pid, name, sku, ptype="product", uom=None):
            self.id = pid
            self.name = name
            self.display_name = name
            self.monta_sku = sku
            self.default_code = sku
            self.barcode = False
            self.seller_ids = []
            self.product_tmpl_id = types.SimpleNamespace(id=pid * 10, default_code=sku, pack_line_ids=False)
            self.type = ptype
            self.uom_id = uom or _DummyUom(1, "Units", 1.0)

    class _DummyRec:
        def __init__(self, env, **kw):
            self.env = env
            self._messages = []
            for k, v in kw.items():
                setattr(self, k, v)

        def sudo(self):
            return self

        def ensure_one(self):
            return self

        def write(self, vals):
            for k, v in vals.items():
                setattr(self, k, v)
            return True

        def message_post(self, **kw):
            self._messages.append(types.SimpleNamespace(**kw))
            return self._messages[-1]

        @property
        def message_ids(self):
            return list(self._messages)

    class _DummyBomModel:
        def __init__(self):
            self._boms = {}  # prod_id -> bom

        def _bom_find(self, product=None, company_id=None):
            return self._boms.get(product.id, False) if product else False

        def search(self, domain, **kw):
            return False

    class _DummyPicking(_DummyRec):
        _name = "stock.picking"
        _fields = {
            "monta_renewal_check_note_key": True,
            "monta_push_first_failed_at": True,
            "monta_ticket_id": True,
            "monta_ticket_kind": True,
            "monta_ticket_last_reason": True,
        }

        def _monta_is_renewal_picking(self):
            return RealSPMod.StockPicking._monta_is_renewal_picking(self)

        def _monta_resolve_picking_invoice(self, so=None):
            return self.monta_renewal_invoice_id

        def _monta_delivery_label(self):
            return "Subscription delivery" if self._monta_is_renewal_picking() else "Delivery"

        def _monta_record_push_error(self, *a, **kw):
            return RealSPMod.StockPicking._monta_record_push_error(self, *a, **kw)

        def _monta_create_support_ticket(self, kind=None, reason=None, action_hint=None, details=None, **kw):
            # Mirror real per-delivery dedup on (monta_ticket_kind, monta_ticket_last_reason)
            if self.monta_ticket_id and self.monta_ticket_kind == kind and self.monta_ticket_last_reason == reason:
                return self.monta_ticket_id
            self.env._tickets.append({"kind": kind, "reason": reason, "hint": action_hint, "details": details})
            tid = len(self.env._tickets)
            self.monta_ticket_id = tid
            self.monta_ticket_kind = kind
            self.monta_ticket_last_reason = reason
            return tid

    class _DummyEnv(dict):
        def __init__(self, has_removed_field=True):
            super().__init__()
            self.cr = _DummyCr()
            self.user = types.SimpleNamespace(id=2, partner_id=types.SimpleNamespace(id=20), sudo=lambda: self.user)
            self._tickets = []
            self._boms = _DummyBomModel()
            sol_fields = {"x_moyee_is_removed": True} if has_removed_field else {}
            self["sale.order.line"] = types.SimpleNamespace(_fields=sol_fields)
            self["mrp.bom"] = self._boms
            self["monta.order.status"] = types.SimpleNamespace(
                sudo=lambda: types.SimpleNamespace(
                    upsert_for_renewal=lambda *a, **kw: None,
                    upsert_for_order=lambda *a, **kw: None,
                )
            )
            self["monta.confirmation.retry"] = types.SimpleNamespace(
                sudo=lambda: types.SimpleNamespace(
                    mark_resolved=lambda *a, **kw: None,
                )
            )

    class TestStep12RemovedProductsUnit(unittest.TestCase):
        def setUp(self):
            self.env = _DummyEnv(has_removed_field=True)
            self.uom_unit = _DummyUom(1, "Units", 1.0)
            self.uom_box6 = _DummyUom(2, "Box of 6", 6.0)
            self.curr = _DummyCurrency()
            self.company = types.SimpleNamespace(id=1)

            self.prod_a = _DummyProduct(101, "Coffee A", "TEST-SKU-A", uom=self.uom_unit)
            self.prod_b = _DummyProduct(102, "Coffee B", "TEST-SKU-B", uom=self.uom_unit)
            self.micro_sub = _DummyProduct(103, "Microlot Sub", "TEST-MICRO-1", uom=self.uom_unit)
            self.micro_ship = _DummyProduct(104, "Microlot Harvest", "TEST-MICRO-1", uom=self.uom_unit)
            self.kit = _DummyProduct(200, "Coffee Kit", "", uom=self.uom_unit)  # Kit with NO own SKU
            self.comp1 = _DummyProduct(201, "Kit Comp 1", "TEST-KIT-C1", uom=self.uom_unit)
            self.comp2 = _DummyProduct(202, "Kit Comp 2", "TEST-KIT-C2", uom=self.uom_unit)

            bom = types.SimpleNamespace(
                id=50,
                type="phantom",
                product_id=self.kit,
                product_tmpl_id=self.kit.product_tmpl_id,
                product_qty=1.0,
                product_uom_id=self.uom_unit,
                bom_line_ids=[
                    types.SimpleNamespace(id=501, product_id=self.comp1, product_qty=2.0, product_uom_id=self.uom_unit),
                    types.SimpleNamespace(id=502, product_id=self.comp2, product_qty=1.0, product_uom_id=self.uom_unit),
                ],
                explode=lambda variant, qty, picking_type=False: (
                    [
                        (types.SimpleNamespace(product_id=self.comp1, product_uom_id=self.uom_unit), {"qty": 2.0 * qty}),
                        (types.SimpleNamespace(product_id=self.comp2, product_uom_id=self.uom_unit), {"qty": 1.0 * qty}),
                    ],
                    [],
                ),
            )
            bom.bom_line_ids[0].bom_id = bom
            bom.bom_line_ids[1].bom_id = bom
            self.bom = bom
            self.env._boms._boms[self.kit.id] = bom

        def _make_sl(self, slid, prod, qty=1.0, removed=False, reward=False):
            return types.SimpleNamespace(
                id=slid,
                product_id=prod,
                product_uom_qty=qty,
                x_moyee_is_removed=removed,
                is_reward_line=reward,
                reward_id=False,
                sudo=lambda: sl,
            ) if False else _DummyRec(
                self.env,
                id=slid,
                product_id=prod,
                product_uom_qty=qty,
                x_moyee_is_removed=removed,
                is_reward_line=reward,
                reward_id=False,
            )

        def _make_inv(self, inv_id, name, lines):
            return _DummyRec(
                self.env,
                id=inv_id,
                name=name,
                currency_id=self.curr,
                invoice_line_ids=lines,
                monta_renewal_note_keys="",
                _fields={"monta_renewal_note_keys": True},
            )

        def _make_inv_line(self, prod, qty=1.0, price_total=15.0, price_unit=15.0, discount=0.0, uom=None, sale_lines=None, reward=False):
            return _DummyRec(
                self.env,
                product_id=prod,
                quantity=qty,
                price_total=price_total,
                price_unit=price_unit,
                discount=discount,
                product_uom_id=uom or prod.uom_id,
                sale_line_ids=sale_lines or [],
                is_reward_line=reward,
                reward_id=False,
            )

        def _make_picking(self, so, inv, moves, extra=False, ptype="outgoing", origin=None):
            return _DummyPicking(
                self.env,
                id=900,
                name="WH/OUT/900",
                company_id=self.company,
                sale_id=so,
                picking_type_code=ptype,
                origin=origin or f"{so.name} (Subscription Renewal - {inv.name if inv else 'Renewal'})",
                monta_renewal_invoice_id=inv,
                monta_is_extra_delivery=extra,
                monta_pushed=False,
                monta_push_state=False,
                monta_push_error=False,
                monta_renewal_check_note_key="",
                monta_ticket_id=0,
                monta_ticket_kind="",
                monta_ticket_last_reason="",
                move_ids=moves,
            )

        def _make_move(self, prod, qty=1.0, uom=None, sl=None, bom_line=None, state="assigned"):
            return _DummyRec(
                self.env,
                product_id=prod,
                product_uom_qty=qty,
                product_uom=uom or prod.uom_id,
                sale_line_id=sl,
                bom_line_id=bom_line,
                state=state,
            )

        def test_01_free_paid_price_total_100pct_discount_and_removed_helpers(self):
            sl_rem = self._make_sl(1, self.prod_a, removed=True)
            sl_ok = self._make_sl(2, self.prod_a, removed=False)
            inv = self._make_inv(1, "INV/1", [])

            # Free via price_unit=0
            l_zero = self._make_inv_line(self.prod_a, qty=1.0, price_total=0.0, price_unit=0.0, sale_lines=[sl_ok])
            self.assertEqual(RealSubMod._monta_invoice_line_free_paid(inv, l_zero), (True, False))

            # Free via 100% discount (unit price 20, price_total 0)
            l_disc100 = self._make_inv_line(self.prod_a, qty=1.0, price_total=0.0, price_unit=20.0, discount=100.0, sale_lines=[sl_ok])
            self.assertEqual(RealSubMod._monta_invoice_line_free_paid(inv, l_disc100), (True, False))

            # Paid line
            l_paid = self._make_inv_line(self.prod_a, qty=1.0, price_total=20.0, price_unit=20.0, sale_lines=[sl_rem])
            self.assertEqual(RealSubMod._monta_invoice_line_free_paid(inv, l_paid), (False, True))

            # Removed only when ALL linked sale lines are removed
            l_mixed = self._make_inv_line(self.prod_a, qty=1.0, price_total=0.0, sale_lines=[sl_rem, sl_ok])
            self.assertFalse(RealSubMod._monta_renewal_line_is_removed(self.env, l_mixed, from_invoice=True))
            l_all_rem = self._make_inv_line(self.prod_a, qty=1.0, price_total=0.0, sale_lines=[sl_rem])
            self.assertTrue(RealSubMod._monta_renewal_line_is_removed(self.env, l_all_rem, from_invoice=True))

            # Without x_moyee_is_removed field: always False
            env_no_field = _DummyEnv(has_removed_field=False)
            self.assertFalse(RealSubMod._monta_renewal_line_is_removed(env_no_field, l_all_rem, from_invoice=True))
            self.assertFalse(RealSubMod._monta_renewal_line_is_removed(env_no_field, sl_rem, from_invoice=False))

        def test_02_note_dedup_on_invoice_prevents_double_notes(self):
            so = _DummyRec(self.env, id=10, name="SUB/001")
            inv = self._make_inv(10, "INV/10", [])
            self.assertTrue(RealSubMod._monta_post_renewal_note_once(so, inv, "all_removed", "No delivery created"))
            self.assertFalse(RealSubMod._monta_post_renewal_note_once(so, inv, "all_removed", "No delivery created"))
            self.assertEqual(len(so.message_ids), 1)
            # Different note_key still posts once
            self.assertTrue(RealSubMod._monta_post_renewal_note_once(so, inv, "free_line", "Free product in renewal: TEST-SKU-A x 1. Please check."))
            self.assertFalse(RealSubMod._monta_post_renewal_note_once(so, inv, "free_line", "Free product in renewal: TEST-SKU-A x 1. Please check."))
            self.assertEqual(len(so.message_ids), 2)

        def test_03_presend_blocks_free_removed_and_allows_paid_removed(self):
            so = _DummyRec(self.env, id=11, name="SUB/011")
            sl_rem_free = self._make_sl(11, self.prod_a, qty=1.0, removed=True)
            sl_rem_paid = self._make_sl(12, self.prod_b, qty=2.0, removed=True)
            inv = self._make_inv(11, "INV/11", [
                self._make_inv_line(self.prod_a, qty=1.0, price_total=0.0, price_unit=0.0, sale_lines=[sl_rem_free]),
                self._make_inv_line(self.prod_b, qty=2.0, price_total=30.0, price_unit=15.0, sale_lines=[sl_rem_paid]),
            ])

            # Paid removed line ONLY -> ALLOWED (not blocked!)
            pk_paid = self._make_picking(so, inv, [self._make_move(self.prod_b, qty=2.0, sl=sl_rem_paid)])
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_paid, so))

            # Paid removed line raised above paid invoice qty (3 > 2) -> BLOCKED!
            pk_paid_over = self._make_picking(so, inv, [self._make_move(self.prod_b, qty=3.0, sl=sl_rem_paid)])
            res_over = RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_paid_over, so)
            self.assertIsNotNone(res_over)
            self.assertIn("TEST-SKU-B", res_over["error_msg"])
            self.assertIn("3", res_over["error_msg"])
            self.assertIn("2", res_over["error_msg"])

            # Free removed line -> BLOCKED!
            pk_free = self._make_picking(so, inv, [self._make_move(self.prod_a, qty=1.0, sl=sl_rem_free)])
            res_free = RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_free, so)
            self.assertIsNotNone(res_free)
            self.assertIn("TEST-SKU-A", res_free["error_msg"])
            self.assertIn("invoice 0", res_free["error_msg"])

            # Manual unlinked move for a free removed line SKU -> ALSO blocked (free removed invoice line counts as 0)
            pk_unlinked = self._make_picking(so, inv, [self._make_move(self.prod_a, qty=1.0, sl=None)])
            self.assertIsNotNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_unlinked, so))

        def test_04_presend_second_push_dedup_ticket_and_note_then_fixed_passes(self):
            so = _DummyRec(self.env, id=12, name="SUB/012")
            sl = self._make_sl(20, self.prod_a, qty=2.0, removed=False)
            inv = self._make_inv(12, "INV/12", [
                self._make_inv_line(self.prod_a, qty=2.0, price_total=30.0, sale_lines=[sl]),
            ])
            move = self._make_move(self.prod_a, qty=5.0, sl=sl)
            pk = self._make_picking(so, inv, [move])

            # Push 1 -> blocked, 1 ticket, 1 note on SO & picking
            m1 = RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk, so)
            self.assertIsNotNone(m1)
            RealSPMod.StockPicking._monta_handle_renewal_invoice_mismatch(pk, so, "SUB/012-20270101", True, m1, smart_errors=True)
            self.assertEqual(len(self.env._tickets), 1)
            self.assertEqual(len(so.message_ids), 1)
            self.assertEqual(len(pk.message_ids), 1)

            # Push 2 without correction -> NO second ticket, NO second note
            m2 = RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk, so)
            self.assertIsNotNone(m2)
            RealSPMod.StockPicking._monta_handle_renewal_invoice_mismatch(pk, so, "SUB/012-20270101", True, m2, smart_errors=True)
            self.assertEqual(len(self.env._tickets), 1)
            self.assertEqual(len(so.message_ids), 1)
            self.assertEqual(len(pk.message_ids), 1)

            # Employee fixes qty 5 -> 2 -> check passes!
            move.product_uom_qty = 2.0
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk, so))

        def test_05_presend_kits_microlot_uom_negative_lines_and_multi_so(self):
            so = _DummyRec(self.env, id=13, name="SUB/013")

            # Kit: exploded phantom BoM moves (2 kits = 4 comp1 + 2 comp2) -> PASS when equal, BLOCK when 1 comp raised
            sl_kit = self._make_sl(30, self.kit, qty=2.0)
            inv_kit = self._make_inv(13, "INV/KIT", [
                self._make_inv_line(self.kit, qty=2.0, price_total=40.0, sale_lines=[sl_kit]),
            ])
            m_c1 = self._make_move(self.comp1, qty=4.0, sl=sl_kit, bom_line=self.bom.bom_line_ids[0])
            m_c2 = self._make_move(self.comp2, qty=2.0, sl=sl_kit, bom_line=self.bom.bom_line_ids[1])
            pk_kit = self._make_picking(so, inv_kit, [m_c1, m_c2])
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_kit, so))

            m_c1.product_uom_qty = 5.0  # implies 2.5 kits > 2
            res_kit_over = RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_kit, so)
            self.assertIsNotNone(res_kit_over)
            self.assertIn("2.5", res_kit_over["error_msg"])

            # Unexploded kit move -> PASS when equal
            pk_kit_unexp = self._make_picking(so, inv_kit, [self._make_move(self.kit, qty=2.0, sl=sl_kit)])
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_kit_unexp, so))

            # Microlot swap (different product, same SKU) both with and without sale_line_id
            sl_mic = self._make_sl(31, self.micro_sub, qty=2.0)
            inv_mic = self._make_inv(14, "INV/MIC", [
                self._make_inv_line(self.micro_sub, qty=2.0, price_total=36.0, sale_lines=[sl_mic]),
            ])
            pk_mic_sl = self._make_picking(so, inv_mic, [self._make_move(self.micro_ship, qty=2.0, sl=sl_mic)])
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_mic_sl, so))
            pk_mic_sku = self._make_picking(so, inv_mic, [self._make_move(self.micro_ship, qty=2.0, sl=None)])
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_mic_sku, so))
            # Stacked manual move + linked move exceeds SKU total -> BLOCKED
            pk_mic_stack = self._make_picking(so, inv_mic, [
                self._make_move(self.micro_ship, qty=2.0, sl=sl_mic),
                self._make_move(self.micro_ship, qty=1.0, sl=None),
            ])
            self.assertIsNotNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_mic_stack, so))

            # Other UoM (2 Boxes of 6 = 12 Units) + negative invoice line counts as 0
            sl_uom = self._make_sl(32, self.prod_a, qty=2.0)
            inv_uom = self._make_inv(15, "INV/UOM", [
                self._make_inv_line(self.prod_a, qty=2.0, price_total=120.0, uom=self.uom_box6, sale_lines=[sl_uom]),
                self._make_inv_line(self.prod_b, qty=-2.0, price_total=-30.0, uom=self.uom_unit),
            ])
            pk_uom_ok = self._make_picking(so, inv_uom, [self._make_move(self.prod_a, qty=12.0, uom=self.uom_unit, sl=sl_uom)])
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_uom_ok, so))
            pk_uom_over = self._make_picking(so, inv_uom, [self._make_move(self.prod_a, qty=13.0, uom=self.uom_unit, sl=sl_uom)])
            self.assertIsNotNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_uom_over, so))
            # Shipping prod_b when only a negative invoice line exists -> BLOCKED (negative counts as 0)
            pk_neg = self._make_picking(so, inv_uom, [self._make_move(self.prod_b, qty=1.0, uom=self.uom_unit)])
            self.assertIsNotNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_neg, so))

            # Extra delivery, return, normal order, and missing invoice -> NOT blocked
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(
                self._make_picking(so, inv_uom, [self._make_move(self.prod_a, qty=99.0)], extra=True), so
            ))
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(
                self._make_picking(so, inv_uom, [self._make_move(self.prod_a, qty=99.0)], ptype="incoming"), so
            ))
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(
                self._make_picking(so, None, [self._make_move(self.prod_a, qty=99.0)], origin="S00099"), so
            ))
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(
                self._make_picking(so, None, [self._make_move(self.prod_a, qty=99.0)]), so
            ))

            # Combined invoice with 2 sale orders: checks move.sale_line_id from SO2 too
            sl_so1 = self._make_sl(41, self.prod_a, qty=1.0, removed=False)
            sl_so2_rem = self._make_sl(42, self.prod_b, qty=1.0, removed=True)
            inv_2so = self._make_inv(16, "INV/2SO", [
                self._make_inv_line(self.prod_a, qty=1.0, price_total=15.0, sale_lines=[sl_so1]),
                self._make_inv_line(self.prod_b, qty=1.0, price_total=0.0, price_unit=0.0, sale_lines=[sl_so2_rem]),
            ])
            pk_2so_ok = self._make_picking(so, inv_2so, [self._make_move(self.prod_a, qty=1.0, sl=sl_so1)])
            self.assertIsNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_2so_ok, so))
            pk_2so_bad = self._make_picking(so, inv_2so, [
                self._make_move(self.prod_a, qty=1.0, sl=sl_so1),
                self._make_move(self.prod_b, qty=1.0, sl=sl_so2_rem),
            ])
            self.assertIsNotNone(RealSPMod.StockPicking._monta_check_renewal_against_invoice(pk_2so_bad, so))


    if __name__ == "__main__":
        unittest.main()

