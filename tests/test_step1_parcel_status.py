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
import contextlib
import copy
import importlib
import json
import sys
import time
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
    requests_auth = types.ModuleType("requests.auth")
    requests_auth.HTTPBasicAuth = lambda u, p: (u, p)
    requests.auth = requests_auth
    sys.modules["requests"] = requests
    sys.modules["requests.auth"] = requests_auth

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
    api_mod.Environment = object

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

    utils_pkg = types.ModuleType("monta_pkg.utils")
    utils_pkg.__path__ = [os.path.join(repo_root, "utils")]
    sys.modules["monta_pkg.utils"] = utils_pkg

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
picking_mod = importlib.import_module(
    "odoo.addons.Monta-Odoo-Integration.models.stock_picking"
    if HAS_ODOO else "monta_pkg.models.stock_picking"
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
            "stock.move": {},
            "stock.move.line": {},
            "product.product": {},
            "ir.config_parameter": {},
            "monta.sale.log": [],
            "monta.order.status": [],
            "monta.confirmation.retry": [],
        }
        self._seq = 1
        self._is_admin = is_admin
        self._is_superuser = False
        self.context = {}
        self.commits = []
        self.service_calls = {
            "run_outbound_import": 0,
            "run_inbound_receipt_sync": 0,
            "process_due_retries": 0,
        }

        self.company = types.SimpleNamespace(id=1, name="Moyee Coffee", display_name="Moyee Coffee")
        self.user = types.SimpleNamespace(
            id=2,
            login="test_user",
            has_group=lambda g: bool(self._is_admin and g == "base.group_system"),
        )
        self.registry = types.SimpleNamespace(in_test_mode=lambda: in_test_mode)
        self.cr = types.SimpleNamespace(commit=self._on_commit, savepoint=self._savepoint)

    @contextlib.contextmanager
    def _savepoint(self):
        snapshot = copy.deepcopy(self.tables)
        try:
            yield
        except BaseException:
            self.tables = snapshot
            raise

    def __contains__(self, model_name):
        return True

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
            return _SimNoopService(self)
        return _SimRecordSet(self, model_name, [])


class _SimNoopService:
    def __init__(self, env=None):
        self.env = env

    def sudo(self):
        return self

    def run_outbound_import(self):
        if self.env is not None:
            self.env.service_calls["run_outbound_import"] += 1
        return {}

    def run_inbound_receipt_sync(self):
        if self.env is not None:
            self.env.service_calls["run_inbound_receipt_sync"] += 1
        return {}

    def process_due_retries(self):
        if self.env is not None:
            self.env.service_calls["process_due_retries"] += 1
        return 0

    def _parse_monta_dt_to_utc_naive(self, raw_dt, tz_name="Europe/Amsterdam"):
        if not raw_dt:
            return None
        return datetime.strptime(str(raw_dt)[:19], "%Y-%m-%dT%H:%M:%S")

    def extract_shipped_sku_quantities(self, client, order_payload):
        return {}

    def _get_on_hand_at_location(self, product, location):
        return 100.0

    def record_failure(self, **kwargs):
        if self.env is not None:
            self.env.tables["monta.confirmation.retry"].append({"action": "failure", **kwargs})

    def mark_resolved(self, picking, op_type):
        if self.env is not None:
            self.env.tables["monta.confirmation.retry"].append({"action": "resolved", "picking": picking.id, "op": op_type})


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
        self.warehouse_tz = "Europe/Amsterdam"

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
        "monta_last_sync", "monta_last_status_check", "monta_not_found",
        "monta_last_not_found_log_at", "monta_order_ref",
        "monta_delivery_message", "monta_delivery_date", "monta_status_raw",
        "monta_on_monta", "picking_ids",
    }
    _PICK_FIELDS = {
        "name", "state", "picking_type_code", "company_id", "create_date", "write_date",
        "sale_id", "monta_pushed", "monta_bun_import", "monta_webshop_order_id",
        "monta_status", "monta_status_group", "monta_status_code", "monta_track_trace",
        "monta_delivery_date", "monta_last_status_check", "monta_not_found",
        "monta_last_not_found_log_at", "monta_shipped_at", "monta_confirm_error",
        "date_done",
    }

    def __init__(self, env, model_name, ids):
        object.__setattr__(self, "env", env)
        object.__setattr__(self, "_name", model_name)
        object.__setattr__(self, "_ids", list(dict.fromkeys(ids)))
        object.__setattr__(
            self,
            "_fields",
            self._SO_FIELDS if model_name == "sale.order" else self._PICK_FIELDS,
        )

    def __deepcopy__(self, memo):
        return _SimRecordSet(self.env, self._name, list(self._ids))

    def __eq__(self, other):
        if isinstance(other, _SimRecordSet):
            return self._name == other._name and self._ids == other._ids
        return False

    def __hash__(self):
        return hash((self._name, tuple(self._ids)))

    def __setattr__(self, name, value):
        if name in ("env", "_name", "_ids", "_fields"):
            object.__setattr__(self, name, value)
            return
        if len(self._ids) == 1 and self._id_exists():
            self.write({name: value})
            return
        object.__setattr__(self, name, value)

    def _id_exists(self):
        return self._name in self.env.tables and self.id in self.env.tables[self._name]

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
            "monta_not_found": False,
            "monta_last_not_found_log_at": False,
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
        elif self._name == "stock.picking":
            defaults.update({
                "name": f"Monta/OUT/{rid:05d}",
                "state": "assigned",
                "picking_type_code": "outgoing",
                "sale_id": False,
                "monta_pushed": False,
                "monta_webshop_order_id": False,
                "monta_shipped_at": False,
                "monta_confirm_error": False,
                "date_done": False,
                "location_id": types.SimpleNamespace(id=224, display_name="Monta/Stock"),
                "move_ids": [],
                "move_line_ids": [],
            })
        elif self._name == "product.product":
            defaults.update({
                "name": f"Prod-{rid}",
                "display_name": vals.get("name", f"Prod-{rid}"),
                "default_code": f"SKU-{rid}",
                "monta_sku": False,
                "tracking": "none",
            })
        elif self._name == "stock.move":
            defaults.update({
                "name": f"Move-{rid}",
                "state": "assigned",
                "product_id": False,
                "product_uom_qty": 1.0,
                "quantity": 0.0,
                "date": now,
                "picking_id": False,
            })
        defaults.update(vals)
        self.env.tables[self._name][rid] = defaults
        rec = _SimRecordSet(self.env, self._name, [rid])
        if self._name == "stock.picking" and defaults.get("sale_id"):
            so_rec = defaults["sale_id"]
            so_data = self.env.tables["sale.order"][so_rec.id]
            so_data["picking_ids"].append(defaults)
        if self._name == "stock.move" and defaults.get("picking_id"):
            p_rec = defaults["picking_id"]
            p_data = self.env.tables["stock.picking"][p_rec.id]
            p_data["move_ids"].append(rid)
        return rec

    def write(self, vals):
        if getattr(self.env, "_fail_on_write_pred", None):
            if self.env._fail_on_write_pred(self, vals):
                raise RuntimeError(f"Simulated DB error writing {vals} on {self._name} {self._ids}")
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

    def button_validate(self):
        self.write({"state": "done"})
        if self.move_ids:
            self.move_ids.write({"state": "done"})
        return True

    def _monta_validate_on_shipped_confirmation(self, webshop_order_id=None, meta=None):
        if getattr(self.env, "_use_real_shipped_validation", False):
            return picking_mod.StockPicking._monta_validate_on_shipped_confirmation(
                self, webshop_order_id=webshop_order_id, meta=meta
            )
        self.write({"state": "done"})
        return True

    def __getattr__(self, name):
        # Bind real methods from sync_mod.SaleOrder or sync_mod/picking_mod StockPicking
        if self._name in ("sale.order", "stock.picking"):
            classes = (sync_mod.SaleOrder,) if self._name == "sale.order" else (sync_mod.StockPicking, picking_mod.StockPicking)
            for cls in classes:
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
        if len(self._ids) == 1 and name == "move_ids" and self._name == "stock.picking":
            return _SimRecordSet(self.env, "stock.move", list(self._data.get("move_ids", [])))
        if len(self._ids) == 1 and name == "move_line_ids" and self._name == "stock.picking":
            return _SimRecordSet(self.env, "stock.move.line", list(self._data.get("move_line_ids", [])))
        if len(self._ids) == 1 and name in self._data:
            return self._data[name]
        if name == "display_name" and len(self._ids) == 1:
            return self._data.get("display_name") or self._data.get("name", "")
        raise AttributeError(f"{self._name} has no attribute '{name}'")


def fields_Now():
    return sync_mod.fields.Datetime.now()


# ==============================================================================
# Pure-Python Unit Test Suite (simulated ORM). Runs ONLY without a real Odoo:
# inside Odoo the real TransactionCase tests below are used instead.
# ==============================================================================
@unittest.skipIf(HAS_ODOO, "Simulated ORM tests run only without Odoo; see TestStep1ParcelStatusOdoo.")
class TestStep1ParcelStatusUnit(unittest.TestCase):

    def setUp(self):
        sync_mod.fields.Datetime._now_override = datetime(2026, 12, 30, 12, 0, 0)
        if not HAS_ODOO:
            sys.modules["odoo.tools"].config["test_enable"] = True
        # Never really wait in tests (pacing and Retry-After use MontaStatusResolver._sleep)
        self._sleep_patcher = patch.object(MontaStatusResolver, "_sleep", lambda self_res, seconds: None)
        self._sleep_patcher.start()

    def tearDown(self):
        self._sleep_patcher.stop()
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
            (
                "Aflever status onbekend omdat de order 30 dagen geleden verzonden is maar nog niet bij servicepunt of afgehaald van servicepunt",
                "in_transit",
            ),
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

    # ------------------------------------------------------------------
    # 12. Review Point 1: FULL 30-day unknown delivery text -> 'in_transit' (never 'delivered')
    # ------------------------------------------------------------------
    def test_12_review_point1_full_30d_unknown_delivery_text(self):
        full_text = (
            "Aflever status onbekend omdat de order 30 dagen geleden "
            "verzonden is maar nog niet bij servicepunt of afgehaald van "
            "servicepunt"
        )
        self.assertEqual(MontaStatusNormalizer.group_from_text(full_text), "in_transit")
        self.assertEqual(MontaStatusNormalizer.classify_group(full_text), "in_transit")

    # ------------------------------------------------------------------
    # 13. Review Point 2: Unshipped / uncompleted texts -> 'processing', never close
    # ------------------------------------------------------------------
    def test_13_review_point2_unshipped_and_not_completed_stay_processing_and_open(self):
        texts = [
            "Not shipped",
            "Not yet shipped",
            "To be shipped",
            "Ready to be shipped",
            "Nog niet verzonden",
            "Order not completed",
        ]
        env = _SimEnv()
        pickings = []
        payloads = {}

        for idx, txt in enumerate(texts, start=1):
            with self.subTest(text=txt):
                grp = MontaStatusNormalizer.group_from_text(txt)
                self.assertEqual(grp, "processing")
                self.assertEqual(MontaStatusNormalizer.classify_group(txt, shipped_dt=None), "processing")
                self.assertFalse(MontaStatusNormalizer.should_close_delivery(grp, shipped_dt=None))

            ref = f"UNSHIP-{idx}"
            p = env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": ref,
                "state": "assigned",
            })
            pickings.append((txt, p))
            payloads[ref] = {
                "Order": {
                    "WebshopOrderId": ref,
                    "DeliveryStatusDescription": txt,
                    "Shipped": None,
                }
            }

        def fake_http_get(url, params=None, timeout=None):
            for key, body in payloads.items():
                if url.endswith(f"/order/{key}"):
                    m = MagicMock(status_code=200, text=json.dumps(body))
                    m.json.return_value = body
                    return m
            return MagicMock(status_code=404, text="Not Found")

        with patch.object(requests.Session, "get", side_effect=fake_http_get):
            batch = env["stock.picking"].browse([p.id for _, p in pickings])
            batch._monta_sync_batch()

        for txt, p in pickings:
            with self.subTest(synced_text=txt):
                self.assertEqual(p.monta_status_group, "processing")
                self.assertEqual(p.state, "assigned", f"'{txt}' must never close the delivery")

    # ------------------------------------------------------------------
    # 14. Review Point 3: All-or-nothing savepoints in _monta_validate_on_shipped_confirmation
    #     and per-record savepoints in both _monta_sync_batch methods
    # ------------------------------------------------------------------
    def test_14_review_point3_all_or_nothing_savepoints_on_close_and_batch(self):
        # Part A: Closing a delivery in _monta_validate_on_shipped_confirmation is all-or-nothing
        env = _SimEnv()
        env._use_real_shipped_validation = True

        prod = env["product.product"].create({
            "name": "Moyee Blend 1kg",
            "default_code": "MOY-1KG",
            "tracking": "none",
        })
        so = env["sale.order"].create({"name": "C3001"})
        picking = env["stock.picking"].create({
            "sale_id": so,
            "monta_pushed": True,
            "monta_webshop_order_id": "C3001",
            "state": "assigned",
        })
        orig_move_date = datetime(2026, 12, 25, 9, 0, 0)
        move = env["stock.move"].create({
            "picking_id": picking,
            "product_id": prod,
            "product_uom_qty": 4.0,
            "quantity": 0.0,
            "state": "assigned",
            "date": orig_move_date,
        })

        # Fail AFTER move.quantity was set to 4.0 and button_validate() marked picking/move 'done',
        # right when writing the done move's date at the end of the savepoint!
        env._fail_on_write_pred = lambda rec, vals: (rec._name == "stock.move" and "date" in vals)
        ok = picking._monta_validate_on_shipped_confirmation(
            webshop_order_id="C3001",
            meta={"shipped_dt": "2026-12-30T10:30:00", "status_raw": "{}"},
        )
        env._fail_on_write_pred = None

        self.assertFalse(ok)
        # Everything inside the savepoint rolled back completely:
        self.assertEqual(picking.state, "assigned", "Picking state must roll back to assigned")
        self.assertFalse(picking.date_done, "date_done must roll back to False")
        self.assertEqual(move.state, "assigned", "Move state must roll back to assigned")
        self.assertEqual(move.quantity, 0.0, "Move quantity must roll back to 0.0")
        self.assertEqual(move.date, orig_move_date, "Move date must remain unchanged")
        self.assertEqual(prod.tracking, "none", "Product tracking must remain unchanged")
        # After rollback, error metadata, log, and retry failure record WERE persisted:
        self.assertIn("Simulated DB error", picking.monta_confirm_error or "")
        err_logs = [l for l in env.tables["monta.sale.log"] if l.get("category") == "shipment_confirm"]
        self.assertEqual(len(err_logs), 1)
        retries = [r for r in env.tables["monta.confirmation.retry"] if r.get("action") == "failure"]
        self.assertEqual(len(retries), 1)

        # Part B: Per-record savepoint in BOTH StockPicking._monta_sync_batch and SaleOrder._monta_sync_batch
        env_batch = _SimEnv()
        so1 = env_batch["sale.order"].create({"name": "B-SO1", "monta_status": "Old-1"})
        so2 = env_batch["sale.order"].create({"name": "B-SO2", "monta_status": "Old-2"})
        so3 = env_batch["sale.order"].create({"name": "B-SO3", "monta_status": "Old-3"})
        p1 = env_batch["stock.picking"].create({"sale_id": so1, "monta_pushed": True, "monta_webshop_order_id": "B-SO1", "monta_status": "Old-P1"})
        p2 = env_batch["stock.picking"].create({"sale_id": so2, "monta_pushed": True, "monta_webshop_order_id": "B-SO2", "monta_status": "Old-P2"})
        p3 = env_batch["stock.picking"].create({"sale_id": so3, "monta_pushed": True, "monta_webshop_order_id": "B-SO3", "monta_status": "Old-P3"})

        def fake_resolve(self_res, ref):
            return "Afgeleverd op huisadres", {
                "source": "orders",
                "monta_raw_status": "Afgeleverd op huisadres",
                "monta_order_ref": ref,
                "header_blocked": False,
                "header_backorder": False,
                "shipped_dt": "2026-12-30T11:00:00",
                "status_raw": "{}",
            }

        orig_upsert_renewal = _SimSnapshot.upsert_for_renewal
        orig_upsert_order = _SimSnapshot.upsert_for_order

        def fail_second_renewal(snap_self, so_rec, pick_rec, ref, **kw):
            if ref == "B-SO2":
                raise RuntimeError("Simulated DB failure on B-SO2 snapshot after picking.write")
            return orig_upsert_renewal(snap_self, so_rec, pick_rec, ref, **kw)

        def fail_second_order(snap_self, so_rec, **kw):
            if so_rec.name == "B-SO2":
                raise RuntimeError("Simulated DB failure on B-SO2 snapshot after so.write")
            return orig_upsert_order(snap_self, so_rec, **kw)

        with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=fake_resolve):
            with patch.object(_SimSnapshot, "upsert_for_renewal", fail_second_renewal):
                (p1 + p2 + p3)._monta_sync_batch()

        self.assertEqual(p1.monta_status_group, "delivered")
        self.assertEqual(p2.monta_status, "Old-P2", "B-SO2 partial picking write must roll back via savepoint")
        self.assertFalse(p2.monta_status_group)
        self.assertIsNot(p2.monta_last_status_check, False)
        self.assertEqual(p3.monta_status_group, "delivered", "B-SO3 must still succeed after B-SO2 DB error")

        # Reset B-SO1..3 SO statuses and verify SaleOrder._monta_sync_batch savepoint isolation too
        so1.write({"monta_status": "Old-1", "monta_status_group": False})
        so2.write({"monta_status": "Old-2", "monta_status_group": False})
        so3.write({"monta_status": "Old-3", "monta_status_group": False})
        with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=fake_resolve):
            with patch.object(_SimSnapshot, "upsert_for_order", fail_second_order):
                (so1 + so2 + so3)._monta_sync_batch()

        self.assertEqual(so1.monta_status_group, "delivered")
        self.assertEqual(so2.monta_status, "Old-2", "B-SO2 partial SO write must roll back via savepoint")
        self.assertFalse(so2.monta_status_group)
        self.assertEqual(so3.monta_status_group, "delivered", "B-SO3 SO sync must still succeed after B-SO2 DB error")

    # ------------------------------------------------------------------
    # 15. Review Point 4: Skip /shipments and /orderevents for the rest of the run
    #     once all lookups for one order return 404 (~1 request/order, not 11)
    # ------------------------------------------------------------------
    def test_15_review_point4_skip_404_shipments_and_orderevents_for_rest_of_run(self):
        env = _SimEnv()
        pickings = []
        for i in range(1, 6):
            p = env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"FAST-{i}",
                "state": "assigned",
            })
            pickings.append(p)

        calls_by_order = {f"FAST-{i}": [] for i in range(1, 6)}
        current_order = {"ref": None}

        def fake_http_get(url, params=None, timeout=None):
            for i in range(1, 6):
                ref = f"FAST-{i}"
                if url.endswith(f"/order/{ref}"):
                    current_order["ref"] = ref
                    calls_by_order[ref].append("order")
                    body = {
                        "Order": {
                            "WebshopOrderId": ref,
                            "EorderGuid": f"guid-{i}",
                            "DeliveryStatusDescription": "In distributie",
                            "Shipped": "2026-12-30T09:00:00",
                        }
                    }
                    m = MagicMock(status_code=200, text=json.dumps(body))
                    m.json.return_value = body
                    return m
            if "/shipments" in url:
                calls_by_order[current_order["ref"]].append("shipments")
                return MagicMock(status_code=404, text="Not Found")
            if "/orderevents" in url:
                calls_by_order[current_order["ref"]].append("orderevents")
                return MagicMock(status_code=404, text="Not Found")
            return MagicMock(status_code=404, text="Not Found")

        with patch.object(requests.Session, "get", side_effect=fake_http_get):
            env["stock.picking"].cron_monta_sync_status(batch_limit=200)

        # Order #1 probed shipments + orderevents (all 404), disabling both endpoints
        self.assertIn("shipments", calls_by_order["FAST-1"])
        self.assertIn("orderevents", calls_by_order["FAST-1"])
        # Orders #2..#5 made ONLY 1 request each (GET /order/FAST-k), skipping /shipments and /orderevents!
        for i in range(2, 6):
            ref = f"FAST-{i}"
            self.assertEqual(
                calls_by_order[ref],
                ["order"],
                f"{ref} must make exactly 1 request to /order/{ref} (got {calls_by_order[ref]})",
            )

    # ------------------------------------------------------------------
    # 16. Review Point 5: HTTP 401/403/429 stop batch at once (no check date, 1 log),
    #     timeout/5xx stop after 5 in a row, and later cron parts still run
    # ------------------------------------------------------------------
    def test_16_review_point5_connection_401_403_429_halt_and_5_consecutive_5xx_timeout(self):
        # Part A: Test HTTP 401, 403, and 429 connection-wide halt
        for code in (401, 403, 429):
            with self.subTest(http_code=code):
                env = _SimEnv()
                picks = [
                    env["stock.picking"].create({
                        "monta_pushed": True,
                        "monta_webshop_order_id": f"HALT-{code}-{i}",
                        "state": "assigned",
                    })
                    for i in range(1, 5)
                ]

                def fake_get_halt(url, params=None, timeout=None, _c=code):
                    if url.endswith(f"/order/HALT-{_c}-1"):
                        body = {"Order": {"WebshopOrderId": f"HALT-{_c}-1", "DeliveryStatusDescription": "Picked"}}
                        m = MagicMock(status_code=200, text=json.dumps(body))
                        m.json.return_value = body
                        return m
                    if "/shipments" in url or "/orderevents" in url:
                        return MagicMock(status_code=404, text="Not Found")
                    return MagicMock(status_code=_c, text=f"HTTP {_c}")

                with patch.object(requests.Session, "get", side_effect=fake_get_halt):
                    env["sale.order"].cron_monta_sync_status(batch_limit=200)

                # Order #1 succeeded and kept its check date
                self.assertIsNot(picks[0].monta_last_status_check, False)
                # Order #2 (hit 401/403/429) and Orders #3-#4 do NOT have check date set
                self.assertFalse(picks[1].monta_last_status_check)
                self.assertFalse(picks[2].monta_last_status_check)
                self.assertFalse(picks[3].monta_last_status_check)
                # Exactly ONE log entry written for the picking batch halt (SO batch had 0 orders)
                self.assertEqual(len(env.tables["monta.sale.log"]), 1)
                self.assertIn(str(code), env.tables["monta.sale.log"][0]["name"])
                # Step 11 (Part D): BUN import, inbound receipts, and retries are now separate crons
                self.assertEqual(env.service_calls["run_outbound_import"], 0)
                self.assertEqual(env.service_calls["run_inbound_receipt_sync"], 0)
                self.assertEqual(env.service_calls["process_due_retries"], 0)

        # Part B: Timeout and 5xx stay per-order, reset on success, and stop after 5 in a row
        env2 = _SimEnv()
        # Create 10 pickings: #1-#2 fail (502/timeout), #3 succeeds (resets counter!), #4-#8 fail (5 in a row -> stop!), #9-#10 untouched
        picks2 = [
            env2["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"SEQ-{i}",
                "monta_status": f"Keep-{i}",
                "state": "assigned",
            })
            for i in range(1, 11)
        ]

        def fake_get_5_in_a_row(url, params=None, timeout=None):
            if "/shipments" in url or "/orderevents" in url:
                return MagicMock(status_code=404, text="Not Found")
            if url.endswith("/order/SEQ-3"):
                body = {"Order": {"WebshopOrderId": "SEQ-3", "DeliveryStatusDescription": "Picked"}}
                m = MagicMock(status_code=200, text=json.dumps(body))
                m.json.return_value = body
                return m
            if any(url.endswith(f"/order/SEQ-{k}") for k in (1, 4, 6, 8)):
                raise requests.Timeout("Monta read timeout")
            return MagicMock(status_code=503, text="Service Unavailable")

        with patch.object(requests.Session, "get", side_effect=fake_get_5_in_a_row):
            env2["sale.order"].cron_monta_sync_status(batch_limit=200)

        # #1, #2 failed per-order (stamped check date, kept old status)
        # #3 succeeded (reset consecutive counter to 0)
        # #4, #5, #6, #7, #8 failed 5 in a row (stamped check date, kept old status, then halted batch)
        for idx in range(0, 8):
            self.assertIsNot(picks2[idx].monta_last_status_check, False, f"SEQ-{idx + 1} should have check date")
        self.assertEqual(picks2[2].monta_status, "Picked")
        self.assertEqual(picks2[7].monta_status, "Keep-8")
        # #9 and #10 were NOT checked because batch stopped after 5 consecutive transient errors (#4..#8)
        self.assertFalse(picks2[8].monta_last_status_check, "SEQ-9 must not be checked after 5 errors in a row")
        self.assertFalse(picks2[9].monta_last_status_check, "SEQ-10 must not be checked after 5 errors in a row")
        # Step 11 (Part D): BUN import, inbound receipts, and retries are now separate crons
        self.assertEqual(env2.service_calls["run_outbound_import"], 0)
        self.assertEqual(env2.service_calls["run_inbound_receipt_sync"], 0)
        self.assertEqual(env2.service_calls["process_due_retries"], 0)

    # ------------------------------------------------------------------
    # 17. Review Point 6: Not found -> re-check max once per 24h (except new orders <24h),
    #     and write at most ONE log entry per order per day
    # ------------------------------------------------------------------
    def test_17_review_point6_not_found_24h_recheck_and_one_log_per_day(self):
        t0 = datetime(2026, 12, 30, 12, 0, 0)
        sync_mod.fields.Datetime._now_override = t0
        env = _SimEnv()

        # Older order (3 days old) -> throttled to once per 24h after first not-found
        p_old_nf = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "NF-OLD-3D",
            "create_date": t0 - timedelta(days=3),
            "monta_status": "Sent to Monta",
            "state": "assigned",
        })
        # Young order (2 hours old, <24h) -> checked every run, but still logs only ONCE per day
        p_young_nf = env["stock.picking"].create({
            "monta_pushed": True,
            "monta_webshop_order_id": "NF-YOUNG-2H",
            "create_date": t0 - timedelta(hours=2),
            "monta_status": "Sent to Monta",
            "state": "assigned",
        })

        lookup_counts = {"NF-OLD-3D": 0, "NF-YOUNG-2H": 0}

        def fake_resolve_nf(self_res, ref):
            lookup_counts[ref] += 1
            return None, {"not_found": True, "reason": "Order not found"}

        with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=fake_resolve_nf):
            # Run 1 at T0: both checked, 1 log entry each
            env["stock.picking"].cron_monta_sync_status(batch_limit=200)
            self.assertEqual(lookup_counts, {"NF-OLD-3D": 1, "NF-YOUNG-2H": 1})
            nf_logs_old = [l for l in env.tables["monta.sale.log"] if "NF-OLD-3D" in l["name"]]
            nf_logs_young = [l for l in env.tables["monta.sale.log"] if "NF-YOUNG-2H" in l["name"]]
            self.assertEqual(len(nf_logs_old), 1)
            self.assertEqual(len(nf_logs_young), 1)

            # Run 2 at T0 + 30 min: NF-OLD-3D skipped (<24h since check), NF-YOUNG-2H checked again (<24h old)
            # WITHOUT writing a second log entry!
            sync_mod.fields.Datetime._now_override = t0 + timedelta(minutes=30)
            env["stock.picking"].cron_monta_sync_status(batch_limit=200)
            self.assertEqual(lookup_counts["NF-OLD-3D"], 1, "Order >24h old must not be re-checked within 24h")
            self.assertEqual(lookup_counts["NF-YOUNG-2H"], 2, "New order <24h old may be checked every run")
            nf_logs_young = [l for l in env.tables["monta.sale.log"] if "NF-YOUNG-2H" in l["name"]]
            self.assertEqual(len(nf_logs_young), 1, "Not-found log must be written at most once per order per day")

            # Run 3 at T0 + 24h + 5m: NF-OLD-3D becomes due again and logs once for the new day
            sync_mod.fields.Datetime._now_override = t0 + timedelta(hours=24, minutes=5)
            env["stock.picking"].cron_monta_sync_status(batch_limit=200)
            self.assertEqual(lookup_counts["NF-OLD-3D"], 2)
            nf_logs_old = [l for l in env.tables["monta.sale.log"] if "NF-OLD-3D" in l["name"]]
            self.assertEqual(len(nf_logs_old), 2)

    # ------------------------------------------------------------------
    # 18. Review Point 7: Staging 'Test ' prefix on Sale Order lookup,
    #     base_pickings, and is_base_picking checks
    # ------------------------------------------------------------------
    def test_18_review_point7_staging_test_prefix_lookup_and_base_picking_checks(self):
        env = _SimEnv()
        so = env["sale.order"].create({"name": "C77777"})
        p_base = env["stock.picking"].create({
            "sale_id": so,
            "monta_pushed": True,
            "monta_webshop_order_id": "Test C77777",
            "state": "assigned",
        })
        p_ren = env["stock.picking"].create({
            "sale_id": so,
            "monta_pushed": True,
            "monta_webshop_order_id": "Test C77777-PICK12",
            "state": "assigned",
        })

        # Reference & base picking helpers
        self.assertEqual(so._monta_candidate_reference(), "Test C77777")
        self.assertEqual(so._monta_get_base_pickings().ids, [p_base.id])
        self.assertTrue(p_base._monta_is_base_picking_of_so())
        self.assertFalse(p_ren._monta_is_base_picking_of_so())

        queried_refs = []

        def fake_resolve_staging(self_res, ref):
            queried_refs.append(ref)
            if ref == "Test C77777":
                return "In distributie", {
                    "source": "orders",
                    "monta_raw_status": "In distributie",
                    "monta_order_ref": "Test C77777",
                    "header_blocked": False,
                    "header_backorder": False,
                    "shipped_dt": "2026-12-30T08:00:00",
                    "status_raw": "{}",
                }
            if ref == "Test C77777-PICK12":
                return "Picked", {
                    "source": "orders",
                    "monta_raw_status": "Picked",
                    "monta_order_ref": "Test C77777-PICK12",
                    "header_blocked": False,
                    "header_backorder": False,
                    "shipped_dt": None,
                    "status_raw": "{}",
                }
            return None, {"not_found": True, "reason": "wrong ref"}

        # 1) Manual SO sync queries 'Test C77777' (propagating to p_base & closing it)
        #    and checks renewal 'Test C77777-PICK12' once (without treating p_base as a renewal!)
        with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=fake_resolve_staging):
            so.action_monta_sync_status()

        self.assertEqual(queried_refs, ["Test C77777", "Test C77777-PICK12"])
        self.assertEqual(so.monta_status_group, "in_transit")
        self.assertEqual(p_base.monta_status_group, "in_transit")
        self.assertEqual(p_base.state, "done")
        self.assertEqual(p_ren.monta_status_group, "processing")
        self.assertEqual(p_ren.state, "assigned")

        # 2) Picking sync on p_base ('Test C77777') mirrors delivered status back to SO,
        #    whereas p_ren ('Test C77777-PICK12') does NOT overwrite SO status
        def fake_resolve_pick_mirror(self_res, ref):
            if ref == "Test C77777":
                return "Afgeleverd op huisadres", {
                    "source": "orders",
                    "monta_raw_status": "Afgeleverd op huisadres",
                    "monta_order_ref": ref,
                    "shipped_dt": "2026-12-30T08:00:00",
                    "status_raw": "{}",
                }
            return "Backorder", {
                "source": "orders",
                "monta_raw_status": "Backorder",
                "monta_order_ref": ref,
                "header_backorder": True,
                "shipped_dt": None,
                "status_raw": "{}",
            }

        with patch.object(MontaStatusResolver, "resolve", autospec=True, side_effect=fake_resolve_pick_mirror):
            (p_base + p_ren)._monta_sync_batch()

        self.assertEqual(so.monta_status_group, "delivered", "Staging base picking must mirror to SO, renewal must not overwrite it")
        self.assertEqual(p_ren.monta_status_group, "backorder")

    # ------------------------------------------------------------------
    # 19. Fix 1: ONE request per order. 404 on order/{ref} IS 'not found'
    #     (no /orders searches) and no second fetch by Id.
    # ------------------------------------------------------------------
    def test_19_fix1_one_request_per_order_no_orders_searches(self):
        env = _SimEnv()
        pickings = [
            env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"NF-{i}",
                "monta_status": "Sent to Monta",
                "state": "assigned",
            })
            for i in range(1, 6)
        ]
        calls = []

        def fake_http_get(url, params=None, timeout=None):
            calls.append(url)
            return MagicMock(status_code=404, text="Not Found")

        with patch.object(requests.Session, "get", side_effect=fake_http_get):
            env["stock.picking"].browse([p.id for p in pickings])._monta_sync_batch()

        self.assertEqual(len(calls), 5, f"Expected 1 request per not-found order, got {calls}")
        for i, url in enumerate(calls, start=1):
            self.assertTrue(url.endswith(f"/order/NF-{i}"), url)
        self.assertFalse([u for u in calls if "/orders" in u], "No /orders searches may be sent")
        for p in pickings:
            self.assertTrue(p.monta_not_found)
            self.assertEqual(p.monta_status, "Sent to Monta")

        # Found order with an Id: still 1 request (no extra GET order/{Id})
        resolver = MontaStatusResolver(env, company=env.company)
        resolver._disabled_endpoints.update({"shipments", "orderevents"})
        found_calls = []
        body = {"Order": {"Id": 98765, "WebshopOrderId": "FOUND-1", "DeliveryStatusDescription": "Picked"}}

        def fake_found(url, params=None, timeout=None):
            found_calls.append(url)
            if url.endswith("/order/FOUND-1"):
                m = MagicMock(status_code=200, text=json.dumps(body))
                m.json.return_value = body
                return m
            return MagicMock(status_code=404, text="Not Found")

        with patch.object(resolver.s, "get", side_effect=fake_found):
            st, meta = resolver.resolve("FOUND-1")
        self.assertEqual(st, "Picked")
        self.assertEqual(len(found_calls), 1, f"Expected 1 request for a found order, got {found_calls}")

    # ------------------------------------------------------------------
    # 20. Fix 2: at most 5 requests per second; the wait is in _sleep()
    # ------------------------------------------------------------------
    def test_20_fix2_pacing_at_most_5_requests_per_second(self):
        env = _SimEnv()
        resolver = MontaStatusResolver(env, company=env.company)
        clock = {"t": 1000.0}
        sleeps = []
        request_times = []

        def fake_sleep(self_res, seconds):
            sleeps.append(seconds)
            clock["t"] += seconds

        def fake_http_get(url, params=None, timeout=None):
            request_times.append(clock["t"])
            return MagicMock(status_code=404, text="Not Found")

        fake_time = types.SimpleNamespace(
            monotonic=lambda: clock["t"],
            time=time.time,
            sleep=time.sleep,
        )
        with patch.object(resolver_mod, "time", fake_time), \
                patch.object(MontaStatusResolver, "_sleep", autospec=True, side_effect=fake_sleep), \
                patch.object(resolver.s, "get", side_effect=fake_http_get):
            for i in range(6):
                resolver._get(f"order/PACE-{i}")
            # After a quiet second, the next request needs no wait
            clock["t"] += 1.0
            sleeps_before = len(sleeps)
            resolver._get("order/PACE-LATE")

        self.assertEqual(len(request_times), 7)
        self.assertEqual(len(sleeps), 5, f"Expected 5 waits for 6 back-to-back requests, got {sleeps}")
        for s in sleeps:
            self.assertAlmostEqual(s, 0.2, places=6)
        self.assertEqual(len(sleeps), sleeps_before, "No wait after a quiet second")
        for a, b in zip(request_times, request_times[1:]):
            self.assertGreaterEqual(b - a + 1e-9, 0.2)
        # Never more than 5 requests inside any 1-second window
        for i in range(len(request_times)):
            in_window = [t for t in request_times if request_times[i] <= t < request_times[i] + 1.0]
            self.assertLessEqual(len(in_window), 5)

    # ------------------------------------------------------------------
    # 21. Fix 3: HTTP 429 in the cron waits Retry-After (30s default, max 60s)
    #     and retries once; a form or the clean-up button stops at once.
    # ------------------------------------------------------------------
    def test_21_fix3_http_429_wait_and_retry_only_in_cron(self):
        # Retry-After parsing
        self.assertEqual(MontaStatusResolver._retry_after_seconds(MagicMock(headers={})), 30.0)
        self.assertEqual(MontaStatusResolver._retry_after_seconds(MagicMock(headers={"Retry-After": "12"})), 12.0)
        self.assertEqual(MontaStatusResolver._retry_after_seconds(MagicMock(headers={"Retry-After": "300"})), 60.0)
        self.assertEqual(MontaStatusResolver._retry_after_seconds(MagicMock(headers={"Retry-After": "soon"})), 30.0)

        def ok_body(ref, text="Picked"):
            body = {"Order": {"WebshopOrderId": ref, "DeliveryStatusDescription": text}}
            m = MagicMock(status_code=200, text=json.dumps(body), headers={})
            m.json.return_value = body
            return m

        def resp_429(headers=None):
            return MagicMock(status_code=429, text="Too Many Requests", headers=headers or {})

        def long_waits(sleep_mock):
            return [c.args[1] for c in sleep_mock.call_args_list if c.args[1] >= 1]

        # A) Cron: 429 with Retry-After 12 -> wait 12s, retry once -> success
        env = _SimEnv()
        p = env["stock.picking"].create({"monta_pushed": True, "monta_webshop_order_id": "RL-1", "state": "assigned"})
        order_calls = {"n": 0}

        def fake_a(url, params=None, timeout=None):
            if url.endswith("/order/RL-1"):
                order_calls["n"] += 1
                return resp_429({"Retry-After": "12"}) if order_calls["n"] == 1 else ok_body("RL-1")
            return MagicMock(status_code=404, text="Not Found", headers={})

        with patch.object(MontaStatusResolver, "_sleep", autospec=True) as sleep_mock, \
                patch.object(requests.Session, "get", side_effect=fake_a):
            env["stock.picking"].cron_monta_sync_status(batch_limit=200)
        self.assertEqual(long_waits(sleep_mock), [12.0])
        self.assertEqual(order_calls["n"], 2)
        self.assertEqual(p.monta_status, "Picked")
        self.assertIsNot(p.monta_last_status_check, False)

        # B) Cron: 429 twice (no Retry-After) -> waits 30s once, then stops the batch as before
        env_b = _SimEnv()
        p1 = env_b["stock.picking"].create({"monta_pushed": True, "monta_webshop_order_id": "RL2-1", "state": "assigned"})
        p2 = env_b["stock.picking"].create({"monta_pushed": True, "monta_webshop_order_id": "RL2-2", "state": "assigned"})
        calls_b = []

        def fake_b(url, params=None, timeout=None):
            calls_b.append(url)
            return resp_429()

        with patch.object(MontaStatusResolver, "_sleep", autospec=True) as sleep_mock_b, \
                patch.object(requests.Session, "get", side_effect=fake_b):
            env_b["stock.picking"].cron_monta_sync_status(batch_limit=200)
        self.assertEqual(long_waits(sleep_mock_b), [30.0])
        self.assertEqual(len(calls_b), 2, "Exactly one retry of the same request")
        self.assertTrue(all(u.endswith("/order/RL2-1") for u in calls_b))
        self.assertFalse(p1.monta_last_status_check)
        self.assertFalse(p2.monta_last_status_check)
        self.assertEqual(len(env_b.tables["monta.sale.log"]), 1)
        self.assertIn("429", env_b.tables["monta.sale.log"][0]["name"])

        # C) Form button: no wait, stop at once
        env_c = _SimEnv()
        pc = env_c["stock.picking"].create({"monta_pushed": True, "monta_webshop_order_id": "FORM-1", "state": "assigned"})
        calls_c = []

        def fake_c(url, params=None, timeout=None):
            calls_c.append(url)
            return resp_429({"Retry-After": "5"})

        with patch.object(MontaStatusResolver, "_sleep", autospec=True) as sleep_mock_c, \
                patch.object(requests.Session, "get", side_effect=fake_c):
            pc.action_monta_sync_status()
        self.assertEqual(long_waits(sleep_mock_c), [])
        self.assertEqual(len(calls_c), 1)
        self.assertFalse(pc.monta_last_status_check)

        # D) Clean-up button: no wait, stop at once
        env_d = _SimEnv(is_admin=True)
        for i in range(3):
            env_d["stock.picking"].create({"monta_pushed": True, "monta_webshop_order_id": f"CLEAN-{i}", "state": "assigned"})
        calls_d = []

        def fake_d(url, params=None, timeout=None):
            calls_d.append(url)
            return resp_429({"Retry-After": "5"})

        with patch.object(MontaStatusResolver, "_sleep", autospec=True) as sleep_mock_d, \
                patch.object(requests.Session, "get", side_effect=fake_d):
            env_d["sale.order"].action_monta_cleanup_old_statuses()
        self.assertEqual(long_waits(sleep_mock_d), [])
        self.assertEqual(len(calls_d), 1)

    # ------------------------------------------------------------------
    # 22. Fix 4: clean-up message shows real numbers and the early stop
    # ------------------------------------------------------------------
    def test_22_fix4_cleanup_message_real_numbers_and_stop_reason(self):
        env = _SimEnv(is_admin=True)
        for i in range(1, 51):
            env["stock.picking"].create({
                "monta_pushed": True,
                "monta_webshop_order_id": f"CU-{i:02d}",
                "state": "assigned",
            })
        not_found_ids = {3, 7, 11}
        error_ids = {5, 9}

        def fake_http_get(url, params=None, timeout=None):
            for i in range(1, 51):
                ref = f"CU-{i:02d}"
                if url.endswith(f"/order/{ref}"):
                    if i == 28:
                        return MagicMock(status_code=429, text="Too Many Requests", headers={})
                    if i in not_found_ids:
                        return MagicMock(status_code=404, text="Not Found", headers={})
                    if i in error_ids:
                        return MagicMock(status_code=500, text="Internal Server Error", headers={})
                    if i > 28:
                        raise AssertionError(f"{ref} must not be requested after the 429 stop")
                    body = {"Order": {
                        "WebshopOrderId": ref,
                        "DeliveryStatusDescription": "Afgeleverd op huisadres",
                        "Shipped": "2026-12-29T10:00:00",
                    }}
                    m = MagicMock(status_code=200, text=json.dumps(body), headers={})
                    m.json.return_value = body
                    return m
            return MagicMock(status_code=404, text="Not Found", headers={})

        with patch.object(requests.Session, "get", side_effect=fake_http_get):
            res = env["sale.order"].action_monta_cleanup_old_statuses()

        msg = res["params"]["message"]
        self.assertIn("Checked 27, not found 3, errors 2, remaining 28.", msg)
        self.assertIn("Stopped: too many requests.", msg)
        self.assertEqual(res["params"]["type"], "warning")

        # Normal run without a stop: no stop text
        env2 = _SimEnv(is_admin=True)
        env2["stock.picking"].create({"monta_pushed": True, "monta_webshop_order_id": "CU-OK", "state": "assigned"})

        def fake_ok(url, params=None, timeout=None):
            if url.endswith("/order/CU-OK"):
                body = {"Order": {"WebshopOrderId": "CU-OK", "DeliveryStatusDescription": "Picked"}}
                m = MagicMock(status_code=200, text=json.dumps(body), headers={})
                m.json.return_value = body
                return m
            return MagicMock(status_code=404, text="Not Found", headers={})

        with patch.object(requests.Session, "get", side_effect=fake_ok):
            res2 = env2["sale.order"].action_monta_cleanup_old_statuses()
        self.assertIn("Checked 1, not found 0, errors 0, remaining 1.", res2["params"]["message"])
        self.assertNotIn("Stopped", res2["params"]["message"])
        self.assertEqual(res2["params"]["type"], "success")


# ==============================================================================
# Real Odoo TransactionCase tests (odoo-bin --test-tags=monta_step1).
# Real records; ONLY the HTTP calls are mocked (requests.Session.get used by
# the status resolver, and MontaClient.request used for /colli on closing).
# ==============================================================================
if HAS_ODOO:
    from odoo import Command
    from odoo.tests.common import TransactionCase, tagged

    client_mod = importlib.import_module("odoo.addons.Monta-Odoo-Integration.services.monta_client")
    MontaClient = client_mod.MontaClient

    def _http_response(status_code, body=None, headers=None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.headers = headers or {}
        resp.text = json.dumps(body) if body is not None else ""
        resp.json.return_value = body
        return resp

    @tagged("post_install", "-at_install", "monta_step1")
    class TestStep1ParcelStatusOdoo(TransactionCase):

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.cfg = self.env["monta.config"].sudo().get_singleton()
            self.cfg.write({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "qa_monta_user",
                "password": "qa_monta_pass",
                "enable_route_filter": False,
                "allowed_company_ids": [Command.set([self.company.id])],
            })
            self.warehouse = self.env["stock.warehouse"].sudo().search([("company_id", "=", self.company.id)], limit=1)
            self.stock_loc = self.warehouse.lot_stock_id
            self.customer_loc = self.env.ref("stock.stock_location_customers")
            self.partner = self.env["res.partner"].sudo().create({"name": "QA Monta Step1 Customer"})

            self.product = self._make_product("QA Step1 Coffee", "QA-STEP1-COFFEE")
            self.product_no_stock = self._make_product("QA Step1 No Stock", "QA-STEP1-NOSTOCK")
            quant = self.env["stock.quant"].sudo().with_context(inventory_mode=True).create({
                "product_id": self.product.id,
                "location_id": self.stock_loc.id,
                "inventory_quantity": 50.0,
            })
            quant.action_apply_inventory()

            # Monta HTTP mocks (Session.get for status; MontaClient.request for /colli). No POST may happen.
            self.get_calls = []
            self.client_calls = []
            self.http_routes = {}
            self.default_status = 404

            def fake_session_get(url, params=None, timeout=None):
                self.get_calls.append(url)
                for suffix, resp in self.http_routes.items():
                    if url.endswith(suffix):
                        return resp
                return _http_response(self.default_status, {} if self.default_status != 404 else None)

            def fake_client_request(client_self, order, method, path, payload=None, headers=None):
                self.client_calls.append((method, path))
                return 404, {}

            p1 = patch.object(requests.Session, "get", side_effect=fake_session_get)
            p2 = patch.object(MontaClient, "request", autospec=True, side_effect=fake_client_request)
            p1.start()
            p2.start()
            self.addCleanup(p1.stop)
            self.addCleanup(p2.stop)

        # ---------------- helpers ----------------
        def _make_product(self, name, code):
            vals = {"name": name, "default_code": code, "list_price": 10.0}
            if "is_storable" in self.env["product.product"]._fields:
                vals.update({"type": "consu", "is_storable": True})
            else:
                vals["type"] = "product"
            return self.env["product.product"].sudo().create(vals)

        def _make_sale_order(self, name="QA-STEP1-SO"):
            return self.env["sale.order"].sudo().create({
                "name": name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({"product_id": self.product.id, "product_uom_qty": 2.0})],
            })

        def _make_picking(self, ref, so=None, product=None, qty=2.0, **extra):
            product = product or self.product
            move_vals = {
                "product_id": product.id,
                "product_uom_qty": qty,
                "product_uom": product.uom_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
            }
            if "name" in self.env["stock.move"]._fields:
                move_vals["name"] = product.name
            vals = {
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "monta_pushed": True,
                "monta_webshop_order_id": ref,
                "move_ids": [Command.create(move_vals)],
            }
            if so:
                group = self.env["procurement.group"].sudo().create({"name": ref, "sale_id": so.id})
                vals["group_id"] = group.id
                move_vals["group_id"] = group.id
            vals.update(extra)
            picking = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create(vals)
            picking.with_context(monta_skip_push=True).action_confirm()
            picking.action_assign()
            if so:
                self.assertEqual(picking.sale_id, so, "Test setup: picking must be linked to the sale order")
                self.assertIn(picking, so.picking_ids)
            return picking

        def _order(self, ref, **fields_):
            body = {"Order": dict({"WebshopOrderId": ref}, **fields_)}
            return _http_response(200, body)

        def _assert_no_post(self):
            self.assertFalse(
                [c for c in self.client_calls if c[0] != "GET"],
                f"No POST/DELETE to Monta allowed in status sync: {self.client_calls}",
            )

        # ---------------- tests ----------------
        def test_real_01_blocked_order(self):
            p = self._make_picking("QA-BLK-1")
            self.http_routes["/order/QA-BLK-1"] = self._order(
                "QA-BLK-1",
                Blocked=True,
                BlockedMessage="New orders for this webshop are blocked",
                Backorder=True,
                DeliveryStatusDescription="Backorder",
                Shipped=None,
            )
            p._monta_sync_batch()
            self.assertEqual(p.monta_status_group, "blocked")
            self.assertEqual(p.monta_status, "Backorder")
            self.assertNotEqual(p.state, "done")
            self.assertTrue(p.monta_last_status_check)
            self._assert_no_post()

        def test_real_02_renewal_not_found_while_first_order_delivered(self):
            so = self._make_sale_order()
            base = self._make_picking(so.name, so=so)
            renewal_ref = f"{so.name}-PICK99"
            renewal = self._make_picking(renewal_ref, so=so, monta_status="Sent to Monta")
            renewal_state = renewal.state
            self.http_routes[f"/order/{so.name}"] = self._order(
                so.name, DeliveryStatusDescription="Afgeleverd op huisadres", Shipped="2026-12-20T14:00:00",
            )
            self.http_routes[f"/order/{renewal_ref}"] = _http_response(404)

            # Manual sync on one sale order: base delivered, renewal checked on its own and not found
            so.action_monta_sync_status()

            self.assertEqual(so.monta_status_group, "delivered")
            self.assertEqual(base.monta_status_group, "delivered")
            self.assertEqual(base.state, "done")
            self.assertEqual(renewal.state, renewal_state, "Renewal must stay open")
            self.assertEqual(renewal.monta_status, "Sent to Monta", "Renewal keeps its old status text")
            self.assertFalse(renewal.monta_status_group, "Renewal must never get the base order's group")
            self.assertTrue(renewal.monta_not_found)
            self.assertTrue(renewal.monta_last_status_check)
            self.assertFalse([u for u in self.get_calls if "/orders" in u], "No /orders searches")
            self.assertEqual(len([u for u in self.get_calls if u.endswith(f"/order/{renewal_ref}")]), 1)
            self._assert_no_post()

        def test_real_03_voorgemeld_with_and_without_shipped_date(self):
            p_shipped = self._make_picking("QA-VG-SHIPPED")
            p_open = self._make_picking("QA-VG-OPEN")
            voorgemeld = "Voorgemeld bij verzender, nog niet in distributie"
            self.http_routes["/order/QA-VG-SHIPPED"] = self._order(
                "QA-VG-SHIPPED", DeliveryStatusDescription=voorgemeld, Shipped="2026-12-20T14:00:00",
            )
            self.http_routes["/order/QA-VG-OPEN"] = self._order(
                "QA-VG-OPEN", DeliveryStatusDescription=voorgemeld, Shipped=None,
                PlannedShipmentDate="2026-12-20T14:00:00",
            )
            (p_shipped + p_open)._monta_sync_batch()

            self.assertEqual(p_shipped.monta_status_group, "announced")
            self.assertEqual(p_shipped.state, "done", "Voorgemeld WITH a Shipped date closes the delivery")
            self.assertEqual(p_shipped.date_done.date().isoformat(), "2026-12-20")
            self.assertEqual(p_open.monta_status_group, "announced")
            self.assertNotEqual(p_open.state, "done", "Voorgemeld WITHOUT a Shipped date stays open")
            self._assert_no_post()

        def test_real_04_failed_closing_keeps_delivery_open_and_batch_continues(self):
            # No stock for this product at the source location -> closing must fail safely
            p_fail = self._make_picking("QA-CLOSE-FAIL", product=self.product_no_stock)
            p_ok = self._make_picking("QA-CLOSE-OK")
            move_qty_before = p_fail.move_ids.mapped("quantity")
            for ref in ("QA-CLOSE-FAIL", "QA-CLOSE-OK"):
                self.http_routes[f"/order/{ref}"] = self._order(
                    ref, DeliveryStatusDescription="In distributie", Shipped="2026-12-21T09:00:00",
                )
            (p_fail + p_ok)._monta_sync_batch()

            self.assertEqual(p_fail.monta_status_group, "in_transit")
            self.assertNotEqual(p_fail.state, "done", "Failed closing must leave the delivery open")
            self.assertEqual(p_fail.move_ids.mapped("quantity"), move_qty_before, "No quantity change on failure")
            self.assertIn("insufficient stock", p_fail.monta_confirm_error or "")
            retry = self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", p_fail.id), ("operation_type", "=", "shipment_confirm"),
            ])
            self.assertTrue(retry, "A retry record must exist for the failed closing")
            self.assertEqual(p_ok.state, "done", "The next delivery in the batch must still close")
            self._assert_no_post()

        def test_real_05_stop_on_http_401(self):
            pickings = self._make_picking("QA-401-1") + self._make_picking("QA-401-2") + self._make_picking("QA-401-3")
            self.default_status = 401
            Log = self.env["monta.sale.log"].sudo()
            last_log_id = Log.search([], order="id desc", limit=1).id or 0

            stats = pickings._monta_sync_batch()

            self.assertTrue(stats["stopped"])
            self.assertEqual(stats["stop_code"], 401)
            self.assertEqual(len(self.get_calls), 1, "Stop at once after the first 401")
            for p in pickings:
                self.assertFalse(p.monta_last_status_check, f"{p.name} must not get a check date on 401")
            new_logs = Log.search([("id", ">", last_log_id)])
            self.assertEqual(len(new_logs), 1, f"Exactly one log entry expected, got {new_logs.mapped('name')}")
            self.assertIn("401", new_logs.name)
            self._assert_no_post()


if __name__ == "__main__":
    unittest.main(verbosity=2)
