# -*- coding: utf-8 -*-
"""
Step 1 (Issue 3) — Parcel Status Sync Tests.

Runs BOTH:
  1. Locally via `python3 -m unittest -v tests/test_step1_parcel_status.py`
     (exercising the real MontaStatusNormalizer, MontaStatusResolver, and
     models/monta_status_sync.py queue/sync/backfill/commit/cleanup methods
     with mocked HTTP and an in-memory Odoo ORM harness when `odoo` is not
     installed on the developer machine).
  2. Inside Odoo 18 (`odoo-bin --test-enable --test-tags=monta_step1`) via
     `TestStep1ParcelStatusOdoo(TransactionCase)`.

Zero real HTTP calls are ever made.
"""
import importlib
import json
import sys
import types
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

try:
    import requests
except ImportError:
    requests = types.ModuleType("requests")

    class _RequestException(Exception):
        pass

    class _Timeout(_RequestException):
        pass

    class _Session:
        def __init__(self):
            self.auth = None
            self.headers = {}

        def get(self, url, params=None, timeout=None):
            raise RuntimeError("Unmocked HTTP call in test!")

    requests.RequestException = _RequestException
    requests.Timeout = _Timeout
    requests.exceptions = types.SimpleNamespace(
        RequestException=_RequestException,
        Timeout=_Timeout,
    )
    requests.Session = _Session
    sys.modules["requests"] = requests

try:
    import odoo  # noqa: F401
    HAS_ODOO = hasattr(odoo, "release")
except ImportError:
    HAS_ODOO = False


# ==============================================================================
# Lightweight In-Memory Odoo ORM Shim (active ONLY when `odoo` is not installed)
# ==============================================================================
def _ensure_local_odoo_shim():
    if "odoo" in sys.modules:
        return

    odoo_mod = types.ModuleType("odoo")
    api_mod = types.ModuleType("odoo.api")
    fields_mod = types.ModuleType("odoo.fields")
    models_mod = types.ModuleType("odoo.models")
    tools_mod = types.ModuleType("odoo.tools")
    exc_mod = types.ModuleType("odoo.exceptions")

    class AccessError(Exception):
        pass

    class UserError(Exception):
        pass

    class ValidationError(Exception):
        pass

    exc_mod.AccessError = AccessError
    exc_mod.UserError = UserError
    exc_mod.ValidationError = ValidationError

    api_mod.model = lambda fn: fn
    api_mod.depends = lambda *a, **kw: (lambda fn: fn)
    api_mod.constrains = lambda *a, **kw: (lambda fn: fn)
    api_mod.model_create_multi = lambda fn: fn

    class _Field:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fields_mod.Char = _Field
    fields_mod.Text = _Field
    fields_mod.Boolean = _Field
    fields_mod.Integer = _Field
    fields_mod.Float = _Field
    fields_mod.Monetary = _Field
    fields_mod.Date = _Field
    fields_mod.Selection = _Field
    fields_mod.Many2one = _Field
    fields_mod.One2many = _Field
    fields_mod.Many2many = _Field

    class _Datetime(_Field):
        _now_override = None

        @classmethod
        def now(cls):
            return cls._now_override or datetime(2026, 12, 30, 12, 0, 0)

        @staticmethod
        def to_string(dt):
            return dt.strftime("%Y-%m-%d %H:%M:%S") if isinstance(dt, datetime) else str(dt)

        @staticmethod
        def from_string(s):
            return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")

    fields_mod.Datetime = _Datetime

    class _BaseModel:
        _inherit = None
        _name = None

    models_mod.Model = _BaseModel
    models_mod.AbstractModel = _BaseModel
    tools_mod.config = {"test_enable": True}

    odoo_mod.api = api_mod
    odoo_mod.fields = fields_mod
    odoo_mod.models = models_mod
    odoo_mod.tools = tools_mod
    odoo_mod.exceptions = exc_mod
    odoo_mod._ = lambda s, *a, **kw: (s % kw if kw else (s % a if a else s))
    odoo_mod.SUPERUSER_ID = 1

    sys.modules["odoo"] = odoo_mod
    sys.modules["odoo.api"] = api_mod
    sys.modules["odoo.fields"] = fields_mod
    sys.modules["odoo.models"] = models_mod
    sys.modules["odoo.tools"] = tools_mod
    sys.modules["odoo.exceptions"] = exc_mod


_ensure_local_odoo_shim()

# Load the actual production modules from the repository
if "Monta-Odoo-Integration" not in sys.modules:
    import os
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    pkg = types.ModuleType("monta_pkg")
    pkg.__path__ = [repo_root]
    sys.modules["monta_pkg"] = pkg

    services_pkg = types.ModuleType("monta_pkg.services")
    services_pkg.__path__ = [os.path.join(repo_root, "services")]
    sys.modules["monta_pkg.services"] = services_pkg

    models_pkg = types.ModuleType("monta_pkg.models")
    models_pkg.__path__ = [os.path.join(repo_root, "models")]
    sys.modules["monta_pkg.models"] = models_pkg

normalizer_mod = importlib.import_module(
    "odoo.addons.Monta-Odoo-Integration.services.monta_status_normalizer"
    if HAS_ODOO else "monta_pkg.services.monta_status_normalizer"
)
resolver_mod = importlib.import_module(
    "odoo.addons.Monta-Odoo-Integration.services.monta_status_resolver"
    if HAS_ODOO else "monta_pkg.services.monta_status_resolver"
)
sync_mod = importlib.import_module(
    "odoo.addons.Monta-Odoo-Integration.models.monta_status_sync"
    if HAS_ODOO else "monta_pkg.models.monta_status_sync"
)

MontaStatusNormalizer = normalizer_mod.MontaStatusNormalizer
MontaStatusResolver = resolver_mod.MontaStatusResolver
MontaResolverHttpError = resolver_mod.MontaResolverHttpError


# ==============================================================================
# In-Memory Odoo RecordSet Simulator (executes real SaleOrder/StockPicking code)
# ==============================================================================
def _get_dotted(rec_dict, field_path):
    parts = field_path.split(".")
    cur = rec_dict
    for idx, p in enumerate(parts):
        if isinstance(cur, list):
            rest = ".".join(parts[idx:])
            return [_get_dotted(item, rest) for item in cur]
        if isinstance(cur, _SimRecordSet):
            rest = ".".join(parts[idx:])
            return [_get_dotted(r._data, rest) for r in cur]
        if isinstance(cur, dict):
            cur = cur.get(p, False)
        else:
            cur = getattr(cur, p, False)
    return cur


def _match_leaf(rec_dict, leaf):
    field_path, op, val = leaf
    actual = _get_dotted(rec_dict, field_path)

    # One2many / Many2many traversal (list of child values)
    if isinstance(actual, list) and "." in field_path:
        return any(_match_scalar(a, op, val) for a in actual)
    return _match_scalar(actual, op, val)


def _match_scalar(actual, op, val):
    if isinstance(actual, _SimRecordSet):
        actual = actual.id if len(actual) == 1 else False
    norm_actual = False if actual is None else actual
    norm_val = False if val is None else val

    if op == "=":
        return norm_actual == norm_val
    if op == "!=":
        return norm_actual != norm_val
    if op == "in":
        return norm_actual in val
    if op == "not in":
        return norm_actual not in val
    if op == ">":
        return bool(norm_actual and norm_val and norm_actual > norm_val)
    if op == ">=":
        return bool(norm_actual and norm_val and norm_actual >= norm_val)
    if op == "<":
        return bool(norm_actual and norm_val and norm_actual < norm_val)
    if op == "<=":
        return bool(norm_actual and norm_val and norm_actual <= norm_val)
    if op == "ilike":
        return str(val or "").lower() in str(norm_actual or "").lower()
    if op == "not ilike":
        return str(val or "").lower() not in str(norm_actual or "").lower()
    raise ValueError(f"Unsupported operator in test harness: {op}")


def _eval_domain(rec_dict, domain):
    if not domain:
        return True
    tokens = list(domain)

    def _parse(idx):
        tok = tokens[idx]
        if tok == "|":
            left, next_i = _parse(idx + 1)
            right, final_i = _parse(next_i)
            return (left or right), final_i
        if tok == "&":
            left, next_i = _parse(idx + 1)
            right, final_i = _parse(next_i)
            return (left and right), final_i
        if tok == "!":
            sub, next_i = _parse(idx + 1)
            return (not sub), next_i
        return _match_leaf(rec_dict, tok), idx + 1

    idx = 0
    result = True
    while idx < len(tokens):
        val, idx = _parse(idx)
        result = result and val
    return result


class _SimEnv:
    def __init__(self, is_admin=True, in_test_mode=True):
        self.tables = {
            "sale.order": {},
            "stock.picking": {},
            "ir.config_parameter": {},
            "monta.sale.log": [],
            "monta.order.status": [],
        }
        self._seq = 1
        self._is_admin = is_admin
        self._is_superuser = False
        self.context = {}
        self.commits = []

        self.company = types.SimpleNamespace(id=1, name="Moyee Coffee", display_name="Moyee Coffee")
        self.user = types.SimpleNamespace(
            id=2,
            login="test_user",
            has_group=lambda g: bool(self._is_admin and g == "base.group_system"),
        )
        self.registry = types.SimpleNamespace(in_test_mode=lambda: in_test_mode)
        self.cr = types.SimpleNamespace(commit=self._on_commit)

    def _on_commit(self):
        # Snapshot persisted check timestamps at commit time
        snap = {
            "picking_checks": {
                pid: p["monta_last_status_check"]
                for pid, p in self.tables["stock.picking"].items()
            },
            "so_checks": {
                sid: s["monta_last_status_check"]
                for sid, s in self.tables["sale.order"].items()
            },
        }
        self.commits.append(snap)

    def is_superuser(self):
        return self._is_superuser

    def __getitem__(self, model_name):
        if model_name == "ir.config_parameter":
            return _SimICP(self)
        if model_name == "monta.config":
            return _SimConfig(self)
        if model_name == "monta.sale.log":
            return _SimLog(self)
        if model_name == "monta.order.status":
            return _SimSnapshot(self)
        if model_name in ("monta.outbound.import.service", "monta.inbound.receipt.service", "monta.confirmation.retry"):
            return _SimNoopService()
        return _SimRecordSet(self, model_name, [])


class _SimNoopService:
    def sudo(self):
        return self

    def run_outbound_import(self):
        return {}

    def run_inbound_receipt_sync(self):
        return {}

    def process_due_retries(self):
        return 0


class _SimICP:
    def __init__(self, env):
        self.env = env

    def sudo(self):
        return self

    def get_param(self, key, default=False):
        return self.env.tables["ir.config_parameter"].get(key, default)

    def set_param(self, key, val):
        self.env.tables["ir.config_parameter"][key] = str(val)


class _SimConfig:
    def __init__(self, env):
        self.env = env
        self.base_url = "https://api-v6.monta.nl"
        self.username = "test_api_user"
        self.password = "test_api_pass"
        self.timeout = 10
        self.match_loose = True

    def sudo(self):
        return self

    def get_for_company(self, company):
        return self

    def get_singleton(self):
        return self


class _SimLog:
    def __init__(self, env):
        self.env = env

    def sudo(self):
        return self

    def log_event(self, **kwargs):
        self.env.tables["monta.sale.log"].append(kwargs)
        return kwargs


class _SimSnapshot:
    def __init__(self, env):
        self.env = env

    def sudo(self):
        return self

    def upsert_for_order(self, so, **kwargs):
        self.env.tables["monta.order.status"].append({"kind": "sale", "so": so.name, **kwargs})

    def upsert_for_renewal(self, so, picking, ref, **kwargs):
        self.env.tables["monta.order.status"].append({"kind": "renewal", "picking": picking.name, "ref": ref, **kwargs})


class _SimRecordSet:
    _SO_FIELDS = {
        "name", "state", "company_id", "create_date", "write_date",
        "monta_bun_import", "monta_order_id", "monta_status", "monta_status_group",
        "monta_status_code", "monta_status_source", "monta_track_trace",
        "monta_last_sync", "monta_last_status_check", "monta_order_ref",
        "monta_delivery_message", "monta_delivery_date", "monta_status_raw",
        "monta_on_monta", "picking_ids",
    }
    _PICK_FIELDS = {
        "name", "state", "picking_type_code", "company_id", "create_date", "write_date",
        "sale_id", "monta_pushed", "monta_bun_import", "monta_webshop_order_id",
        "monta_status", "monta_status_group", "monta_status_code", "monta_track_trace",
        "monta_delivery_date", "monta_last_status_check",
    }

    def __init__(self, env, model_name, ids):
        self.env = env
        self._name = model_name
        self._ids = list(dict.fromkeys(ids))
        self._fields = self._SO_FIELDS if model_name == "sale.order" else self._PICK_FIELDS

    @property
    def ids(self):
        return list(self._ids)

    @property
    def id(self):
        return self._ids[0] if len(self._ids) == 1 else False

    @property
    def _data(self):
        return self.env.tables[self._name][self.id]

    def __len__(self):
        return len(self._ids)

    def __bool__(self):
        return bool(self._ids)

    def __iter__(self):
        for i in self._ids:
            yield _SimRecordSet(self.env, self._name, [i])

    def __getitem__(self, item):
        if isinstance(item, slice):
            return _SimRecordSet(self.env, self._name, self._ids[item])
        return _SimRecordSet(self.env, self._name, [self._ids[item]])

    def __add__(self, other):
        combined = list(dict.fromkeys(self._ids + list(other._ids)))
        return _SimRecordSet(self.env, self._name, combined)

    def sudo(self):
        return self

    def with_context(self, **ctx):
        return self

    def browse(self, ids=()):
        if isinstance(ids, int):
            ids = [ids]
        return _SimRecordSet(self.env, self._name, list(ids))

    def ensure_one(self):
        assert len(self._ids) == 1, f"Expected singleton {self._name}, got {len(self._ids)}"

    def filtered(self, fn):
        return _SimRecordSet(self.env, self._name, [r.id for r in self if fn(r)])

    def mapped(self, field_name):
        if field_name == "sale_id":
            sids = [r.sale_id.id for r in self if r.sale_id]
            return _SimRecordSet(self.env, "sale.order", sids)
        return [getattr(r, field_name) for r in self]

    def create(self, vals):
        rid = self.env._seq
        self.env._seq += 1
        now = fields_Now()
        defaults = {
            "id": rid,
            "company_id": self.env.company,
            "create_date": vals.get("create_date", now),
            "write_date": vals.get("write_date", now),
            "monta_bun_import": False,
            "monta_status": False,
            "monta_status_group": False,
            "monta_status_code": False,
            "monta_track_trace": False,
            "monta_delivery_date": False,
            "monta_last_status_check": False,
        }
        if self._name == "sale.order":
            defaults.update({
                "name": f"C{rid:05d}",
                "state": "sale",
                "monta_order_id": False,
                "monta_last_sync": False,
                "monta_on_monta": False,
                "picking_ids": [],
            })
        else:
            defaults.update({
                "name": f"Monta/OUT/{rid:05d}",
                "state": "assigned",
                "picking_type_code": "outgoing",
                "sale_id": False,
                "monta_pushed": False,
                "monta_webshop_order_id": False,
            })
        defaults.update(vals)
        self.env.tables[self._name][rid] = defaults
        rec = _SimRecordSet(self.env, self._name, [rid])
        if self._name == "stock.picking" and defaults.get("sale_id"):
            so_rec = defaults["sale_id"]
            so_data = self.env.tables["sale.order"][so_rec.id]
            so_data["picking_ids"].append(defaults)
        return rec

    def write(self, vals):
        now = fields_Now()
        for rid in self._ids:
            row = self.env.tables[self._name][rid]
            row.update(vals)
            row["write_date"] = now
        return True

    def search(self, domain, limit=None, order=None):
        rows = [
            row for row in self.env.tables[self._name].values()
            if _eval_domain(row, domain)
        ]
        if order:
            clauses = [c.strip() for c in order.split(",") if c.strip()]
            for clause in reversed(clauses):
                parts = clause.split()
                col = parts[0]
                desc = len(parts) > 1 and parts[1].lower() == "desc"
                # Simulate PostgreSQL NULLS LAST on ASC and NULLS FIRST on DESC!
                def _pg_sort_key(r, c=col, is_desc=desc):
                    v = r.get(c, False)
                    is_null = (v is False or v is None)
                    if is_desc:
                        return (0 if is_null else 1, v or "")
                    return (1 if is_null else 0, v or "")

                rows.sort(key=_pg_sort_key, reverse=desc)
        if limit is not None:
            rows = rows[:limit]
        return _SimRecordSet(self.env, self._name, [r["id"] for r in rows])

    def search_count(self, domain):
        return len(self.search(domain))

    def _monta_validate_on_shipped_confirmation(self, webshop_order_id=None, meta=None):
        self.write({"state": "done"})
        return True

    def __getattr__(self, name):
        # Bind real methods from sync_mod.SaleOrder or sync_mod.StockPicking
        cls = sync_mod.SaleOrder if self._name == "sale.order" else sync_mod.StockPicking
        if hasattr(cls, name):
            attr = getattr(cls, name)
            if callable(attr):
                return types.MethodType(attr, self)
        if len(self._ids) == 1 and name == "picking_ids" and self._name == "sale.order":
            return _SimRecordSet(
                self.env,
                "stock.picking",
                [p["id"] for p in self._data.get("picking_ids", [])],
            )
        if len(self._ids) == 1 and name in self._data:
            return self._data[name]
        if name == "display_name" and len(self._ids) == 1:
            return self._data.get("name", "")
        raise AttributeError(f"{self._name} has no attribute '{name}'")


def fields_Now():
    return sync_mod.fields.Datetime.now()


# ==============================================================================
# Pure-Python Unit Test Suite (Runs Locally & Validates All 16 Step 1 Scenarios)
# ==============================================================================
class TestStep1ParcelStatusUnit(unittest.TestCase):

    def setUp(self):
        sync_mod.fields.Datetime._now_override = datetime(2026, 12, 30, 12, 0, 0)
        if not HAS_ODOO:
            sys.modules["odoo.tools"].config["test_enable"] = True

    def tearDown(self):
        sync_mod.fields.Datetime._now_override = None

    # ------------------------------------------------------------------
    # 1. Status texts, Dutch PostNL strings, negations & normalize() back-compat
    # ------------------------------------------------------------------
    def test_01_all_status_groups_and_negations(self):
        cases = [
            # Returned
            ("Levering mislukt, komt retour, geweigerd", "returned"),
            ("Pakket komt retour naar afzender", "returned"),
            ("Levering mislukt", "returned"),
            ("Delivery failed", "returned"),
            # Pickup ready
            ("Afgeleverd (ligt klaar) op servicepunt/postkantoor", "pickup_ready"),
            ("Available on pickup location", "pickup_ready"),
            # Announced
            ("Voorgemeld bij verzender, nog niet in distributie", "announced"),
            # Delivered
            ("Afgeleverd op huisadres", "delivered"),
            ("Afgeleverd bij buren", "delivered"),
            ("Afgehaald op servicepunt/postkantoor", "delivered"),
            ("Collected from pickup location", "delivered"),
            ("Delivered", "delivered"),
            # In transit
            ("In distributie (sorteercentrum)", "in_transit"),
            ("Onderweg naar servicepunt", "in_transit"),
            ("Shipped", "in_transit"),
            ("En route", "in_transit"),
            ("Aflever status onbekend omdat de order 30 dagen geleden verzonden is via brievenbuspakje", "in_transit"),
            # Processing
            ("Picked", "processing"),
            ("Picking in progress", "processing"),
            ("Ready to pick", "processing"),
            ("In progress — ETA 2026-12-31", "processing"),
            ("Received / Pending workflow", "processing"),
            ("Sent to Monta", "processing"),
            # Backorder / Blocked / Cancelled / Error
            ("Backorder", "backorder"),
            ("Blocked", "blocked"),
            ("Cancelled", "cancelled"),
            ("Error", "error"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(MontaStatusNormalizer.group_from_text(text), expected)
                self.assertNotEqual(
                    MontaStatusNormalizer.group_from_text("Levering mislukt, komt retour, geweigerd"),
                    "delivered",
                )

        # Negated delivery phrases must NEVER be 'delivered'
        for neg in (
            "Kon niet worden afgeleverd",
            "Pakket niet afgeleverd bij ontvanger",
            "Parcel not delivered",
            "Undelivered",
        ):
            with self.subTest(negated=neg):
                grp = MontaStatusNormalizer.group_from_text(neg)
                self.assertNotEqual(grp, "delivered", f"'{neg}' must never map to delivered")

        # Backward compatibility: normalize() still returns picked / received / shipped
        self.assertEqual(MontaStatusNormalizer.normalize("Picked"), "picked")
        self.assertEqual(MontaStatusNormalizer.normalize("Received"), "received")
        self.assertEqual(MontaStatusNormalizer.normalize("Shipped"), "shipped")

    # ------------------------------------------------------------------
    # 2. Group from ALL data: Blocked=True + BlockedMessage + raw Backorder
    # ------------------------------------------------------------------
    def test_02_blocked_order_and_blocked_message_never_parsed_for_retour(self):
        # Real API example from Point 2
        grp = MontaStatusNormalizer.classify_group(
            "Backorder",
            is_blocked=True,
            is_backorder=True,
            shipped_dt=None,
        )
        self.assertEqual(grp, "blocked")

        # Verify resolver recognizes capital Blocked=True and ignores 'retour' inside BlockedMessage
        env = _SimEnv()
        resolver = MontaStatusResolver(env, company=env.company)

        api_order = {
            "Order": {
                "WebshopOrderId": "C90001",
                "Blocked": True,
                "BlockedMessage": "New orders for this webshop are blocked (retour check)",
                "Backorder": True,
                "DeliveryStatusDescription": "Backorder",
                "Shipped": None,
            }
        }
        mock_resp_200 = MagicMock(status_code=200, text=json.dumps(api_order))
        mock_resp_200.json.return_value = api_order
        mock_resp_empty = MagicMock(status_code=200, text="[]")
        mock_resp_empty.json.return_value = []

        def fake_get(url, params=None, timeout=None):
            if url.endswith("/order/C90001"):
                return mock_resp_200
            return mock_resp_empty

        with patch.object(resolver.s, "get", side_effect=fake_get):
            st, meta = resolver.resolve("C90001")
            self.assertTrue(meta["header_blocked"])
            final_grp = MontaStatusNormalizer.classify_group(
                meta["monta_raw_status"],
                is_blocked=meta["header_blocked"],
                is_backorder=meta["header_backorder"],
                shipped_dt=meta["shipped_dt"],
            )
            self.assertEqual(final_grp, "blocked")

    # ------------------------------------------------------------------
    # 3. Closing vs Group: Voorgemeld with/without Shipped, In distributie, PlannedShipmentDate
    # ------------------------------------------------------------------
    def test_03_closing_vs_group_voorgemeld_and_planned_date(self):
        env = _SimEnv()

        def _make_picking(ref):
            so = env["sale.order"].create({"name": ref})
            return env["stock.picking"].create({
                "sale_id": so,
                "monta_pushed": True,
                "monta_webshop_order_id": ref,
                "state": "assigned",
            })

        p_voorgemeld_shipped = _make_picking("C1001")
        p_voorgemeld_unshipped = _make_picking("C1002")
        p_in_distributie = _make_picking("C1003")
        p_planned_only = _make_picking("C1004")

        payloads = {
            "C1001": {
                "Order": {
                    "WebshopOrderId": "C1001",
                    "DeliveryStatusDescription": "Voorgemeld bij verzender, nog niet in distributie",
                    "Shipped": "2026-12-20T14:00:00",
                }
            },
            "C1002": {
                "Order": {
                    "WebshopOrderId": "C1002",
                    "DeliveryStatusDescription": "Voorgemeld bij verzender, nog niet in distributie",
                    "Shipped": None,
                }
            },
            "C1003": {
                "Order": {
                    "WebshopOrderId": "C1003",
                    "DeliveryStatusDescription": "In distributie",
                    "Shipped": None,
                }
            },
            "C1004": {
                "Order": {
                    "WebshopOrderId": "C1004",
                    "DeliveryStatusDescription": "Picked",
                    "Shipped": None,
                    "PlannedShipmentDate": "2026-12-20T14:00:00",
                    "DeliveryDate": "2026-12-21T14:00:00",
                    "EstimatedDeliveryTo": "2026-12-21T18:00:00",
                }
            },
        }

        def fake_http_get(url, params=None, timeout=None):
            for key, body in payloads.items():
                if url.endswith(f"/order/{key}"):
                    m = MagicMock(status_code=200, text=json.dumps(body))
                    m.json.return_value = body
                    return m
            m_empty = MagicMock(status_code=200, text="[]")
            m_empty.json.return_value = []
            return m_empty

        with patch.object(requests.Session, "get", side_effect=fake_http_get):
            batch = (
                p_voorgemeld_shipped
                + p_voorgemeld_unshipped
                + p_in_distributie
                + p_planned_only
            )
            batch._monta_sync_batch()

        # 1) Voorgemeld WITH Shipped date -> group stays 'announced', delivery CLOSES
        self.assertEqual(p_voorgemeld_shipped.monta_status_group, "announced")
        self.assertEqual(p_voorgemeld_shipped.state, "done")

        # 2) Voorgemeld WITHOUT Shipped date -> group is 'announced', delivery STAYS OPEN
        self.assertEqual(p_voorgemeld_unshipped.monta_status_group, "announced")
        self.assertEqual(p_voorgemeld_unshipped.state, "assigned")

        # 3) In distributie -> group is 'in_transit', delivery CLOSES
        self.assertEqual(p_in_distributie.monta_status_group, "in_transit")
        self.assertEqual(p_in_distributie.state, "done")

        # 4) Only PlannedShipmentDate / DeliveryDate / EstimatedDeliveryTo -> STAYS OPEN
        self.assertEqual(p_planned_only.monta_status_group, "processing")
        self.assertEqual(p_planned_only.state, "assigned")

    # ------------------------------------------------------------------
    # 4. 450 open parcels: after 3 cron runs every parcel checked once
    # ------------------------------------------------------------------
    def test_04_450_open_parcels_checked_across_3_runs(self):
        env = _SimEnv()
        check_counts = {}

        for i in range(1, 451):
            ref = f"C{80000 + i}"
            check_counts[ref] = 0
            so = env["sale.order"].create({"name": ref})
            env["stock.picking"].create({
                "sale_id": so,
                "monta_pushed": True,
                "monta_webshop_order_id": ref,
                "state": "assigned",
            })

        def fake_resolve(self_res, order_ref):
            check_counts[order_ref] += 1
            return "Afgeleverd op huisadres", {
                "source": "orders",
                "monta_raw_status": "Afgeleverd op huisadres",
                "monta_order_ref": order_ref,
                "header_blocked": False,
                "header_backorder": False,
                "shipped_dt": "2026-12-28T10:00:00",
                "status_raw": "{}",
            }

        with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=fake_resolve):
            for step in range(3):
                sync_mod.fields.Datetime._now_override = datetime(2026, 12, 30, 12, 0, 0) + timedelta(minutes=30 * step)
                env["stock.picking"].cron_monta_sync_status(batch_limit=200)

        self.assertTrue(
            all(cnt == 1 for cnt in check_counts.values()),
            f"Expected every one of 450 parcels to be checked exactly once, got min={min(check_counts.values())} max={max(check_counts.values())}",
        )

    # ------------------------------------------------------------------
    # 5. 250 open + 250 closed parcels: 120 open + 80 closed checked per run
    # ------------------------------------------------------------------
    def test_05_250_open_and_250_closed_fair_120_80_split(self):
        env = _SimEnv()
        open_ids = set()
        closed_ids = set()

        for i in range(250):
            p_open = env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"OPEN-{i}",
                "state": "assigned",
                "monta_status": "Picked",
                "monta_status_group": "processing",
            })
            open_ids.add(p_open.id)

            p_closed = env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"CLOSED-{i}",
                "state": "done",
                "monta_status": "In distributie",
                "monta_status_group": "in_transit",
            })
            closed_ids.add(p_closed.id)

        selected = env["stock.picking"]._monta_select_pickings_for_status_sync(batch_limit=200)
        self.assertEqual(len(selected), 200)
        sel_open = [p.id for p in selected if p.id in open_ids]
        sel_closed = [p.id for p in selected if p.id in closed_ids]
        self.assertEqual(len(sel_open), 120)
        self.assertEqual(len(sel_closed), 80)

    # ------------------------------------------------------------------
    # 6. Failing order stamps monta_last_status_check and never blocks others;
    #    HTTP 500 is logged as error, NOT as "not found"
    # ------------------------------------------------------------------
    def test_06_failing_order_and_http_500_vs_not_found(self):
        env = _SimEnv()
        p_500 = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "ORD-500",
            "monta_status": "In distributie",
            "monta_status_group": "in_transit",
            "state": "done",
        })
        p_timeout = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "ORD-TIMEOUT",
            "monta_status": "Onderweg naar servicepunt",
            "monta_status_group": "in_transit",
            "state": "done",
        })
        p_ok = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "ORD-OK",
            "state": "assigned",
        })

        def fake_http_get(url, params=None, timeout=None):
            if "ORD-500" in url:
                return MagicMock(status_code=500, text="Internal Server Error")
            if "ORD-TIMEOUT" in url:
                raise requests.Timeout("Read timed out")
            if url.endswith("/order/ORD-OK"):
                body = {"Order": {"WebshopOrderId": "ORD-OK", "DeliveryStatusDescription": "Afgeleverd op huisadres", "Shipped": "2026-12-29T09:00:00"}}
                m = MagicMock(status_code=200, text=json.dumps(body))
                m.json.return_value = body
                return m
            m_empty = MagicMock(status_code=200, text="[]")
            m_empty.json.return_value = []
            return m_empty

        with patch.object(requests.Session, "get", side_effect=fake_http_get):
            env["stock.picking"].cron_monta_sync_status(batch_limit=200)

        # HTTP 500 kept old status, stamped check date, logged level='error' (not 'not found'), and did NOT stop ORD-OK
        self.assertIsNot(p_500.monta_last_status_check, False)
        self.assertEqual(p_500.monta_status, "In distributie")
        self.assertEqual(p_ok.monta_status_group, "delivered")
        self.assertEqual(p_ok.state, "done")

        logs_500 = [l for l in env.tables["monta.sale.log"] if "ORD-500" in l["name"]]
        self.assertEqual(len(logs_500), 1)
        self.assertEqual(logs_500[0]["level"], "error")
        self.assertNotIn("not found", logs_500[0]["name"].lower())

        self.assertIsNot(p_timeout.monta_last_status_check, False)
        self.assertEqual(p_timeout.monta_status, "Onderweg naar servicepunt")
        logs_to = [l for l in env.tables["monta.sale.log"] if "ORD-TIMEOUT" in l["name"]]
        self.assertEqual(len(logs_to), 1)
        self.assertEqual(logs_to[0]["level"], "error")
        self.assertNotIn("not found", logs_to[0]["name"].lower())

    # ------------------------------------------------------------------
    # 7. Point 1: Renewal not found while base order is Delivered ->
    #    renewal stays open, keeps old status, exact match only ('C123' != 'C123-PICK9')
    # ------------------------------------------------------------------
    def test_07_renewal_not_found_never_inherits_base_order_status(self):
        env = _SimEnv()
        so = env["sale.order"].create({"name": "C123"})
        base_pick = env["stock.picking"].create({
            "sale_id": so,
            "monta_pushed": True,
            "monta_webshop_order_id": "C123",
            "state": "done",
        })
        renewal_pick = env["stock.picking"].create({
            "sale_id": so,
            "monta_pushed": True,
            "monta_webshop_order_id": "C123-PICK9",
            "monta_status": "Sent to Monta",
            "state": "assigned",
        })

        renewal_direct_calls = {"count": 0}

        def fake_http_get(url, params=None, timeout=None):
            if url.endswith("/order/C123"):
                body = {"Order": {"WebshopOrderId": "C123", "DeliveryStatusDescription": "Afgeleverd op huisadres", "Shipped": "2026-11-01T10:00:00"}}
                m = MagicMock(status_code=200, text=json.dumps(body))
                m.json.return_value = body
                return m
            if url.endswith("/order/C123-PICK9"):
                renewal_direct_calls["count"] += 1
                return MagicMock(status_code=404, text="Not Found")
            # Even if /orders search returns C123 or C123-PICK9, exact match must prevent cross-matching!
            if "/orders" in url:
                body = [{"WebshopOrderId": "C123", "DeliveryStatusDescription": "Afgeleverd op huisadres"}]
                m = MagicMock(status_code=200, text=json.dumps(body))
                m.json.return_value = body
                return m
            m_empty = MagicMock(status_code=200, text="[]")
            m_empty.json.return_value = []
            return m_empty

        with patch.object(requests.Session, "get", side_effect=fake_http_get):
            # Also verify _pick_best exact match directly
            res_inst = MontaStatusResolver(env, company=env.company)
            self.assertIsNone(res_inst._pick_best("C123", [{"WebshopOrderId": "C123-PICK9"}]))
            self.assertIsNone(res_inst._pick_best("C123-PICK9", [{"WebshopOrderId": "C123"}]))

            # Cron on SO must NOT check renewal_pick during the SO loop (Correction 3);
            # only the Picking queue checks it once.
            env["sale.order"].cron_monta_sync_status(batch_limit=200)
            self.assertEqual(
                renewal_direct_calls["count"], 1,
                "Renewal picking must only be checked once by Picking queue, never a second time by SO cron",
            )

            # Manual sync on 1 SO checks non-terminal renewals independently, with ZERO fallback to SO
            so.action_monta_sync_status()
            self.assertEqual(renewal_direct_calls["count"], 2)

        self.assertEqual(so.monta_status_group, "delivered")
        self.assertEqual(base_pick.monta_status_group, "delivered")
        # Renewal was checked by Picking queue, returned 404 -> stays open & keeps 'Sent to Monta'!
        self.assertEqual(renewal_pick.state, "assigned")
        self.assertEqual(renewal_pick.monta_status, "Sent to Monta")
        self.assertFalse(renewal_pick.monta_status_group)
        self.assertIsNot(renewal_pick.monta_last_status_check, False)

    # ------------------------------------------------------------------
    # 8. Correction 2: Backfill skips renewals (-PICK) while filling base records
    # ------------------------------------------------------------------
    def test_08_backfill_skips_renewals_with_pick_suffix(self):
        env = _SimEnv()
        p_normal = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "C55555",
            "monta_status": "Afgeleverd op huisadres",
            "state": "done",
        })
        p_renewal = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "C55555-PICK77",
            "monta_status": "Afgeleverd op huisadres",
            "state": "done",
        })

        with patch.object(requests.Session, "get") as mock_get:
            env["sale.order"]._monta_backfill_status_groups(force=True)
            mock_get.assert_not_called()

        self.assertEqual(p_normal.monta_status_group, "delivered")
        self.assertFalse(
            p_renewal.monta_status_group,
            "Renewal (-PICK) must keep an empty group after backfill so Monta is queried directly",
        )

    # ------------------------------------------------------------------
    # 9. Point 4: Order never sent to Monta is excluded from Sale Order queue
    # ------------------------------------------------------------------
    def test_09_unsent_sale_order_excluded_from_queue(self):
        env = _SimEnv()
        so_unsent = env["sale.order"].create({"name": "SO-UNSENT"})
        env["stock.picking"].create({
            "sale_id": so_unsent,
            "monta_pushed": False,
            "monta_webshop_order_id": False,
            "state": "assigned",
        })

        so_sent = env["sale.order"].create({"name": "SO-SENT"})
        env["stock.picking"].create({
            "sale_id": so_sent,
            "monta_pushed": True,
            "monta_webshop_order_id": "SO-SENT",
            "state": "assigned",
        })

        queued = env["sale.order"]._monta_select_sale_orders_for_status_sync(batch_limit=200)
        self.assertEqual(queued.ids, [so_sent.id])

    # ------------------------------------------------------------------
    # 10. Point 6 & Point 8: Commit every 20 records on cron timeout at 60,
    #     no commit on manual/test calls, and 50-record admin-only cleanup
    # ------------------------------------------------------------------
    def test_10_commit_every_20_records_on_timeout_after_60_and_admin_cleanup(self):
        # Non-admin must be blocked from cleanup action
        env_non_admin = _SimEnv(is_admin=False)
        with self.assertRaises(sync_mod.AccessError):
            env_non_admin["sale.order"].action_monta_cleanup_old_statuses(batch_limit=50)

        # Create 80 pickings in production-mode simulation (in_test_mode=False)
        env = _SimEnv(is_admin=True, in_test_mode=False)
        if not HAS_ODOO:
            sys.modules["odoo.tools"].config["test_enable"] = False

        pickings = []
        for i in range(1, 81):
            p = env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"BATCH-{i:03d}",
                "state": "assigned",
            })
            pickings.append(p)

        call_counter = {"n": 0}

        def resolve_crash_after_60(self_res, ref):
            call_counter["n"] += 1
            if call_counter["n"] == 61:
                raise BaseException("Simulated Odoo worker SIGXCPU / hard timeout after 60 records")
            return "In distributie", {
                "source": "orders",
                "monta_raw_status": "In distributie",
                "monta_order_ref": ref,
                "header_blocked": False,
                "header_backorder": False,
                "shipped_dt": "2026-12-30T08:00:00",
                "status_raw": "{}",
            }

        try:
            with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=resolve_crash_after_60):
                try:
                    env["stock.picking"].cron_monta_sync_status(batch_limit=200)
                except BaseException as exc:
                    if "Simulated Odoo worker" not in str(exc):
                        raise
                    # Simulate DB rollback to last committed transaction snapshot
                    last_commit = env.commits[-1]["picking_checks"]
                    for pid, row in env.tables["stock.picking"].items():
                        row["monta_last_status_check"] = last_commit.get(pid, False)
        finally:
            if not HAS_ODOO:
                sys.modules["odoo.tools"].config["test_enable"] = True

        # Commits fired at records 20, 40, and 60
        self.assertEqual(len(env.commits), 3)
        checked_after_rollback = [p for p in pickings if p.monta_last_status_check]
        unchecked_after_rollback = [p for p in pickings if not p.monta_last_status_check]
        self.assertEqual(len(checked_after_rollback), 60)
        self.assertEqual(len(unchecked_after_rollback), 20)

        # Manual sync from form must NEVER commit even when in_test_mode=False
        env.commits.clear()
        with patch.object(MontaStatusResolver, "resolve", return_value=("Picked", {"monta_raw_status": "Picked", "status_raw": "{}"})):
            pickings[60].action_monta_sync_status()
        self.assertEqual(len(env.commits), 0)

    # ------------------------------------------------------------------
    # 11. Aging (60d once/day, >180d stopped), blocked/error re-checked,
    #     and 50-record admin clean-up batch
    # ------------------------------------------------------------------
    def test_11_aging_60d_180d_recheck_blocked_error_and_50_cleanup(self):
        now = datetime(2026, 12, 30, 12, 0, 0)
        sync_mod.fields.Datetime._now_override = now
        env = _SimEnv(is_admin=True)

        # >180d parcel -> excluded from regular cron, included in manual clean-up
        p_200d = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "AGE-200D",
            "create_date": now - timedelta(days=200),
            "state": "done",
        })
        # 90d parcel checked 2 hours ago -> throttled (max 1/day)
        p_90d_recent = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "AGE-90D-RECENT",
            "create_date": now - timedelta(days=90),
            "monta_last_status_check": now - timedelta(hours=2),
            "state": "done",
        })
        # 90d parcel checked 25 hours ago -> eligible
        p_90d_due = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "AGE-90D-DUE",
            "create_date": now - timedelta(days=90),
            "monta_last_status_check": now - timedelta(hours=25),
            "state": "done",
        })
        # Blocked and Error -> must stay in rotation; Returned/Delivered/Cancelled -> excluded
        p_blocked = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "GRP-BLOCKED",
            "monta_status_group": "blocked",
            "state": "assigned",
        })
        p_error = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "GRP-ERROR",
            "monta_status_group": "error",
            "state": "assigned",
        })
        p_returned = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "GRP-RETURNED",
            "monta_status_group": "returned",
            "state": "done",
        })

        selected = env["stock.picking"]._monta_select_pickings_for_status_sync(batch_limit=200, now=now)
        sel_ids = set(selected.ids)
        self.assertNotIn(p_200d.id, sel_ids)
        self.assertNotIn(p_90d_recent.id, sel_ids)
        self.assertIn(p_90d_due.id, sel_ids)
        self.assertIn(p_blocked.id, sel_ids)
        self.assertIn(p_error.id, sel_ids)
        self.assertNotIn(p_returned.id, sel_ids)

        # Add 70 more old parcels and verify manual clean-up processes max 50 per click (including >180d)
        for i in range(70):
            env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"OLD-{i}",
                "create_date": now - timedelta(days=195),
                "state": "done",
            })

        checked_refs = []

        def fake_resolve(self_res, ref):
            checked_refs.append(ref)
            return "Afgeleverd op huisadres", {
                "source": "orders",
                "monta_raw_status": "Afgeleverd op huisadres",
                "monta_order_ref": ref,
                "header_blocked": False,
                "header_backorder": False,
                "shipped_dt": "2026-06-15T10:00:00",
                "status_raw": "{}",
            }

        with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=fake_resolve):
            env["sale.order"].action_monta_cleanup_old_statuses()

        self.assertEqual(len(checked_refs), 50, "Clean-up button must check at most 50 records per click")
        self.assertIn("AGE-200D", checked_refs)


# ==============================================================================
# Odoo TransactionCase Wrapper (active on Odoo.sh / staging `odoo-bin --test-enable`)
# ==============================================================================
if HAS_ODOO:
    from odoo.tests.common import TransactionCase, tagged

    @tagged("post_install", "-at_install", "monta_step1")
    class TestStep1ParcelStatusOdoo(TransactionCase):
        def test_step1_suite_inside_odoo(self):
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestStep1ParcelStatusUnit)
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            self.assertTrue(result.wasSuccessful(), f"Step 1 failures: {result.failures + result.errors}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
