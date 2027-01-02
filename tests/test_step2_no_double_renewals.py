# -*- coding: utf-8 -*-
"""
Step 2 (Issue 2) — No Double Renewals Tests.

Runs BOTH:
  1. Locally via `python3 -m unittest -v tests/test_step2_no_double_renewals.py`
     (exercising the real models/stock_picking.py, models/monta_subscription_sync.py,
     models/account_move.py, models/monta_order_status.py, models/sale_order.py,
     models/monta_confirmation_retry.py, models/monta_status_sync.py, and
     services/monta_outbound_import.py against an in-memory Odoo ORM harness
     with simulated cursors, savepoints, postcommit hooks, and advisory/row locks).
  2. Inside Odoo 18 (`odoo-bin --test-enable --test-tags=monta_step2`) via
     `TestStep2NoDoubleRenewalsOdoo(TransactionCase)` explicitly driving
     `self.env.cr.postcommit.run()` / `.clear()`.

Zero real HTTP calls are ever made.
"""
import contextlib
import copy
import importlib
import json
import os
import sys
import types
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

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
    import pytz  # noqa: F401
except ImportError:
    _pytz = types.ModuleType("pytz")
    _pytz.UTC = None
    _pytz.timezone = lambda name: None
    sys.modules["pytz"] = _pytz

try:
    import odoo  # noqa: F401
    HAS_ODOO = hasattr(odoo, "release")
except ImportError:
    HAS_ODOO = False


# ==============================================================================
# Lightweight In-Memory Odoo ORM Shim (active ONLY when `odoo` is not installed)
# ==============================================================================
def _ensure_local_odoo_shim():
    if "odoo" in sys.modules and hasattr(sys.modules["odoo"], "fields"):
        # Ensure Field accepts positional args as well as kwargs
        f_cls = sys.modules["odoo.fields"].Char
        if f_cls.__init__.__code__.co_argcount <= 1:
            orig_init = f_cls.__init__

            def _flex_init(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs

            f_cls.__init__ = _flex_init
        if not hasattr(f_cls, "__set_name__"):
            def _set_name(self, owner, name):
                self._attr_name = name

            def _get(self, obj, objtype=None):
                if obj is None:
                    return self
                return obj.__getattr__(self._attr_name)

            f_cls.__set_name__ = _set_name
            f_cls.__get__ = _get
        if not hasattr(sys.modules["odoo"], "SUPERUSER_ID"):
            sys.modules["odoo"].SUPERUSER_ID = 1
        if not hasattr(sys.modules["odoo"], "Command"):
            sys.modules["odoo"].Command = types.SimpleNamespace(
                create=lambda vals: (0, 0, vals),
                link=lambda rid: (4, rid, 0),
                clear=lambda: (5, 0, 0),
                set=lambda ids: (6, 0, ids),
            )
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

    class _EnvFactory:
        def __new__(cls, cr, uid, ctx=None):
            if hasattr(cr, "_env_factory") and callable(cr._env_factory):
                return cr._env_factory(cr, uid, ctx or {})
            return object.__new__(cls)

    api_mod.Environment = _EnvFactory

    class _Field:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self._attr_name = None

        def __set_name__(self, owner, name):
            self._attr_name = name

        def __get__(self, obj, objtype=None):
            if obj is None:
                return self
            return obj.__getattr__(self._attr_name)

    for fname in (
        "Char", "Text", "Boolean", "Integer", "Float", "Monetary",
        "Date", "Selection", "Many2one", "One2many", "Many2many",
    ):
        setattr(fields_mod, fname, _Field)

    class _Datetime(_Field):
        _now_override = None

        @classmethod
        def now(cls):
            return cls._now_override or datetime(2027, 1, 15, 10, 0, 0)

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
    odoo_mod.Command = types.SimpleNamespace(
        create=lambda vals: (0, 0, vals),
        link=lambda rid: (4, rid, 0),
        clear=lambda: (5, 0, 0),
        set=lambda ids: (6, 0, ids),
    )

    sys.modules["odoo"] = odoo_mod
    sys.modules["odoo.api"] = api_mod
    sys.modules["odoo.fields"] = fields_mod
    sys.modules["odoo.models"] = models_mod
    sys.modules["odoo.tools"] = tools_mod
    sys.modules["odoo.exceptions"] = exc_mod


_ensure_local_odoo_shim()

if not HAS_ODOO:
    # Make sure odoo.api.Environment supports creating a simulated env from a cursor
    import odoo.api as _odoo_api

    class _SimEnvConstructor:
        def __new__(cls, cr, uid, ctx=None):
            if hasattr(cr, "_make_env"):
                return cr._make_env(ctx or {})
            return object.__new__(cls)

    _odoo_api.Environment = _SimEnvConstructor

    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if "monta_pkg" not in sys.modules:
        pkg = types.ModuleType("monta_pkg")
        pkg.__path__ = [repo_root]
        sys.modules["monta_pkg"] = pkg

        for sub in ("services", "models", "utils"):
            sub_pkg = types.ModuleType(f"monta_pkg.{sub}")
            sub_pkg.__path__ = [os.path.join(repo_root, sub)]
            sys.modules[f"monta_pkg.{sub}"] = sub_pkg

    picking_mod = importlib.import_module("monta_pkg.models.stock_picking")
    sub_sync_mod = importlib.import_module("monta_pkg.models.monta_subscription_sync")
    acct_move_mod = importlib.import_module("monta_pkg.models.account_move")
    status_sync_mod = importlib.import_module("monta_pkg.models.monta_status_sync")
    order_status_mod = importlib.import_module("monta_pkg.models.monta_order_status")
    retry_mod = importlib.import_module("monta_pkg.models.monta_confirmation_retry")
    outbound_mod = importlib.import_module("monta_pkg.services.monta_outbound_import")
    normalizer_mod = importlib.import_module("monta_pkg.services.monta_status_normalizer")
    resolver_mod = importlib.import_module("monta_pkg.services.monta_status_resolver")

    RealStockPicking = picking_mod.StockPicking
    RealSubSync = sub_sync_mod.MontaSubscriptionSync
    RealAccountMove = acct_move_mod.AccountMove
    RealStatusSyncSO = status_sync_mod.SaleOrder
    RealStatusSyncPicking = status_sync_mod.StockPicking
    RealOrderStatus = order_status_mod.MontaOrderStatus
    RealRetry = retry_mod.MontaConfirmationRetry
    RealOutboundSvc = outbound_mod.MontaOutboundImportService
    MontaStatusNormalizer = normalizer_mod.MontaStatusNormalizer
    MontaStatusResolver = resolver_mod.MontaStatusResolver


# ==============================================================================
# In-Memory Transactional Simulator for Step 2 (MVCC-like Cursors, Savepoints,
# Postcommit Queue, Advisory & Row Locks)
# ==============================================================================
class _SimPostcommit:
    def __init__(self):
        self.data = {}
        self._funcs = []

    def add(self, func):
        self._funcs.append(func)

    def run(self):
        funcs = list(self._funcs)
        self._funcs.clear()
        self.data.clear()
        for fn in funcs:
            fn()

    def clear(self):
        self._funcs.clear()
        self.data.clear()


class _SimDB:
    """Shared committed database state + active lock table."""

    def __init__(self):
        self.committed = {}  # {model_name: {rec_id: dict_vals}}
        self.next_ids = {}
        self.locked_picking_ids = set()
        self.locked_advisory_keys = set()
        self.advisory_lock_calls = []
        self.row_lock_calls = []
        self.savepoint_count = 0
        self.new_cursor_count = 0

    def alloc_id(self, model_name):
        nid = self.next_ids.get(model_name, 0) + 1
        self.next_ids[model_name] = nid
        return nid

    def snapshot(self):
        return copy.deepcopy(self.committed)


class _SimCursor:
    """Simulated cursor with REPEATABLE READ snapshot, savepoints, and postcommit."""

    def __init__(self, db, registry, is_fresh_cursor=False):
        self._db = db
        self._registry = registry
        self._state = db.snapshot()
        self._dirty_models = set()
        self.postcommit = _SimPostcommit()
        self.closed = False
        self.is_fresh_cursor = is_fresh_cursor

    def _make_env(self, ctx=None):
        return _SimEnv(self._db, self._registry, cursor=self, context=ctx or {})

    def execute(self, sql, params=None):
        sql_low = " ".join(str(sql).lower().split())
        params = params or ()
        self._last_rows = []
        if ("for update nowait" in sql_low or "for update skip locked" in sql_low or "for no key update" in sql_low) and "stock_picking" in sql_low:
            pid = params[0]
            self._db.row_lock_calls.append(pid)
            if pid in self._db.locked_picking_ids:
                if "skip locked" in sql_low:
                    self._last_rows = []
                    return
                raise RuntimeError(f"could not obtain lock on row in relation stock_picking (id={pid})")
            rec = self._state.get("stock.picking", {}).get(pid)
            if rec:
                if "monta_cancel_state" in sql_low:
                    self._last_rows = [(
                        rec.get("state"),
                        rec.get("monta_pushed", False),
                        rec.get("monta_push_state", "none"),
                        rec.get("monta_cancel_state", "none"),
                        rec.get("monta_webshop_order_id", False),
                    )]
                else:
                    self._last_rows = [(
                        rec.get("state"),
                        rec.get("monta_pushed", False),
                        rec.get("monta_push_state", "none"),
                        rec.get("monta_webshop_order_id", False),
                    )]
        elif "pg_try_advisory_xact_lock" in sql_low:
            key = params[0]
            self._db.advisory_lock_calls.append(("try", key))
            if key in self._db.locked_advisory_keys:
                self._last_rows = [(False,)]
            else:
                self._last_rows = [(True,)]
        elif "pg_advisory_xact_lock" in sql_low:
            key = params[0]
            self._db.advisory_lock_calls.append(("wait", key))
            self._last_rows = [(None,)]
        elif "information_schema.columns" in sql_low:
            self._last_rows = [(1,)]

    def fetchone(self):
        return self._last_rows[0] if self._last_rows else None

    @contextlib.contextmanager
    def savepoint(self):
        self._db.savepoint_count += 1
        snap = copy.deepcopy(self._state)
        dirty_snap = set(self._dirty_models)
        try:
            yield
        except Exception:
            self._state = snap
            self._dirty_models = dirty_snap
            raise

    def commit(self):
        # Merge dirty records into shared committed DB
        for mname in list(self._dirty_models):
            self._db.committed.setdefault(mname, {})
            for rid, vals in self._state.get(mname, {}).items():
                self._db.committed[mname][rid] = copy.deepcopy(vals)
        # Also remove deleted records if any
        for mname, rows in list(self._db.committed.items()):
            if mname in self._dirty_models:
                cur_ids = set(self._state.get(mname, {}).keys())
                for rid in list(rows.keys()):
                    if rid not in cur_ids:
                        del rows[rid]
        self._dirty_models.clear()
        self.postcommit.run()

    def rollback(self):
        self._state = self._db.snapshot()
        self._dirty_models.clear()
        self.postcommit.clear()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False


class _SimRegistry:
    def __init__(self, db):
        self._db = db
        self.http_handler = None
        self.http_calls = []

    def in_test_mode(self):
        return True

    def cursor(self):
        self._db.new_cursor_count += 1
        return _SimCursor(self._db, self, is_fresh_cursor=True)


def _match_domain(rec, domain, env):
    def eval_leaf(leaf):
        field, op, val = leaf
        cur = rec
        parts = field.split(".")
        for p in parts:
            if isinstance(cur, _SimRecordSet):
                cur = cur[0] if len(cur) else None
            if cur is None or cur is False:
                cur = False
                break
            if isinstance(cur, dict):
                cur = cur.get(p, False)
            else:
                cur = getattr(cur, p, False)
            # Resolve Many2one stored ID if traversing
            if isinstance(cur, int) and p.endswith("_id") and p != parts[-1]:
                # Best effort lookup
                cur = _resolve_m2o_for_field(env, p, cur)
        if isinstance(cur, _SimRecordSet):
            cur = cur.id if len(cur) == 1 else (cur.ids if len(cur) > 1 else False)
        if isinstance(val, _SimRecordSet):
            val = val.id if len(val) == 1 else val.ids

        if op == "=":
            return cur == val
        if op == "!=":
            return cur != val
        if op == "in":
            return cur in (val or [])
        if op == "not in":
            return cur not in (val or [])
        if op == "<":
            return bool(cur) and cur < val
        if op == "<=":
            return bool(cur) and cur <= val
        if op == ">":
            return bool(cur) and cur > val
        if op == ">=":
            return bool(cur) and cur >= val
        if op == "like":
            return bool(cur) and str(val or "") in str(cur)
        if op == "ilike":
            return bool(cur) and str(val or "").lower() in str(cur).lower()
        if op == "not ilike":
            return not (bool(cur) and str(val or "").lower() in str(cur).lower())
        return False

    idx = 0

    def parse():
        nonlocal idx
        if idx >= len(domain):
            return True
        tok = domain[idx]
        idx += 1
        if tok == "&":
            a = parse()
            b = parse()
            return a and b
        if tok == "|":
            a = parse()
            b = parse()
            return a or b
        if tok == "!":
            return not parse()
        return eval_leaf(tok)

    results = []
    while idx < len(domain):
        results.append(parse())
    return all(results)


_M2O_TARGETS = {
    "sale_id": "sale.order",
    "sale_order_id": "sale.order",
    "picking_id": "stock.picking",
    "company_id": "res.company",
    "partner_id": "res.partner",
    "product_id": "product.product",
    "location_id": "stock.location",
    "location_dest_id": "stock.location",
    "default_location_src_id": "stock.location",
    "default_location_dest_id": "stock.location",
    "lot_stock_id": "stock.location",
    "picking_type_id": "stock.picking.type",
    "out_type_id": "stock.picking.type",
    "warehouse_id": "stock.warehouse",
    "monta_renewal_invoice_id": "account.move",
    "move_id": "account.move",
    "order_id": "sale.order",
    "uom_id": "uom.uom",
    "product_uom": "uom.uom",
    "product_uom_id": "uom.uom",
}


def _resolve_m2o_for_field(env, fname, val):
    if not val:
        target = _M2O_TARGETS.get(fname)
        return env[target].browse() if target else False
    if isinstance(val, _SimRecordSet):
        return val
    target = _M2O_TARGETS.get(fname)
    if target:
        return env[target].browse(val)
    return val


class _SimRecordSet:
    _name = None
    _fields = {}

    def __init__(self, env, ids=()):
        object.__setattr__(self, "env", env)
        object.__setattr__(self, "_ids", tuple(ids))

    @property
    def ids(self):
        return list(self._ids)

    @property
    def id(self):
        return self._ids[0] if len(self._ids) == 1 else (self._ids[0] if self._ids else False)

    def __len__(self):
        return len(self._ids)

    def __bool__(self):
        return bool(self._ids)

    def __iter__(self):
        for i in self._ids:
            yield self.__class__(self.env, (i,))

    def __getitem__(self, item):
        if isinstance(item, slice):
            return self.__class__(self.env, self._ids[item])
        return self.__class__(self.env, (self._ids[item],))

    def __add__(self, other):
        seen = list(self._ids)
        for i in other._ids:
            if i not in seen:
                seen.append(i)
        return self.__class__(self.env, tuple(seen))

    def __eq__(self, other):
        if isinstance(other, _SimRecordSet):
            return self._name == other._name and self._ids == other._ids
        return False

    def __hash__(self):
        return hash((self._name, self._ids))

    def ensure_one(self):
        if len(self._ids) != 1:
            raise ValueError(f"Expected singleton {self._name}, got {len(self._ids)}")
        return self

    def exists(self):
        tbl = self.env.cr._state.get(self._name, {})
        return self.__class__(self.env, tuple(i for i in self._ids if i in tbl))

    def sudo(self):
        return self

    def with_context(self, *args, **kwargs):
        ctx = dict(self.env.context)
        if args and isinstance(args[0], dict):
            ctx.update(args[0])
        ctx.update(kwargs)
        new_env = _SimEnv(self.env._db, self.env.registry, cursor=self.env.cr, context=ctx)
        return self.__class__(new_env, self._ids)

    def browse(self, ids=None):
        if ids is None or ids is False:
            return self.__class__(self.env, ())
        if isinstance(ids, int):
            return self.__class__(self.env, (ids,))
        return self.__class__(self.env, tuple(ids))

    def _raw(self):
        self.ensure_one()
        return self.env.cr._state.get(self._name, {}).get(self._ids[0], {})

    def _defaults(self):
        return {}

    def create(self, vals):
        if isinstance(vals, list):
            res = self.browse()
            for v in vals:
                res = res + self.create(v)
            return res
        rid = self.env._db.alloc_id(self._name)
        data = dict(self._defaults())
        data["id"] = rid
        data.setdefault("create_date", odoo.fields.Datetime.now())
        for k, v in (vals or {}).items():
            if isinstance(v, _SimRecordSet):
                data[k] = v.id if len(v) == 1 else (v.ids if len(v) > 1 else False)
            elif k in ("move_ids", "invoice_line_ids", "order_line") and isinstance(v, list):
                child_model = {
                    "move_ids": "stock.move",
                    "invoice_line_ids": "account.move.line",
                    "order_line": "sale.order.line",
                }[k]
                parent_fk = {
                    "move_ids": "picking_id",
                    "invoice_line_ids": "move_id",
                    "order_line": "order_id",
                }[k]
                child_ids = []
                for cmd in v:
                    if isinstance(cmd, (list, tuple)) and cmd[0] == 0:
                        cv = dict(cmd[2])
                        cv[parent_fk] = rid
                        child_ids.append(self.env[child_model].create(cv).id)
                data[k] = child_ids
            else:
                data[k] = v
        tbl = self.env.cr._state.setdefault(self._name, {})
        tbl[rid] = data
        self.env.cr._dirty_models.add(self._name)
        return self.browse(rid)

    def write(self, vals):
        tbl = self.env.cr._state.setdefault(self._name, {})
        for rid in self._ids:
            if rid not in tbl:
                continue
            for k, v in (vals or {}).items():
                if isinstance(v, _SimRecordSet):
                    tbl[rid][k] = v.id if len(v) == 1 else (v.ids if len(v) > 1 else False)
                else:
                    tbl[rid][k] = v
        self.env.cr._dirty_models.add(self._name)
        return True

    def unlink(self):
        tbl = self.env.cr._state.get(self._name, {})
        for rid in self._ids:
            tbl.pop(rid, None)
        self.env.cr._dirty_models.add(self._name)
        return True

    def search(self, domain, limit=None, order=None):
        tbl = self.env.cr._state.get(self._name, {})
        matches = []
        for rid in sorted(tbl.keys()):
            rec = self.browse(rid)
            if _match_domain(rec, domain, self.env):
                matches.append(rid)
        if order:
            specs = [s.strip() for s in order.split(",") if s.strip()]
            for spec in reversed(specs):
                parts = spec.split()
                fld = parts[0]
                desc = len(parts) > 1 and parts[1].lower() == "desc"

                def _key(r_id, _fld=fld):
                    v = tbl[r_id].get(_fld)
                    if v is None or v is False:
                        return (1, "")
                    return (0, v)

                matches.sort(key=_key, reverse=desc)
        if limit is not None:
            matches = matches[:limit]
        return self.browse(matches)

    def search_count(self, domain):
        return len(self.search(domain))

    def filtered(self, fn):
        return self.browse([r.id for r in self if fn(r)])

    def sorted(self, key=None, reverse=False):
        recs = list(self)
        recs.sort(key=key, reverse=reverse)
        return self.browse([r.id for r in recs])

    def mapped(self, path):
        if callable(path):
            return [path(r) for r in self]
        parts = path.split(".")
        cur = list(self)
        for p in parts:
            nxt = []
            for item in cur:
                val = getattr(item, p, False)
                if isinstance(val, _SimRecordSet):
                    nxt.extend(list(val))
                elif isinstance(val, list):
                    nxt.extend(val)
                elif val is not None and val is not False:
                    nxt.append(val)
            cur = nxt
        if cur and all(isinstance(x, _SimRecordSet) for x in cur):
            cls = cur[0].__class__
            ids = []
            for x in cur:
                for i in x._ids:
                    if i not in ids:
                        ids.append(i)
            return cls(self.env, tuple(ids))
        return cur

    def message_post(self, body="", **kwargs):
        self.ensure_one()
        raw = self._raw()
        raw.setdefault("_messages", []).append(str(body))
        self.env.cr._dirty_models.add(self._name)
        return True

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if len(self._ids) == 0:
            if name in _M2O_TARGETS:
                return self.env[_M2O_TARGETS[name]].browse()
            return False
        raw = self._raw()
        if name in ("move_ids", "invoice_line_ids", "order_line", "picking_ids", "invoice_ids", "sale_line_ids"):
            return self._resolve_x2m(name, raw)
        val = raw.get(name, self._defaults().get(name, False))
        if name in _M2O_TARGETS:
            return _resolve_m2o_for_field(self.env, name, val)
        return val

    def _resolve_x2m(self, name, raw):
        if name == "picking_ids" and self._name == "sale.order":
            return self.env["stock.picking"].search([("sale_id", "=", self.id)])
        if name == "invoice_ids" and self._name == "sale.order":
            invs = []
            for inv in self.env["account.move"].search([]):
                if inv.sale_order_id and inv.sale_order_id.id == self.id:
                    invs.append(inv.id)
                elif inv.invoice_origin == self.name:
                    invs.append(inv.id)
                else:
                    for ln in inv.invoice_line_ids:
                        if ln.sale_line_ids and any(sl.order_id.id == self.id for sl in ln.sale_line_ids):
                            invs.append(inv.id)
                            break
            return self.env["account.move"].browse(invs)
        if name == "move_ids" and self._name == "stock.picking":
            return self.env["stock.move"].search([("picking_id", "=", self.id)])
        if name == "invoice_line_ids" and self._name == "account.move":
            return self.env["account.move.line"].search([("move_id", "=", self.id)])
        if name == "order_line" and self._name == "sale.order":
            return self.env["sale.order.line"].search([("order_id", "=", self.id)])
        if name == "sale_line_ids" and self._name == "account.move.line":
            ids = raw.get("sale_line_ids") or []
            return self.env["sale.order.line"].browse(ids)
        return self.env["sale.order"].browse()


class _SimCompany(_SimRecordSet):
    _name = "res.company"
    _fields = {"name": True, "display_name": True}

    def _defaults(self):
        return {"name": "Moyee", "display_name": "Moyee"}


class _SimPartner(_SimRecordSet):
    _name = "res.partner"
    _fields = {"name": True, "mollie_customer_id": True, "mollie_mandate_id": True, "mollie_mandate_status": True}

    def _defaults(self):
        return {
            "name": "Customer",
            "mollie_customer_id": "cst_test",
            "mollie_mandate_id": "mdt_test",
            "mollie_mandate_status": "valid",
        }


class _SimUom(_SimRecordSet):
    _name = "uom.uom"
    _fields = {"name": True}

    def _defaults(self):
        return {"name": "Units"}


class _SimProduct(_SimRecordSet):
    _name = "product.product"
    _fields = {"name": True, "display_name": True, "default_code": True, "type": True, "tracking": True, "uom_id": True}

    def _defaults(self):
        return {"name": "Coffee 250g", "display_name": "Coffee 250g", "default_code": "COF-250", "type": "consu", "tracking": "none"}


class _SimLocation(_SimRecordSet):
    _name = "stock.location"
    _fields = {"name": True, "display_name": True}


class _SimPickingType(_SimRecordSet):
    _name = "stock.picking.type"
    _fields = {"code": True, "company_id": True, "default_location_src_id": True, "default_location_dest_id": True}

    def _defaults(self):
        return {"code": "outgoing"}


class _SimWarehouse(_SimRecordSet):
    _name = "stock.warehouse"
    _fields = {"name": True, "company_id": True, "out_type_id": True, "lot_stock_id": True}


class _SimConfig(_SimRecordSet):
    _name = "monta.config"
    _fields = {
        "enabled": True,
        "base_url": True,
        "username": True,
        "password": True,
        "is_staging_mode": True,
        "use_fixed_renewal_order_id": True,
        "validate_only_on_monta_shipped": True,
        "enable_route_filter": True,
        "route_filter_skip_subscriptions": True,
        "allowed_company_ids": True,
        "bun_picking_type_id": True,
        "bun_location_id": True,
    }

    def _defaults(self):
        return {
            "enabled": True,
            "base_url": "https://api-v6.monta.nl",
            "username": "user",
            "password": "pwd",
            "is_staging_mode": False,
            "use_fixed_renewal_order_id": False,
            "validate_only_on_monta_shipped": True,
            "enable_route_filter": False,
            "route_filter_skip_subscriptions": True,
            "allowed_company_ids": [],
            "bun_picking_type_id": False,
            "bun_location_id": False,
        }

    def get_singleton(self):
        rec = self.search([], limit=1)
        if not rec:
            rec = self.create({})
        return rec

    def get_for_company(self, company):
        cfg = self.get_singleton()
        if not cfg.enabled:
            return None
        return cfg

    def notify_alert(self, subject, body_text, target_record=None):
        return True


class _SimICP(_SimRecordSet):
    _name = "ir.config_parameter"
    _fields = {"key": True, "value": True}

    def get_param(self, key, default=False):
        rec = self.search([("key", "=", key)], limit=1)
        return rec.value if rec else default

    def set_param(self, key, value):
        rec = self.search([("key", "=", key)], limit=1)
        if rec:
            rec.write({"value": str(value)})
        else:
            self.create({"key": key, "value": str(value)})
        return True


class _SimSaleLog(_SimRecordSet):
    _name = "monta.sale.log"
    _fields = {"name": True, "level": True, "category": True, "log_data": True, "sale_order_id": True, "picking_id": True}

    def log_event(self, name="", payload=None, level="info", sale_order=None, picking=None, category=None):
        return self.create({
            "name": name,
            "level": level,
            "category": category or "",
            "log_data": json.dumps(payload or {}, default=str),
            "sale_order_id": sale_order.id if sale_order else False,
            "picking_id": picking.id if picking else False,
        })


class _SimSaleOrderLine(_SimRecordSet):
    _name = "sale.order.line"
    _fields = {"order_id": True, "product_id": True, "product_uom_qty": True, "product_uom": True}


class _SimAccountMoveLine(_SimRecordSet):
    _name = "account.move.line"
    _fields = {
        "move_id": True,
        "product_id": True,
        "quantity": True,
        "product_uom_id": True,
        "sale_line_ids": True,
        "deferred_start_date": True,
    }


class _SimStockMove(_SimRecordSet):
    _name = "stock.move"
    _fields = {
        "name": True,
        "picking_id": True,
        "product_id": True,
        "product_uom_qty": True,
        "quantity": True,
        "product_uom": True,
        "location_id": True,
        "location_dest_id": True,
        "sale_line_id": True,
        "company_id": True,
        "state": True,
    }

    def _defaults(self):
        return {"state": "draft", "quantity": 0.0}


if not HAS_ODOO:
    class _SimOrderStatus(_SimRecordSet):
        _name = "monta.order.status"
        _table = "monta_order_status"
        _fields = {
            "order_name": True,
            "order_kind": True,
            "sale_order_id": True,
            "picking_id": True,
            "status": True,
            "monta_raw_status": True,
            "status_code": True,
            "source": True,
            "delivery_message": True,
            "track_trace": True,
            "delivery_date": True,
            "status_raw": True,
            "monta_order_ref": True,
            "monta_account_key": True,
            "last_sync": True,
        }

        _current_account_key = RealOrderStatus._current_account_key
        _has_monta_account_key_column = RealOrderStatus._has_monta_account_key_column
        _base_upsert_domain_vals = RealOrderStatus._base_upsert_domain_vals
        upsert_for_order = RealOrderStatus.upsert_for_order
        upsert_for_renewal = RealOrderStatus.upsert_for_renewal
        action_manual_send_to_monta = RealOrderStatus.action_manual_send_to_monta

    class _SimRetry(_SimRecordSet):
        _name = "monta.confirmation.retry"
        _fields = {
            "picking_id": True,
            "sale_order_id": True,
            "operation_type": True,
            "monta_ref": True,
            "state": True,
            "attempt_count": True,
            "max_attempts": True,
            "first_failed_at": True,
            "last_attempt_at": True,
            "next_retry_at": True,
            "resolved_at": True,
            "last_error": True,
            "payload_json": True,
        }

        def _defaults(self):
            return {"state": "pending", "attempt_count": 1, "max_attempts": 6}

        _compute_backoff_next_dt = RealRetry._compute_backoff_next_dt
        record_failure = RealRetry.record_failure
        mark_resolved = RealRetry.mark_resolved
        _execute_single_retry = RealRetry._execute_single_retry
        _monta_in_test_mode = RealRetry._monta_in_test_mode
        _monta_commit_cursor = RealRetry._monta_commit_cursor
        process_due_cancel_retries = RealRetry.process_due_cancel_retries
        process_due_retries = RealRetry.process_due_retries

    class _SimOutboundSvc(_SimRecordSet):
        _name = "monta.outbound.import.service"
        _is_odoo_originated_order = RealOutboundSvc._is_odoo_originated_order

    class _SimSaleOrder(_SimRecordSet):
        _name = "sale.order"
        _fields = {
            "name": True,
            "state": True,
            "company_id": True,
            "partner_id": True,
            "warehouse_id": True,
            "is_subscription": True,
            "subscription_state": True,
            "plan_id": True,
            "monta_bun_import": True,
            "monta_order_id": True,
            "monta_status": True,
            "monta_status_group": True,
            "monta_delivery_type": types.SimpleNamespace(selection=[("standard", "Standard Delivery")]),
            "monta_needs_sync": True,
            "monta_retry_count": True,
            "create_date": True,
        }

        def _defaults(self):
            return {
                "state": "sale",
                "is_subscription": False,
                "subscription_state": False,
                "plan_id": False,
                "monta_bun_import": False,
                "monta_order_id": False,
                "monta_status": False,
                "monta_status_group": False,
                "monta_delivery_type": "standard",
                "monta_needs_sync": False,
                "monta_retry_count": 0,
            }

        def _is_company_allowed(self):
            return bool(self.env["monta.config"].get_for_company(self.company_id))

        def _prepare_monta_order_payload(self):
            return {
                "WebshopOrderId": self.name,
                "Reference": self.name,
                "Lines": [],
                "Invoice": {},
            }

        def _prepare_monta_lines_from_components(self, components):
            return [
                {"Sku": p.default_code or f"SKU-{p.id}", "OrderedQuantity": int(q)}
                for p, q in components
            ]

        def _monta_request(self, method, path, payload=None, headers=None):
            self.env.registry.http_calls.append((method, path, copy.deepcopy(payload)))
            if self.env.registry.http_handler:
                return self.env.registry.http_handler(method, path, payload)
            return 200, {"OrderId": 999, "WebshopOrderId": (payload or {}).get("WebshopOrderId")}

        _monta_find_active_subscriptions = RealSubSync._monta_find_active_subscriptions
        _monta_has_valid_mollie_mandate = RealSubSync._monta_has_valid_mollie_mandate
        _monta_get_unprocessed_renewal_invoices = RealSubSync._monta_get_unprocessed_renewal_invoices
        _monta_find_existing_period_delivery_in_env = RealSubSync._monta_find_existing_period_delivery_in_env
        _monta_check_existing_delivery_both_cursors = RealSubSync._monta_check_existing_delivery_both_cursors
        _monta_create_subscription_delivery = RealSubSync._monta_create_subscription_delivery
        _monta_backfill_status_groups = RealStatusSyncSO._monta_backfill_status_groups
        _monta_get_base_pickings = RealStatusSyncSO._monta_get_base_pickings
        _action_send_to_monta = importlib.import_module("monta_pkg.models.sale_order").SaleOrder._action_send_to_monta

    class _SimAccountMoveBase(_SimRecordSet):
        _name = "account.move"

        def _post(self, soft=True):
            for m in self:
                m.write({"state": "posted"})
            return self

    class _SimAccountMove(RealAccountMove, _SimAccountMoveBase):
        _name = "account.move"
        _fields = {
            "name": True,
            "state": True,
            "move_type": True,
            "invoice_origin": True,
            "invoice_date": True,
            "date": True,
            "amount_total": True,
            "payment_state": True,
            "sale_order_id": True,
            "create_date": True,
        }

        def _defaults(self):
            return {
                "state": "draft",
                "move_type": "out_invoice",
                "amount_total": 25.0,
                "payment_state": "not_paid",
            }

    class _SimStockPickingBase(_SimRecordSet):
        _name = "stock.picking"

        def action_confirm(self):
            for p in self:
                if p.state == "draft":
                    p.write({"state": "confirmed"})
            return True

        def action_assign(self):
            for p in self:
                if p.state == "confirmed":
                    p.write({"state": "assigned"})
            return True

        def action_cancel(self):
            for p in self:
                p.write({"state": "cancel"})
            return True

        def button_validate(self):
            for p in self:
                p.write({"state": "done"})
            return True

    class _SimStockPicking(RealStockPicking, _SimStockPickingBase):
        _name = "stock.picking"
        _fields = {
            "name": True,
            "state": True,
            "picking_type_id": True,
            "picking_type_code": True,
            "partner_id": True,
            "origin": True,
            "sale_id": True,
            "location_id": True,
            "location_dest_id": True,
            "company_id": True,
            "move_type": True,
            "monta_pushed": True,
            "monta_webshop_order_id": True,
            "monta_last_push": True,
            "monta_bun_import": True,
            "monta_status": True,
            "monta_status_group": True,
            "monta_renewal_invoice_id": True,
            "monta_renewal_period_start": True,
            "monta_is_extra_delivery": True,
            "monta_push_state": True,
            "monta_push_queued_at": True,
            "monta_push_error": True,
            "monta_push_attempts": True,
            "monta_push_next_retry_at": True,
            "monta_push_last_error_kind": True,
            "monta_cancel_state": True,
            "monta_cancel_error": True,
            "monta_cancel_requested_at": True,
            "create_date": True,
        }

        def _defaults(self):
            return {
                "state": "draft",
                "picking_type_code": "outgoing",
                "monta_pushed": False,
                "monta_webshop_order_id": False,
                "monta_last_push": False,
                "monta_bun_import": False,
                "monta_status": False,
                "monta_status_group": False,
                "monta_renewal_invoice_id": False,
                "monta_renewal_period_start": False,
                "monta_is_extra_delivery": False,
                "monta_push_state": "none",
                "monta_push_queued_at": False,
                "monta_push_error": False,
                "monta_push_attempts": 0,
                "monta_push_next_retry_at": False,
                "monta_push_last_error_kind": False,
                "monta_cancel_state": "none",
                "monta_cancel_error": False,
                "monta_cancel_requested_at": False,
            }

        def create(self, vals):
            if isinstance(vals, dict) and not vals.get("name"):
                vals = dict(vals)
                vals["name"] = f"WH/OUT/{self.env._db.next_ids.get('stock.picking', 0) + 1:05d}"
            return super().create(vals)

        def copy(self, default=None):
            self.ensure_one()
            raw = copy.deepcopy(self._raw())
            # Strip copy=False fields just like Odoo
            for k in (
                "id", "name", "_messages", "create_date",
                "monta_pushed", "monta_webshop_order_id", "monta_last_push",
                "monta_bun_import", "monta_status", "monta_status_group",
                "monta_renewal_invoice_id", "monta_renewal_period_start",
                "monta_is_extra_delivery", "monta_push_state",
                "monta_push_queued_at", "monta_push_error",
                "monta_push_attempts", "monta_push_next_retry_at",
                "monta_push_last_error_kind",
            ):
                raw.pop(k, None)
            raw["state"] = "draft"
            raw.pop("move_ids", None)
            if default:
                raw.update(default)
            copied = self.create(raw)
            for m in self.move_ids:
                self.env["stock.move"].create({
                    "name": m.name,
                    "picking_id": copied.id,
                    "product_id": m.product_id.id,
                    "product_uom_qty": m.product_uom_qty,
                    "product_uom": m.product_uom.id if m.product_uom else False,
                    "location_id": m.location_id.id if m.location_id else False,
                    "location_dest_id": m.location_dest_id.id if m.location_dest_id else False,
                    "company_id": m.company_id.id if m.company_id else False,
                })
            return copied

        _monta_log_not_sent_reason = RealStockPicking._monta_log_not_sent_reason
        _is_monta_push_eligible = RealStockPicking._is_monta_push_eligible
        _monta_is_first_delivery = RealStockPicking._monta_is_first_delivery
        _monta_extract_invoice_deferred_start_date = RealStockPicking._monta_extract_invoice_deferred_start_date
        _monta_is_first_posted_invoice = RealStockPicking._monta_is_first_posted_invoice
        _monta_is_base_webshop_id = RealStockPicking._monta_is_base_webshop_id
        _monta_is_renewal_picking = RealStockPicking._monta_is_renewal_picking
        _monta_resolve_picking_invoice = RealStockPicking._monta_resolve_picking_invoice
        _monta_next_extra_webshop_order_id = RealStockPicking._monta_next_extra_webshop_order_id
        _monta_find_blocking_other_picking = RealStockPicking._monta_find_blocking_other_picking
        _monta_record_push_error = RealStockPicking._monta_record_push_error
        _monta_record_push_pending = RealStockPicking._monta_record_push_pending
        _monta_make_webshop_order_id = RealStockPicking._monta_make_webshop_order_id
        _prepare_monta_lines = RealStockPicking._prepare_monta_lines
        _monta_prepare_payload = RealStockPicking._monta_prepare_payload
        _monta_delivery_label = RealStockPicking._monta_delivery_label
        _monta_format_qty = RealStockPicking._monta_format_qty
        _monta_move_has_valid_lots = RealStockPicking._monta_move_has_valid_lots
        _monta_find_missing_lot_moves = RealStockPicking._monta_find_missing_lot_moves
        _monta_format_waiting_lot_message = RealStockPicking._monta_format_waiting_lot_message
        _monta_post_lot_note_once = RealStockPicking._monta_post_lot_note_once
        _monta_mark_waiting_for_lot = RealStockPicking._monta_mark_waiting_for_lot
        _monta_clear_waiting_for_lot = RealStockPicking._monta_clear_waiting_for_lot
        _monta_backdate_done_picking = RealStockPicking._monta_backdate_done_picking
        _monta_record_lot_source_on_done = RealStockPicking._monta_record_lot_source_on_done
        _monta_handle_validation_not_done = RealStockPicking._monta_handle_validation_not_done
        _monta_apply_target_quantities_preserving_lots = RealStockPicking._monta_apply_target_quantities_preserving_lots
        _monta_get_cached_waiting_target_qty = RealStockPicking._monta_get_cached_waiting_target_qty
        _monta_auto_validate_immediately = RealStockPicking._monta_auto_validate_immediately
        _monta_in_test_mode = RealStockPicking._monta_in_test_mode
        _monta_acquire_picking_row_lock = RealStockPicking._monta_acquire_picking_row_lock
        _monta_try_advisory_xact_lock = RealStockPicking._monta_try_advisory_xact_lock
        _monta_is_transient_push_failure = RealStockPicking._monta_is_transient_push_failure
        _monta_verify_duplicate_exists = RealStockPicking._monta_verify_duplicate_exists
        _monta_finalize_sent_picking = RealStockPicking._monta_finalize_sent_picking
        _monta_queue_push_after_commit = RealStockPicking._monta_queue_push_after_commit
        _monta_dispatch_postcommit_ids = RealStockPicking._monta_dispatch_postcommit_ids
        _cron_monta_process_pending_pushes = RealStockPicking._cron_monta_process_pending_pushes
        _monta_queue_locked_push_retry = RealStockPicking._monta_queue_locked_push_retry
        _monta_execute_push_locked = RealStockPicking._monta_execute_push_locked
        action_push_to_monta = RealStockPicking.action_push_to_monta
        _monta_is_duplicate_exists_error = RealStockPicking._monta_is_duplicate_exists_error
        _monta_extract_monta_ref = RealStockPicking._monta_extract_monta_ref
        action_confirm = RealStockPicking.action_confirm
        _monta_needs_cancel_after_uncertain_push = RealStockPicking._monta_needs_cancel_after_uncertain_push
        action_cancel = RealStockPicking.action_cancel
        action_send_renewal_to_monta = RealStockPicking.action_send_renewal_to_monta
        _monta_is_base_picking_of_so = RealStatusSyncPicking._monta_is_base_picking_of_so
        _monta_candidate_reference = RealStatusSyncPicking._monta_candidate_reference


class _SimEnv:
    def __init__(self, db=None, registry=None, cursor=None, context=None):
        self._db = db or _SimDB()
        self.registry = registry or _SimRegistry(self._db)
        self.cr = cursor or _SimCursor(self._db, self.registry)
        self.context = dict(context or {})
        self._models = {}
        if not HAS_ODOO:
            self._models = {
                "res.company": _SimCompany(self),
                "res.partner": _SimPartner(self),
                "uom.uom": _SimUom(self),
                "product.product": _SimProduct(self),
                "stock.location": _SimLocation(self),
                "stock.picking.type": _SimPickingType(self),
                "stock.warehouse": _SimWarehouse(self),
                "monta.config": _SimConfig(self),
                "ir.config_parameter": _SimICP(self),
                "monta.sale.log": _SimSaleLog(self),
                "monta.order.status": _SimOrderStatus(self),
                "monta.confirmation.retry": _SimRetry(self),
                "monta.outbound.import.service": _SimOutboundSvc(self),
                "sale.order": _SimSaleOrder(self),
                "sale.order.line": _SimSaleOrderLine(self),
                "account.move": _SimAccountMove(self),
                "account.move.line": _SimAccountMoveLine(self),
                "stock.picking": _SimStockPicking(self),
                "stock.move": _SimStockMove(self),
            }

    def __getitem__(self, name):
        return self._models[name]

    def __contains__(self, name):
        return name in self._models

    @property
    def company(self):
        return self["res.company"].search([], limit=1)

    def ref(self, xmlid, raise_if_not_found=True):
        if xmlid == "stock.stock_location_customers":
            return self["stock.location"].search([("name", "=", "Customers")], limit=1)
        return None


# ==============================================================================
# Local Unit Tests (skipped automatically inside real Odoo)
# ==============================================================================
@unittest.skipIf(HAS_ODOO, "Simulated ORM suite runs locally only; real Odoo runs TestStep2NoDoubleRenewalsOdoo")
class TestStep2NoDoubleRenewalsUnit(unittest.TestCase):

    def setUp(self):
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 0, 0)
        self.db = _SimDB()
        self.registry = _SimRegistry(self.db)
        self.env = _SimEnv(self.db, self.registry)

        self.company = self.env["res.company"].create({"name": "Moyee"})
        self.partner = self.env["res.partner"].create({"name": "Alice"})
        self.uom = self.env["uom.uom"].create({"name": "Units"})
        self.product = self.env["product.product"].create({
            "name": "Coffee 250g",
            "default_code": "COF-250",
            "type": "consu",
            "uom_id": self.uom.id,
        })
        self.loc_stock = self.env["stock.location"].create({"name": "Stock"})
        self.loc_cust = self.env["stock.location"].create({"name": "Customers"})
        self.out_type = self.env["stock.picking.type"].create({
            "code": "outgoing",
            "company_id": self.company.id,
            "default_location_src_id": self.loc_stock.id,
            "default_location_dest_id": self.loc_cust.id,
        })
        self.wh = self.env["stock.warehouse"].create({
            "name": "WH",
            "company_id": self.company.id,
            "out_type_id": self.out_type.id,
            "lot_stock_id": self.loc_stock.id,
        })
        self.cfg = self.env["monta.config"].create({
            "enabled": True,
            "use_fixed_renewal_order_id": True,
            "is_staging_mode": False,
            "validate_only_on_monta_shipped": True,
        })
        self.env.cr.commit()

    def tearDown(self):
        odoo.fields.Datetime._now_override = None

    # ---- helpers ----
    def _new_tx_env(self):
        cr = _SimCursor(self.db, self.registry)
        return _SimEnv(self.db, self.registry, cursor=cr)

    def _make_sub_so(self, env, name="C12345", partner=None):
        so = env["sale.order"].create({
            "name": name,
            "state": "sale",
            "company_id": self.company.id,
            "partner_id": (partner or self.partner).id,
            "warehouse_id": self.wh.id,
            "is_subscription": True,
            "subscription_state": "3_progress",
            "order_line": [(0, 0, {
                "product_id": self.product.id,
                "product_uom_qty": 2.0,
                "product_uom": self.uom.id,
            })],
        })
        return so

    def _make_normal_so(self, env, name="S90001"):
        return env["sale.order"].create({
            "name": name,
            "state": "sale",
            "company_id": self.company.id,
            "partner_id": self.partner.id,
            "warehouse_id": self.wh.id,
            "is_subscription": False,
            "subscription_state": False,
            "order_line": [(0, 0, {
                "product_id": self.product.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
            })],
        })

    def _make_invoice(self, env, so, name, deferred_start_date=False, invoice_date=None, extra_lines=None):
        sol = so.order_line[0]
        lines = [(0, 0, {
            "product_id": self.product.id,
            "quantity": 2.0,
            "price_total": 25.0,
            "product_uom_id": self.uom.id,
            "sale_line_ids": [sol.id],
            "deferred_start_date": deferred_start_date,
        })]
        if extra_lines:
            lines.extend(extra_lines)
        return env["account.move"].create({
            "name": name,
            "state": "draft",
            "move_type": "out_invoice",
            "invoice_origin": so.name,
            "sale_order_id": so.id,
            "invoice_date": invoice_date or date(2027, 1, 15),
            "date": invoice_date or date(2027, 1, 15),
            "amount_total": 25.0,
            "invoice_line_ids": lines,
        })

    def _make_initial_posted_invoice_and_delivery(self, env, so, inv_name="INV/0001", period_start=date(2026, 12, 15)):
        inv1 = self._make_invoice(env, so, inv_name, deferred_start_date=period_start, invoice_date=period_start)
        inv1.write({"state": "posted"})
        p1 = env["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": so.partner_id.id,
            "origin": f"{so.name} (Subscription Renewal - {inv_name})",
            "sale_id": so.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "done",
            "monta_pushed": True,
            "monta_push_state": "sent",
            "monta_webshop_order_id": so.name,
            "monta_renewal_invoice_id": inv1.id,
            "monta_renewal_period_start": period_start,
            "move_ids": [(0, 0, {
                "name": self.product.name,
                "product_id": self.product.id,
                "product_uom_qty": 2.0,
                "product_uom": self.uom.id,
                "location_id": self.loc_stock.id,
                "location_dest_id": self.loc_cust.id,
                "company_id": self.company.id,
            })],
        })
        return inv1, p1

    def _messages(self, rec):
        return list(rec._raw().get("_messages", []))

    # ------------------------------------------------------------------
    # 1. Point 1: deferred_start_date only (earliest on product lines); empty -> error & open
    # ------------------------------------------------------------------
    def test_01_start_date_uses_earliest_deferred_start_date_only_and_errors_when_empty(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C12345")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # Two product lines with different deferred_start_dates + non-product line with earlier date (ignored)
        env2 = self._new_tx_env()
        so2 = env2["sale.order"].browse(so.id)
        inv2 = self._make_invoice(
            env2,
            so2,
            "INV/0002",
            deferred_start_date=date(2027, 1, 20),
            invoice_date=date(2027, 1, 25),  # different from deferred_start_date
            extra_lines=[
                (0, 0, {
                    "product_id": self.product.id,
                    "quantity": 1.0,
                    "product_uom_id": self.uom.id,
                    "deferred_start_date": date(2027, 1, 15),
                }),
                (0, 0, {
                    "product_id": False,  # note/section/tax line must be ignored
                    "quantity": 0.0,
                    "deferred_start_date": date(2027, 1, 1),
                }),
            ],
        )
        inv2._post()
        # No HTTP before commit!
        self.assertEqual(len(self.registry.http_calls), 0)
        env2.cr.commit()

        # Earliest product deferred_start_date = 2027-01-15 -> C12345-20270115
        self.assertEqual(len(self.registry.http_calls), 1)
        self.assertEqual(self.registry.http_calls[0][2]["WebshopOrderId"], "C12345-20270115")

        # Empty deferred_start_date -> NOT sent, delivery open, error visible (never invoice_date / today)
        self.registry.http_calls.clear()
        env3 = self._new_tx_env()
        so3 = env3["sale.order"].browse(so.id)
        inv3 = self._make_invoice(
            env3, so3, "INV/0003", deferred_start_date=False, invoice_date=date(2027, 2, 15)
        )
        inv3._post()
        env3.cr.commit()

        self.assertEqual(len(self.registry.http_calls), 0, "Empty deferred_start_date must never send")
        check = self._new_tx_env()
        p3 = check["stock.picking"].search([("origin", "like", "INV/0003")], limit=1)
        self.assertTrue(p3)
        self.assertFalse(p3.monta_pushed)
        self.assertFalse(p3.monta_webshop_order_id)
        self.assertEqual(p3.monta_push_state, "error")
        self.assertNotIn(p3.state, ("done", "cancel"))
        self.assertIn("deferred_start_date", p3.monta_push_error)

    # ------------------------------------------------------------------
    # 2. Core Step 2: Rollback after creation + next-day retry -> same number, one order in Monta
    # ------------------------------------------------------------------
    def test_02_rollback_and_next_day_retry_same_number_one_order(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C12345")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # Day 1 (21 Sept): invoice posted, delivery created & queued, then transaction ROLLS BACK
        odoo.fields.Datetime._now_override = datetime(2026, 9, 21, 8, 0, 0)
        tx1 = self._new_tx_env()
        so1 = tx1["sale.order"].browse(so.id)
        inv_day1 = self._make_invoice(
            tx1, so1, "INV/SEP-1", deferred_start_date=date(2026, 9, 21), invoice_date=date(2026, 9, 21)
        )
        inv_day1._post()
        self.assertEqual(len(self.registry.http_calls), 0, "No POST before commit")
        tx1.cr.rollback()
        self.assertEqual(len(self.registry.http_calls), 0, "Rollback must discard postcommit -> zero POSTs")

        # Day 2 (22 Sept): cron runs again; invoice_date is 22 Sept, deferred_start_date is still 21 Sept
        odoo.fields.Datetime._now_override = datetime(2026, 9, 22, 8, 0, 0)
        tx2 = self._new_tx_env()
        so2 = tx2["sale.order"].browse(so.id)
        inv_day2 = self._make_invoice(
            tx2, so2, "INV/SEP-2", deferred_start_date=date(2026, 9, 21), invoice_date=date(2026, 9, 22)
        )
        inv_day2._post()
        tx2.cr.commit()

        posts = [c for c in self.registry.http_calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2]["WebshopOrderId"], "C12345-20260921")

    # ------------------------------------------------------------------
    # 3. Two months of one order -> two numbers; two orders of same customer same day -> two numbers
    # ------------------------------------------------------------------
    def test_03_two_months_and_two_orders_same_customer_same_day(self):
        env = self._new_tx_env()
        so1 = self._make_sub_so(env, "C12345")
        so2 = self._make_sub_so(env, "C12346")
        self._make_initial_posted_invoice_and_delivery(env, so1, "INV/A0", date(2026, 12, 15))
        self._make_initial_posted_invoice_and_delivery(env, so2, "INV/B0", date(2026, 12, 15))
        env.cr.commit()

        tx = self._new_tx_env()
        s1 = tx["sale.order"].browse(so1.id)
        s2 = tx["sale.order"].browse(so2.id)
        self._make_invoice(tx, s1, "INV/A1", deferred_start_date=date(2027, 1, 15))._post()
        self._make_invoice(tx, s1, "INV/A2", deferred_start_date=date(2027, 2, 15))._post()
        self._make_invoice(tx, s2, "INV/B1", deferred_start_date=date(2027, 1, 15))._post()
        tx.cr.commit()

        sent_wids = [c[2]["WebshopOrderId"] for c in self.registry.http_calls if c[0] == "POST"]
        self.assertEqual(sent_wids, ["C12345-20270115", "C12345-20270215", "C12346-20270115"])

    # ------------------------------------------------------------------
    # 4. Point 2 + Correction to Point 2: "already exists" -> GET active / blocked / cancelled / deleted / GET fail / used by another
    # ------------------------------------------------------------------
    def test_04_already_exists_verified_via_get_all_outcomes(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C20001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        dup_body = {"OrderInvalidReasons": [{"Message": "An order with that Webshop Order ID already exists"}]}

        def run_case(inv_name, dt, get_resp):
            self.registry.http_calls.clear()

            def handler(method, path, payload):
                if method == "POST":
                    return 400, dup_body
                if method == "GET":
                    if isinstance(get_resp, Exception):
                        raise get_resp
                    return get_resp
                return 200, {}

            self.registry.http_handler = handler
            tx = self._new_tx_env()
            s = tx["sale.order"].browse(so.id)
            self._make_invoice(tx, s, inv_name, deferred_start_date=dt)._post()
            tx.cr.commit()
            chk = self._new_tx_env()
            return chk["stock.picking"].search([("origin", "like", inv_name)], limit=1)

        # (a) Active order -> sent + log note
        p_active = run_case("INV/ACT", date(2027, 1, 15), (200, {"Order": {"WebshopOrderId": "C20001-20270115", "Status": "In progress"}}))
        self.assertTrue(p_active.monta_pushed)
        self.assertEqual(p_active.monta_push_state, "sent")
        self.assertTrue(any("already existed" in m.lower() for m in self._messages(p_active)))

        # (b) Blocked order -> SENT + warning "Order is in Monta but blocked" with reason
        p_blocked = run_case("INV/BLK", date(2027, 2, 15), (200, {"Order": {"WebshopOrderId": "C20001-20270215", "Blocked": True, "BlockedMessage": "Unknown postcode"}}))
        self.assertTrue(p_blocked.monta_pushed)
        self.assertEqual(p_blocked.monta_push_state, "sent")
        self.assertEqual(p_blocked.monta_status_group, "blocked")
        blk_msgs = self._messages(p_blocked)
        self.assertTrue(any("Order is in Monta but blocked" in m and "Unknown postcode" in m for m in blk_msgs))

        # (c) Cancelled in Monta -> ERROR, delivery stays open, hint to mark as extra
        p_cancel = run_case("INV/CXL", date(2027, 3, 15), (200, {"Order": {"WebshopOrderId": "C20001-20270315", "IsCancelled": True, "Status": "Cancelled"}}))
        self.assertFalse(p_cancel.monta_pushed)
        self.assertEqual(p_cancel.monta_push_state, "error")
        self.assertIn("Mark this as an extra delivery to send it again.", p_cancel.monta_push_error)

        # (d) Deleted (404) -> ERROR, delivery stays open
        p_404 = run_case("INV/DEL", date(2027, 4, 15), (404, {}))
        self.assertFalse(p_404.monta_pushed)
        self.assertEqual(p_404.monta_push_state, "error")
        self.assertIn("Mark this as an extra delivery to send it again.", p_404.monta_push_error)

        # (e) GET fails (503) -> stays PENDING, no confirmation retry created
        p_get_fail = run_case("INV/G503", date(2027, 5, 15), (503, {"error": "down"}))
        self.assertFalse(p_get_fail.monta_pushed)
        self.assertEqual(p_get_fail.monta_push_state, "pending")
        chk = self._new_tx_env()
        self.assertEqual(chk["monta.confirmation.retry"].search_count([("picking_id", "=", p_get_fail.id)]), 0)

    # ------------------------------------------------------------------
    # 5. Point 9 + Correction 4: Sent order cancelled in Monta, then sent again;
    #    mark extra after error -> gets -EXTRA1 + logs old & new; NEVER while pending
    # ------------------------------------------------------------------
    def test_05_cancelled_in_monta_resent_and_extra_after_error_not_pending(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C20002")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        dup_body = {"OrderInvalidReasons": [{"Message": "WebshopOrderId already exists"}]}
        # First send -> Monta says already exists, GET returns Cancelled
        def handler_cancelled(method, path, payload):
            if method == "POST":
                return 400, dup_body
            return 200, {"Order": {"WebshopOrderId": "C20002-20270115", "Status": "Cancelled"}}

        self.registry.http_handler = handler_cancelled
        tx = self._new_tx_env()
        self._make_invoice(tx, tx["sale.order"].browse(so.id), "INV/R1", deferred_start_date=date(2027, 1, 15))._post()
        tx.cr.commit()

        chk = self._new_tx_env()
        p = chk["stock.picking"].search([("origin", "like", "INV/R1")], limit=1)
        self.assertEqual(p.monta_webshop_order_id, "C20002-20270115")
        self.assertEqual(p.monta_push_state, "error")
        self.assertIn("Mark this as an extra delivery to send it again.", p.monta_push_error)

        # Retry WITHOUT extra flag -> still error (never renumbered)
        p.action_send_renewal_to_monta()
        chk.cr.commit()
        chk2 = self._new_tx_env()
        p2 = chk2["stock.picking"].browse(p.id)
        self.assertEqual(p2.monta_webshop_order_id, "C20002-20270115")
        self.assertEqual(p2.monta_push_state, "error")

        # Mark as extra while in ERROR -> gets C20002-EXTRA1 and logs old + new number!
        self.registry.http_calls.clear()
        self.registry.http_handler = lambda m, path, pl: (200, {"OrderId": 555})
        p2.write({"monta_is_extra_delivery": True})
        res = p2.action_send_renewal_to_monta()
        self.assertEqual(res, "queued")
        self.assertEqual(p2.monta_webshop_order_id, "C20002-EXTRA1")
        msgs = self._messages(p2)
        self.assertTrue(any("C20002-20270115" in m and "C20002-EXTRA1" in m for m in msgs))

        # While PENDING, calling _monta_make_webshop_order_id again must NEVER renumber it!
        self.assertEqual(p2.monta_push_state, "pending")
        self.assertEqual(p2._monta_make_webshop_order_id(p2.sale_id), "C20002-EXTRA1")

        chk2.cr.commit()
        chk3 = self._new_tx_env()
        p3 = chk3["stock.picking"].browse(p.id)
        self.assertTrue(p3.monta_pushed)
        self.assertEqual(p3.monta_push_state, "sent")
        self.assertEqual(self.registry.http_calls[-1][2]["WebshopOrderId"], "C20002-EXTRA1")

    # ------------------------------------------------------------------
    # 6. Point 3 + Correction 3: Copied deliveries blocked; original NOT blocked by newer copy;
    #    ignores monta_is_extra_delivery; same rule for "used by another delivery"
    # ------------------------------------------------------------------
    def test_06_copy_guard_blocks_copy_not_original_and_same_rule_for_duplicate(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C30001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # Create original renewal that fails with 400 (clear refusal -> error)
        self.registry.http_handler = lambda m, p, pl: (400, {"Message": "Invalid postcode"})
        tx1 = self._new_tx_env()
        self._make_invoice(tx1, tx1["sale.order"].browse(so.id), "INV/C1", deferred_start_date=date(2027, 1, 15))._post()
        tx1.cr.commit()

        # Staff duplicates the errored delivery
        tx2 = self._new_tx_env()
        orig = tx2["stock.picking"].search([("origin", "like", "INV/C1")], limit=1)
        self.assertEqual(orig.monta_push_state, "error")
        copy_pick = orig.copy()
        self.registry.http_calls.clear()
        self.registry.http_handler = lambda m, p, pl: (200, {"OrderId": 777})

        # Confirming / pushing the COPY must be blocked (older orig exists)
        copy_pick.with_context(monta_create_delivery=True).action_confirm()
        self.assertEqual(copy_pick.monta_push_state, "error")
        self.assertFalse(copy_pick.monta_webshop_order_id)
        self.assertIn("Mark this as an extra delivery to send it again.", copy_pick.monta_push_error)
        tx2.cr.commit()
        self.assertEqual(len(self.registry.http_calls), 0)

        # Original MUST NOT be blocked by the newer unpushed copy!
        tx3 = self._new_tx_env()
        orig3 = tx3["stock.picking"].browse(orig.id)
        res = orig3.action_send_renewal_to_monta()
        self.assertEqual(res, "queued")
        tx3.cr.commit()
        chk = self._new_tx_env()
        self.assertTrue(chk["stock.picking"].browse(orig.id).monta_pushed)
        self.assertEqual(self.registry.http_calls[0][2]["WebshopOrderId"], "C30001-20270115")

        # Now mark the copy as extra -> gets C30001-EXTRA1 and sends; a 2nd copy marked extra -> EXTRA2
        self.registry.http_calls.clear()
        tx4 = self._new_tx_env()
        cp4 = tx4["stock.picking"].browse(copy_pick.id)
        cp4.write({"monta_is_extra_delivery": True})
        cp4.action_send_renewal_to_monta()
        tx4.cr.commit()
        chk2 = self._new_tx_env()
        self.assertEqual(chk2["stock.picking"].browse(cp4.id).monta_webshop_order_id, "C30001-EXTRA1")
        self.assertTrue(chk2["stock.picking"].browse(cp4.id).monta_pushed)

        tx5 = self._new_tx_env()
        cp5 = tx5["stock.picking"].browse(orig.id).copy()
        cp5.write({"monta_is_extra_delivery": True})
        cp5.with_context(monta_create_delivery=True).action_confirm()
        tx5.cr.commit()
        chk3 = self._new_tx_env()
        self.assertEqual(chk3["stock.picking"].browse(cp5.id).monta_webshop_order_id, "C30001-EXTRA2")

        # Verify "used by another delivery" after "already exists" uses the exact same rule:
        # An older picking with same number blocks a newer picking, while an extra picking is ignored.
        tx6 = self._new_tx_env()
        p_newer = tx6["stock.picking"].browse(orig.id).copy()
        p_newer.write({"monta_webshop_order_id": "C30001-20270115", "state": "confirmed"})
        outcome, msg, _, _ = p_newer._monta_verify_duplicate_exists(p_newer.sale_id, "C30001-20270115")
        self.assertEqual(outcome, "error")
        self.assertIn("Mark this as an extra delivery to send it again.", msg)

    # ------------------------------------------------------------------
    # 7. Point 4 + Correction 1: Second invoice for same period (new -YYYYMMDD, old -PICK,
    #    and TWO invoices inside the SAME _post() transaction!)
    # ------------------------------------------------------------------
    def test_07_second_invoice_same_period_including_old_pick_and_same_transaction(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C40001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        # Add an OLD legacy -PICK delivery whose invoice had deferred_start_date = 2027-01-15
        inv_old = self._make_invoice(env, so, "INV/OLD-JAN", deferred_start_date=date(2027, 1, 15))
        inv_old.write({"state": "posted"})
        env["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": so.partner_id.id,
            "origin": f"{so.name} (Subscription Renewal - INV/OLD-JAN)",
            "sale_id": so.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "done",
            "monta_pushed": True,
            "monta_webshop_order_id": "C40001-PICK42",
        })
        env.cr.commit()

        # Case A: Second invoice for Jan 2027 (matching the legacy -PICK42 delivery's invoice!)
        tx1 = self._new_tx_env()
        so1 = tx1["sale.order"].browse(so.id)
        inv_dup_jan = self._make_invoice(tx1, so1, "INV/DUP-JAN", deferred_start_date=date(2027, 1, 15))
        inv_dup_jan._post()
        tx1.cr.commit()

        chk1 = self._new_tx_env()
        self.assertEqual(chk1["stock.picking"].search_count([("origin", "like", "INV/DUP-JAN")]), 0)
        self.assertTrue(any("charged twice" in m.lower() for m in self._messages(chk1["sale.order"].browse(so.id))))
        self.assertTrue(any("charged twice" in m.lower() for m in self._messages(chk1["account.move"].browse(inv_dup_jan.id))))
        self.assertEqual(len(self.registry.http_calls), 0)

        # Case B (Correction 1): ONE _post() call handling TWO invoices of the same order & period (Feb 2027)
        tx2 = self._new_tx_env()
        so2 = tx2["sale.order"].browse(so.id)
        inv_feb_1 = self._make_invoice(tx2, so2, "INV/FEB-1", deferred_start_date=date(2027, 2, 15))
        inv_feb_2 = self._make_invoice(tx2, so2, "INV/FEB-2", deferred_start_date=date(2027, 2, 15))
        (inv_feb_1 + inv_feb_2)._post()
        tx2.cr.commit()

        chk2 = self._new_tx_env()
        feb_picks = chk2["stock.picking"].search([("monta_webshop_order_id", "=", "C40001-20270215")])
        self.assertEqual(len(feb_picks), 1, "Both-cursor check must prevent 2nd delivery in same _post()")
        self.assertEqual(len([c for c in self.registry.http_calls if c[0] == "POST"]), 1)
        self.assertTrue(any("charged twice" in m.lower() for m in self._messages(chk2["account.move"].browse(inv_feb_2.id))))

    # ------------------------------------------------------------------
    # 8. Point 5 + Point 9: First subscription delivery (including after rollback) uses C12345;
    #    backorder of normal order keeps -PICK<id>
    # ------------------------------------------------------------------
    def test_08_first_sub_delivery_after_rollback_and_normal_order_backorder(self):
        # First subscription delivery after rollback -> base number C50001
        env = self._new_tx_env()
        so_sub = self._make_sub_so(env, "C50001")
        env.cr.commit()

        # Attempt 1 rolls back
        tx1 = self._new_tx_env()
        self._make_invoice(tx1, tx1["sale.order"].browse(so_sub.id), "INV/FIRST-1", deferred_start_date=date(2027, 1, 15))._post()
        tx1.cr.rollback()
        self.assertEqual(len(self.registry.http_calls), 0)

        # Attempt 2 commits -> uses base number C50001 (NOT C50001-20270115!)
        tx2 = self._new_tx_env()
        self._make_invoice(tx2, tx2["sale.order"].browse(so_sub.id), "INV/FIRST-2", deferred_start_date=date(2027, 1, 15))._post()
        tx2.cr.commit()
        posts = [c[2]["WebshopOrderId"] for c in self.registry.http_calls if c[0] == "POST"]
        self.assertEqual(posts, ["C50001"])

        # Normal order first delivery + backorder (second delivery without monta_is_extra_delivery) -> -PICK<id>
        self.registry.http_calls.clear()
        tx3 = self._new_tx_env()
        so_norm = self._make_normal_so(tx3, "S90001")
        p_norm1 = tx3["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": so_norm.name,
            "sale_id": so_norm.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "move_ids": [(0, 0, {
                "name": self.product.name,
                "product_id": self.product.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
                "location_id": self.loc_stock.id,
                "location_dest_id": self.loc_cust.id,
                "company_id": self.company.id,
            })],
        })
        p_norm1.action_confirm()
        tx3.cr.commit()

        tx4 = self._new_tx_env()
        p_backorder = tx4["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": so_norm.name,
            "sale_id": so_norm.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "move_ids": [(0, 0, {
                "name": self.product.name,
                "product_id": self.product.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
                "location_id": self.loc_stock.id,
                "location_dest_id": self.loc_cust.id,
                "company_id": self.company.id,
            })],
        })
        p_backorder.action_confirm()
        tx4.cr.commit()

        posts_norm = [c[2]["WebshopOrderId"] for c in self.registry.http_calls if c[0] == "POST"]
        self.assertEqual(posts_norm, ["S90001", f"S90001-PICK{p_backorder.id}"])

    # ------------------------------------------------------------------
    # 9. Point 6: REPEATABLE READ new-cursor creation check + concurrent send locks
    # ------------------------------------------------------------------
    def test_09_repeatable_read_new_cursor_and_concurrent_send_locks(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C60001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # Worker B starts its transaction BEFORE Worker A commits (old REPEATABLE READ snapshot!)
        tx_b = self._new_tx_env()
        inv_b = self._make_invoice(tx_b, tx_b["sale.order"].browse(so.id), "INV/CONC-B", deferred_start_date=date(2027, 1, 15))
        inv_b.write({"state": "posted"})

        # Worker A creates & commits the delivery for 2027-01-15
        tx_a = self._new_tx_env()
        self._make_invoice(tx_a, tx_a["sale.order"].browse(so.id), "INV/CONC-A", deferred_start_date=date(2027, 1, 15))._post()
        tx_a.cr.commit()

        # Worker B's snapshot still does NOT have Worker A's delivery, but the new-cursor check MUST see it!
        self.assertEqual(tx_b["stock.picking"].search_count([("monta_webshop_order_id", "=", "C60001-20270115")]), 0)
        new_cursors_before = self.db.new_cursor_count
        res_b = tx_b["sale.order"].browse(so.id)._monta_create_subscription_delivery(invoice=inv_b)
        self.assertIsNone(res_b, "New-cursor check after advisory lock must see Worker A's committed delivery")
        self.assertGreater(self.db.new_cursor_count, new_cursors_before)
        self.assertTrue(any(kind == "wait" for kind, _ in self.db.advisory_lock_calls))

        # Send locks: FOR UPDATE NOWAIT contention and advisory lock contention -> zero extra POSTs
        self.registry.http_calls.clear()
        tx_c = self._new_tx_env()
        p_new = tx_c["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": "C60001 (Subscription Renewal - INV/L1)",
            "sale_id": so.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "confirmed",
            "monta_webshop_order_id": "C60001-20270315",
            "monta_push_state": "pending",
        })
        tx_c.cr.commit()

        # Row locked by another job
        self.db.locked_picking_ids.add(p_new.id)
        tx_lock1 = self._new_tx_env()
        ok1 = tx_lock1["stock.picking"].browse(p_new.id).with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
        self.assertFalse(ok1)
        self.assertEqual(len(self.registry.http_calls), 0)
        self.db.locked_picking_ids.remove(p_new.id)

        # Advisory lock on webshop_order_id held by another job
        wkey = picking_mod._monta_lock_key_int64("monta_push_wid", "c60001-20270315")
        self.db.locked_advisory_keys.add(wkey)
        tx_lock2 = self._new_tx_env()
        ok2 = tx_lock2["stock.picking"].browse(p_new.id).with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
        self.assertFalse(ok2)
        self.assertEqual(len(self.registry.http_calls), 0)
        self.db.locked_advisory_keys.remove(wkey)

    # ------------------------------------------------------------------
    # 10. Point 7 + Point 9: Savepoint rollback in _post() + batch of 3 where 1 fails -> other 2 sent
    # ------------------------------------------------------------------
    def test_10_savepoint_rollback_and_one_failing_in_batch_of_three(self):
        env = self._new_tx_env()
        s1 = self._make_sub_so(env, "C70001")
        s2 = self._make_sub_so(env, "C70002")
        s3 = self._make_sub_so(env, "C70003")
        for s in (s1, s2, s3):
            self._make_initial_posted_invoice_and_delivery(env, s)
        env.cr.commit()

        # Batch of 3: s2 raises unexpected exception during POST, s1 and s3 MUST still succeed!
        def batch_handler(method, path, payload):
            wid = (payload or {}).get("WebshopOrderId", "")
            if wid == "C70002-20270115":
                return 400, {"Message": "Bad address"}
            return 200, {"OrderId": 100}

        self.registry.http_handler = batch_handler
        tx = self._new_tx_env()
        i1 = self._make_invoice(tx, tx["sale.order"].browse(s1.id), "INV/B1", deferred_start_date=date(2027, 1, 15))
        i2 = self._make_invoice(tx, tx["sale.order"].browse(s2.id), "INV/B2", deferred_start_date=date(2027, 1, 15))
        i3 = self._make_invoice(tx, tx["sale.order"].browse(s3.id), "INV/B3", deferred_start_date=date(2027, 1, 15))
        (i1 + i2 + i3)._post()
        tx.cr.commit()

        chk = self._new_tx_env()
        p1 = chk["stock.picking"].search([("monta_webshop_order_id", "=", "C70001-20270115")], limit=1)
        p2 = chk["stock.picking"].search([("monta_webshop_order_id", "=", "C70002-20270115")], limit=1)
        p3 = chk["stock.picking"].search([("monta_webshop_order_id", "=", "C70003-20270115")], limit=1)
        self.assertTrue(p1.monta_pushed)
        self.assertFalse(p2.monta_pushed)
        self.assertEqual(p2.monta_push_state, "error")
        self.assertTrue(p3.monta_pushed)

        # Savepoint rollback inside _post(): picking created + postcommit queued, then exception rolls back savepoint ->
        # postcommit sees picking does not exist and sends ZERO HTTP calls, while invoice stays posted!
        self.registry.http_calls.clear()
        tx_sp = self._new_tx_env()
        i_sp = self._make_invoice(tx_sp, tx_sp["sale.order"].browse(s1.id), "INV/SP", deferred_start_date=date(2027, 2, 15))
        orig_create = _SimSaleOrder._monta_create_subscription_delivery

        def create_then_crash(so_self, invoice=None):
            p = orig_create(so_self, invoice=invoice)
            raise RuntimeError("Boom after confirm inside savepoint")

        with patch.object(_SimSaleOrder, "_monta_create_subscription_delivery", create_then_crash):
            i_sp._post()
        tx_sp.cr.commit()

        chk_sp = self._new_tx_env()
        self.assertEqual(chk_sp["account.move"].browse(i_sp.id).state, "posted")
        self.assertEqual(chk_sp["stock.picking"].search_count([("origin", "like", "INV/SP")]), 0)
        self.assertEqual(len(self.registry.http_calls), 0)

    # ------------------------------------------------------------------
    # 11. Correction 5: Timeout / 429 / 5xx stays PENDING (no confirmation retry);
    #     clear 4xx is ERROR; recovery cron caps at 50 and finishes pending even when switch OFF
    # ------------------------------------------------------------------
    def test_11_timeout_stays_pending_no_retry_and_recovery_cron_cap_50_even_switch_off(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C80001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # Timeout (status=0) -> stays PENDING, visible error, NO monta.confirmation.retry
        self.registry.http_handler = lambda m, p, pl: (0, {"error": "Read timed out"})
        tx1 = self._new_tx_env()
        self._make_invoice(tx1, tx1["sale.order"].browse(so.id), "INV/TO", deferred_start_date=date(2027, 1, 15))._post()
        tx1.cr.commit()

        chk1 = self._new_tx_env()
        p_to = chk1["stock.picking"].search([("origin", "like", "INV/TO")], limit=1)
        self.assertFalse(p_to.monta_pushed)
        self.assertEqual(p_to.monta_push_state, "pending")
        self.assertIn("Read timed out", p_to.monta_push_error)
        self.assertEqual(chk1["monta.confirmation.retry"].search_count([("picking_id", "=", p_to.id)]), 0)

        # Turn switch OFF before recovery cron runs -> recovery cron MUST still finish pending delivery!
        chk1["monta.config"].get_singleton().write({"use_fixed_renewal_order_id": False})
        chk1.cr.commit()

        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 5, 0)
        self.registry.http_calls.clear()
        self.registry.http_handler = lambda m, p, pl: (200, {"OrderId": 888})
        cron_env = self._new_tx_env()
        count = cron_env["stock.picking"]._cron_monta_process_pending_pushes()
        self.assertEqual(count, 1)
        chk2 = self._new_tx_env()
        p_to2 = chk2["stock.picking"].browse(p_to.id)
        self.assertTrue(p_to2.monta_pushed)
        self.assertEqual(p_to2.monta_push_state, "sent")
        self.assertEqual(self.registry.http_calls[0][2]["WebshopOrderId"], "C80001-20270115")

        # Recovery cron caps at 50 per run even when 60 pending pickings exist (and skips cancelled ones)
        tx_many = self._new_tx_env()
        for i in range(60):
            tx_many["stock.picking"].create({
                "picking_type_id": self.out_type.id,
                "partner_id": self.partner.id,
                "origin": f"C80001 (Subscription Renewal - INV/M{i})",
                "sale_id": so.id,
                "location_id": self.loc_stock.id,
                "location_dest_id": self.loc_cust.id,
                "company_id": self.company.id,
                "state": "assigned",
                "monta_webshop_order_id": f"C80001-2027{i // 28 + 2:02d}{i % 28 + 1:02d}",
                "monta_push_state": "pending",
                "monta_push_queued_at": datetime(2027, 1, 15, 9, 0, 0),
                "move_ids": [(0, 0, {
                    "name": self.product.name,
                    "product_id": self.product.id,
                    "product_uom_qty": 1.0,
                    "product_uom": self.uom.id,
                    "location_id": self.loc_stock.id,
                    "location_dest_id": self.loc_cust.id,
                    "company_id": self.company.id,
                })],
            })
        tx_many.cr.commit()

        self.registry.http_calls.clear()
        cron_env2 = self._new_tx_env()
        processed = cron_env2["stock.picking"]._cron_monta_process_pending_pushes(limit=200)
        self.assertEqual(processed, 50, "Recovery cron must process at most 50 per run")

    # ------------------------------------------------------------------
    # 12. Point 8: Context (monta_create_delivery=True) & return values ("queued" != sent)
    # ------------------------------------------------------------------
    def test_12_callers_queued_is_not_sent_and_retry_and_order_status(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C90001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # Fail with 400 -> creates monta.confirmation.retry
        self.registry.http_handler = lambda m, p, pl: (400, {"Message": "Bad SKU"})
        tx1 = self._new_tx_env()
        self._make_invoice(tx1, tx1["sale.order"].browse(so.id), "INV/Q1", deferred_start_date=date(2027, 1, 15))._post()
        tx1.cr.commit()

        chk1 = self._new_tx_env()
        p = chk1["stock.picking"].search([("origin", "like", "INV/Q1")], limit=1)
        retry = chk1["monta.confirmation.retry"].search([("picking_id", "=", p.id)], limit=1)
        self.assertTrue(retry)
        self.assertEqual(retry.state, "pending")

        # If action_push_to_monta ever returned "queued", _execute_single_retry MUST NOT resolve it
        with patch.object(_SimStockPicking, "action_push_to_monta", return_value="queued"):
            res_q = retry._execute_single_retry()
        self.assertFalse(res_q)
        self.assertEqual(retry.state, "pending")

        # Real retry succeeds with monta_push_now=True -> resolves retry
        self.registry.http_handler = lambda m, path, pl: (200, {"OrderId": 901})
        res_ok = retry._execute_single_retry()
        self.assertTrue(res_ok)
        self.assertEqual(retry.state, "resolved")

        # monta.order.status.action_manual_send_to_monta must NOT claim "sent" when result is "queued"
        tx2 = self._new_tx_env()
        so2 = tx2["sale.order"].browse(so.id)
        p2 = tx2["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": "C90001 (Subscription Renewal - INV/Q2)",
            "sale_id": so2.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "assigned",
            "monta_webshop_order_id": "C90001-20270215",
            "move_ids": [(0, 0, {
                "name": self.product.name,
                "product_id": self.product.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
                "location_id": self.loc_stock.id,
                "location_dest_id": self.loc_cust.id,
                "company_id": self.company.id,
            })],
        })
        st = tx2["monta.order.status"].upsert_for_renewal(so2, p2, "C90001-20270215", status="Error")
        st.action_manual_send_to_monta()
        so_msgs_before_commit = self._messages(so2)
        self.assertTrue(any("queued" in m.lower() for m in so_msgs_before_commit))
        self.assertFalse(any("sent to monta manually" in m.lower() for m in so_msgs_before_commit))
        tx2.cr.commit()

    # ------------------------------------------------------------------
    # 13. Correction 2: Switch OFF keeps today's behaviour completely (no savepoint, no copy guard, -PICK)
    # ------------------------------------------------------------------
    def test_13_switch_off_keeps_legacy_behaviour_completely(self):
        env = self._new_tx_env()
        env["monta.config"].get_singleton().write({"use_fixed_renewal_order_id": False})
        so = self._make_sub_so(env, "C95001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        sp_before = self.db.savepoint_count
        tx = self._new_tx_env()
        s = tx["sale.order"].browse(so.id)
        # Even without deferred_start_date, switch OFF sends immediately inside transaction as -PICK<id>
        inv = self._make_invoice(tx, s, "INV/OFF1", deferred_start_date=False)
        inv._post()
        # Sent immediately BEFORE commit!
        self.assertEqual(len(self.registry.http_calls), 1)
        sent_wid = self.registry.http_calls[0][2]["WebshopOrderId"]
        self.assertTrue(sent_wid.startswith("C95001-PICK"))
        # No savepoint used in _post() (only 1 in _monta_acquire_picking_row_lock + 2 for non-blocking sudo internal notes)
        self.assertEqual(self.db.savepoint_count, sp_before + 3)
        tx.cr.commit()

    # ------------------------------------------------------------------
    # 14. Point 9 + Step 1 compatibility: Switch turned ON while old -PICK deliveries are open;
    #     backfill & outbound import accept -YYYYMMDD and -EXTRA<n>
    # ------------------------------------------------------------------
    def test_14_switch_on_with_open_old_pick_and_step1_outbound_compatibility(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C99001")
        self._make_initial_posted_invoice_and_delivery(env, so)
        # Open legacy -PICK picking already pushed
        p_old = env["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": "C99001 (Subscription Renewal - INV/OLD)",
            "sale_id": so.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "assigned",
            "monta_pushed": True,
            "monta_webshop_order_id": "C99001-PICK88",
            "monta_status": "Afgeleverd op huisadres",
        })
        p_new_date = env["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": "C99001 (Subscription Renewal - INV/NEW)",
            "sale_id": so.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "assigned",
            "monta_pushed": True,
            "monta_webshop_order_id": "C99001-20270115",
            "monta_status": "Afgeleverd op huisadres",
        })
        p_extra = env["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": "C99001",
            "sale_id": so.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "assigned",
            "monta_pushed": True,
            "monta_webshop_order_id": "C99001-EXTRA1",
            "monta_status": "Afgeleverd op huisadres",
        })
        p_base = env["stock.picking"].search([("monta_webshop_order_id", "=", "C99001")], limit=1)
        p_base.write({"monta_status": "Afgeleverd op huisadres"})
        env.cr.commit()

        # Old -PICK keeps its ID, is not renamed, and is not sent again
        tx = self._new_tx_env()
        p_old_tx = tx["stock.picking"].browse(p_old.id)
        self.assertEqual(p_old_tx._monta_make_webshop_order_id(p_old_tx.sale_id), "C99001-PICK88")
        self.assertEqual(p_old_tx.action_send_renewal_to_monta(), True)
        tx.cr.commit()
        self.assertEqual(len(self.registry.http_calls), 0)

        # Step 1 backfill skips -PICK88, -20270115, AND -EXTRA1, while filling base C99001
        chk = self._new_tx_env()
        chk["sale.order"]._monta_backfill_status_groups(force=True)
        self.assertEqual(chk["stock.picking"].browse(p_base.id).monta_status_group, "delivered")
        self.assertFalse(chk["stock.picking"].browse(p_old.id).monta_status_group)
        self.assertFalse(chk["stock.picking"].browse(p_new_date.id).monta_status_group)
        self.assertFalse(chk["stock.picking"].browse(p_extra.id).monta_status_group)

        # Base-picking check & outbound import recognise all three formats (including staging "Test ")
        self.assertFalse(chk["stock.picking"].browse(p_new_date.id)._monta_is_base_picking_of_so())
        self.assertFalse(chk["stock.picking"].browse(p_extra.id)._monta_is_base_picking_of_so())
        svc = chk["monta.outbound.import.service"]
        self.assertTrue(svc._is_odoo_originated_order("C99001-20270115", self.company))
        self.assertTrue(svc._is_odoo_originated_order("Test C99001-20270115", self.company))
        self.assertTrue(svc._is_odoo_originated_order("C99001-EXTRA1", self.company))
        self.assertTrue(svc._is_odoo_originated_order("C99001-PICK88", self.company))

    # ------------------------------------------------------------------
    # 15. Staging "Test " prefix, HTTP 429 & 5xx stay pending (no retry),
    #     cancelled pending skipped by recovery cron, copy guard ignores extra
    # ------------------------------------------------------------------
    def test_15_staging_prefix_429_5xx_cancelled_pending_and_copy_ignores_extra(self):
        env = self._new_tx_env()
        env["monta.config"].get_singleton().write({"is_staging_mode": True})
        so = self._make_sub_so(env, "C99501")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # Staging renewal gets "Test C99501-20270115" and HTTP 429 stays pending with NO retry
        self.registry.http_handler = lambda m, p, pl: (429, {"error": "Too Many Requests"})
        tx1 = self._new_tx_env()
        self._make_invoice(tx1, tx1["sale.order"].browse(so.id), "INV/STG1", deferred_start_date=date(2027, 1, 15))._post()
        tx1.cr.commit()

        chk1 = self._new_tx_env()
        p1 = chk1["stock.picking"].search([("origin", "like", "INV/STG1")], limit=1)
        self.assertEqual(p1.monta_webshop_order_id, "Test C99501-20270115")
        self.assertEqual(p1.monta_push_state, "pending")
        self.assertEqual(chk1["monta.confirmation.retry"].search_count([("picking_id", "=", p1.id)]), 0)

        # HTTP 503 also stays pending with NO retry
        self.registry.http_handler = lambda m, p, pl: (503, {"error": "Service Unavailable"})
        tx2 = self._new_tx_env()
        self._make_invoice(tx2, tx2["sale.order"].browse(so.id), "INV/STG2", deferred_start_date=date(2027, 2, 15))._post()
        tx2.cr.commit()

        chk2 = self._new_tx_env()
        p2 = chk2["stock.picking"].search([("origin", "like", "INV/STG2")], limit=1)
        self.assertEqual(p2.monta_webshop_order_id, "Test C99501-20270215")
        self.assertEqual(p2.monta_push_state, "pending")
        self.assertEqual(chk2["monta.confirmation.retry"].search_count([("picking_id", "=", p2.id)]), 0)

        # Cancel p2 before recovery cron -> recovery cron must NOT send p2 (only p1)
        p2.write({"state": "cancel"})
        chk2.cr.commit()

        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 5, 0)
        self.registry.http_calls.clear()
        self.registry.http_handler = lambda m, p, pl: (200, {"OrderId": 995})
        cron_env = self._new_tx_env()
        cron_env["stock.picking"]._cron_monta_process_pending_pushes()
        sent_wids = [c[2]["WebshopOrderId"] for c in self.registry.http_calls if c[0] == "POST"]
        self.assertEqual(sent_wids, ["Test C99501-20270115"])

        # Older picking with monta_is_extra_delivery=True must be ignored by copy guard
        tx3 = self._new_tx_env()
        so3 = tx3["sale.order"].browse(so.id)
        inv_mar = self._make_invoice(tx3, so3, "INV/STG3", deferred_start_date=date(2027, 3, 15))
        inv_mar.write({"state": "posted"})
        p_extra_older = tx3["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": f"{so3.name} (Subscription Renewal - INV/STG3)",
            "sale_id": so3.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "done",
            "monta_pushed": True,
            "monta_is_extra_delivery": True,
            "monta_webshop_order_id": "Test C99501-EXTRA1",
            "monta_renewal_invoice_id": inv_mar.id,
        })
        p_regular_newer = tx3["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": f"{so3.name} (Subscription Renewal - INV/STG3)",
            "sale_id": so3.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "confirmed",
            "monta_renewal_invoice_id": inv_mar.id,
        })
        self.assertFalse(
            p_regular_newer._monta_find_blocking_other_picking(so=so3, invoice=inv_mar),
            "Copy guard must ignore deliveries with monta_is_extra_delivery=True",
        )
        self.assertEqual(p_regular_newer._monta_make_webshop_order_id(so3, invoice=inv_mar), "Test C99501-20270315")

    # ------------------------------------------------------------------
    # 16. Staging Correction 1: Pending retry notes deduped by error kind
    #     + backoff schedule (5, 15, then 60 minutes)
    # ------------------------------------------------------------------
    def test_16_pending_notes_deduped_and_backoff_5_15_60_minutes(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C99601")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # 1st timeout at 10:00 -> 1 note written, next_retry_at = 10:05 (+5 min)
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 0, 0)
        self.registry.http_handler = lambda m, p, pl: (0, {"error": "Read timed out #1"})
        tx = self._new_tx_env()
        self._make_invoice(tx, tx["sale.order"].browse(so.id), "INV/BK1", deferred_start_date=date(2027, 1, 15))._post()
        tx.cr.commit()

        chk = self._new_tx_env()
        p = chk["stock.picking"].search([("origin", "like", "INV/BK1")], limit=1)
        self.assertEqual(p.monta_push_state, "pending")
        self.assertEqual(p.monta_push_attempts, 1)
        self.assertEqual(p.monta_push_next_retry_at, datetime(2027, 1, 15, 10, 5, 0))
        self.assertEqual(len(self._messages(p)), 1)
        self.assertEqual(len(self._messages(chk["sale.order"].browse(so.id))), 1)

        # At 10:04 (before 5 min) -> recovery cron must NOT retry yet
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 4, 0)
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 0)

        # 2nd timeout at 10:05 -> NO new note, monta_push_error updated, next_retry_at = 10:20 (+15 min)
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 5, 0)
        self.registry.http_handler = lambda m, p, pl: (0, {"error": "Read timed out #2"})
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 1)
        chk2 = self._new_tx_env()
        p2 = chk2["stock.picking"].browse(p.id)
        self.assertEqual(p2.monta_push_attempts, 2)
        self.assertEqual(p2.monta_push_next_retry_at, datetime(2027, 1, 15, 10, 20, 0))
        self.assertIn("Read timed out #2", p2.monta_push_error)
        self.assertEqual(len(self._messages(p2)), 1, "Same error kind must NOT post a second note")
        self.assertEqual(len(self._messages(chk2["sale.order"].browse(so.id))), 1)

        # At 10:19 (before 15 min) -> must NOT retry yet
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 19, 0)
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 0)

        # 3rd timeout at 10:20 -> still 1 note, next_retry_at = 11:20 (+60 min)
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 10, 20, 0)
        self.registry.http_handler = lambda m, p, pl: (0, {"error": "Read timed out #3"})
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 1)
        chk3 = self._new_tx_env()
        p3 = chk3["stock.picking"].browse(p.id)
        self.assertEqual(p3.monta_push_attempts, 3)
        self.assertEqual(p3.monta_push_next_retry_at, datetime(2027, 1, 15, 11, 20, 0))
        self.assertEqual(len(self._messages(p3)), 1)

        # At 11:19 (before 60 min) -> must NOT retry yet
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 11, 19, 0)
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 0)

        # 4th timeout at 11:20 -> still 1 note, still +60 min (12:20)
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 11, 20, 0)
        self.registry.http_handler = lambda m, p, pl: (0, {"error": "Read timed out #4"})
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 1)
        chk4 = self._new_tx_env()
        p4 = chk4["stock.picking"].browse(p.id)
        self.assertEqual(p4.monta_push_attempts, 4)
        self.assertEqual(p4.monta_push_next_retry_at, datetime(2027, 1, 15, 12, 20, 0))
        self.assertEqual(len(self._messages(p4)), 1, "4 timeouts = 1 note only")

        # 5th attempt at 12:20 changes error kind to HTTP 503 (post_5xx) -> writes 2nd note!
        odoo.fields.Datetime._now_override = datetime(2027, 1, 15, 12, 20, 0)
        self.registry.http_handler = lambda m, p, pl: (503, {"error": "Service Unavailable"})
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 1)
        chk5 = self._new_tx_env()
        p5 = chk5["stock.picking"].browse(p.id)
        self.assertEqual(p5.monta_push_last_error_kind, "post_5xx")
        self.assertEqual(len(self._messages(p5)), 2, "Changing error kind must write a new note")
        self.assertEqual(len(self._messages(chk5["sale.order"].browse(so.id))), 2)

    # ------------------------------------------------------------------
    # 17. Staging Correction 2: Pending delivery that becomes ineligible ->
    #     set to 'error' with reason and ONE note; Push to Monta works later
    # ------------------------------------------------------------------
    def test_17_pending_ineligible_moves_to_error_one_note_and_push_works_later(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C99701")
        self._make_initial_posted_invoice_and_delivery(env, so)
        # Create a pending delivery that will be processed by the recovery cron
        p = env["stock.picking"].create({
            "picking_type_id": self.out_type.id,
            "partner_id": self.partner.id,
            "origin": "C99701 (Subscription Renewal - INV/INEL)",
            "sale_id": so.id,
            "location_id": self.loc_stock.id,
            "location_dest_id": self.loc_cust.id,
            "company_id": self.company.id,
            "state": "assigned",
            "monta_webshop_order_id": "C99701-20270115",
            "monta_push_state": "pending",
            "monta_push_queued_at": datetime(2027, 1, 15, 9, 0, 0),
            "move_ids": [(0, 0, {
                "name": self.product.name,
                "product_id": self.product.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
                "location_id": self.loc_stock.id,
                "location_dest_id": self.loc_cust.id,
                "company_id": self.company.id,
            })],
        })
        # Now make it ineligible via Route Filter (enabled, skip subscriptions OFF, no routes)
        env["monta.config"].get_singleton().write({
            "enable_route_filter": True,
            "route_filter_skip_subscriptions": False,
        })
        env.cr.commit()

        self.registry.http_calls.clear()
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 1)
        self.assertEqual(len(self.registry.http_calls), 0)

        chk = self._new_tx_env()
        p_err = chk["stock.picking"].browse(p.id)
        self.assertEqual(p_err.monta_push_state, "error")
        self.assertIn("Route Filter", p_err.monta_push_error)
        self.assertEqual(len(self._messages(p_err)), 1, "Must write exactly ONE note on picking")
        self.assertEqual(len(self._messages(chk["sale.order"].browse(so.id))), 1, "Must write exactly ONE note on SO")

        # Next cron run must NOT pick it up again (no longer pending, no repeated notes)
        self.assertEqual(self._new_tx_env()["stock.picking"]._cron_monta_process_pending_pushes(), 0)
        self.assertEqual(len(self._messages(self._new_tx_env()["stock.picking"].browse(p.id))), 1)

        # Later, fix eligibility and click "Push to Monta" -> must succeed!
        fix_env = self._new_tx_env()
        fix_env["monta.config"].get_singleton().write({"enable_route_filter": False})
        p_fix = fix_env["stock.picking"].browse(p.id)
        self.registry.http_handler = lambda m, path, pl: (200, {"OrderId": 997})
        res = p_fix.action_send_renewal_to_monta()
        self.assertEqual(res, "queued")
        fix_env.cr.commit()

        chk2 = self._new_tx_env()
        p_done = chk2["stock.picking"].browse(p.id)
        self.assertTrue(p_done.monta_pushed)
        self.assertEqual(p_done.monta_push_state, "sent")
        self.assertEqual(self.registry.http_calls[0][2]["WebshopOrderId"], "C99701-20270115")

    # ------------------------------------------------------------------
    # 18. Staging Correction 3 & 4: Retry ending in timeout resolves
    #     monta.confirmation.retry (one job only) + exact domain in check_all_orders
    # ------------------------------------------------------------------
    def test_18_retry_timeout_resolves_confirmation_retry_and_exact_domain_lookup(self):
        env = self._new_tx_env()
        so = self._make_sub_so(env, "C99801")
        self._make_initial_posted_invoice_and_delivery(env, so)
        env.cr.commit()

        # 1. Fail with clear 400 -> creates monta.confirmation.retry (state='pending')
        self.registry.http_handler = lambda m, path, pl: (400, {"Message": "Temporary validation issue"})
        tx1 = self._new_tx_env()
        self._make_invoice(tx1, tx1["sale.order"].browse(so.id), "INV/RTO", deferred_start_date=date(2027, 1, 15))._post()
        tx1.cr.commit()

        chk1 = self._new_tx_env()
        p = chk1["stock.picking"].search([("origin", "like", "INV/RTO")], limit=1)
        retry = chk1["monta.confirmation.retry"].search([("picking_id", "=", p.id)], limit=1)
        self.assertTrue(retry)
        self.assertEqual(retry.state, "pending")
        self.assertEqual(p.monta_push_state, "error")

        # 2. Retry runs and hits a timeout -> picking becomes 'pending' AND retry is RESOLVED!
        self.registry.http_handler = lambda m, path, pl: (0, {"error": "Read timed out"})
        retry._execute_single_retry()
        chk1.cr.commit()

        chk2 = self._new_tx_env()
        p2 = chk2["stock.picking"].browse(p.id)
        retry2 = chk2["monta.confirmation.retry"].browse(retry.id)
        self.assertEqual(p2.monta_push_state, "pending")
        self.assertFalse(p2.monta_pushed)
        self.assertEqual(retry2.state, "resolved", "Retry must be resolved so only the recovery cron sends it again")

        # 3. Verify Correction 4: check_all_orders=True puts the exact number in the search domain
        seen_domains = []
        orig_search = _SimStockPicking.search

        def spy_search(self_p, domain, limit=None, order=None):
            seen_domains.append(list(domain))
            return orig_search(self_p, domain, limit=limit, order=order)

        with patch.object(_SimStockPicking, "search", spy_search):
            p2._monta_find_blocking_other_picking(
                so=p2.sale_id,
                webshop_order_id="C99801-20270115",
                check_all_orders=True,
            )
        self.assertTrue(
            any(("monta_webshop_order_id", "=", "C99801-20270115") in d for d in seen_domains),
            f"Expected exact monta_webshop_order_id in search domain, got: {seen_domains}",
        )


# ==============================================================================
# Real Odoo 18 TransactionCase Suite (runs inside `odoo-bin --test-enable`)
# ==============================================================================
if HAS_ODOO:
    from odoo import Command
    from odoo.tests import TransactionCase, tagged
    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step2")
    class TestStep2NoDoubleRenewalsOdoo(TransactionCase):
        """Real Odoo 18 integration tests for Step 2 (explicitly running cr.postcommit)."""

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.stock_loc = self.warehouse.lot_stock_id
            self.customer_loc = self.env.ref("stock.stock_location_customers")
            self.partner = self.env["res.partner"].sudo().create({
                "name": "QA Step2 Customer",
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.env.ref("base.nl").id,
                "email": "qa.step2@example.com",
            })
            if "mollie_customer_id" in self.partner._fields:
                self.partner.sudo().write({
                    "mollie_customer_id": "cst_qa_step2",
                    "mollie_mandate_id": "mdt_qa_step2",
                    "mollie_mandate_status": "valid",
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
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.clear()],
            })
            vals_prod = {"name": "QA Step2 Coffee", "default_code": "QA-STEP2-COF", "list_price": 15.0}
            if "is_storable" in self.env["product.product"]._fields:
                vals_prod.update({"type": "consu", "is_storable": True})
            else:
                vals_prod["type"] = "product"
            self.product = self.env["product.product"].sudo().create(vals_prod)

            self.registry.enter_test_mode(self.env.cr)
            self.addCleanup(self.registry.leave_test_mode)

            self.client_calls = []
            self.mock_handler = None

            def fake_client_request(client_self, order, method, path, payload=None, headers=None):
                self.client_calls.append((method, path, copy.deepcopy(payload)))
                if self.mock_handler:
                    return self.mock_handler(method, path, payload)
                return 200, {"OrderId": 12345, "WebshopOrderId": (payload or {}).get("WebshopOrderId")}

            p = patch.object(MontaClient, "request", autospec=True, side_effect=fake_client_request)
            p.start()
            self.addCleanup(p.stop)

        def _run_postcommit(self):
            self.env.flush_all()
            self.env.cr.postcommit.run()
            self.env.invalidate_all()

        def _make_so(self, name, is_sub=True):
            if "recurring_invoice" in self.product._fields:
                self.product.sudo().write({"recurring_invoice": is_sub})
            vals = {
                "name": name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({"product_id": self.product.id, "product_uom_qty": 1.0})],
            }
            if is_sub and "plan_id" in self.env["sale.order"]._fields and "sale.subscription.plan" in self.env:
                plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if plan:
                    vals["plan_id"] = plan.id
            so = self.env["sale.order"].sudo().create(vals)
            so.sudo().with_context(monta_skip_push=True).write({"state": "sale"})
            if is_sub and "subscription_state" in so._fields:
                so.sudo().with_context(monta_skip_push=True).write({"subscription_state": "3_progress"})
            return so

        def _make_invoice(self, so, deferred_start=None):
            sol = so.order_line[:1]
            line_vals = {
                "product_id": self.product.id,
                "quantity": 1.0,
                "price_unit": 15.0,
                "sale_line_ids": [Command.link(sol.id)],
            }
            if deferred_start and "deferred_start_date" in self.env["account.move.line"]._fields:
                line_vals["deferred_start_date"] = deferred_start
            if deferred_start and "deferred_end_date" in self.env["account.move.line"]._fields:
                line_vals["deferred_end_date"] = deferred_start + timedelta(days=30)
            return self.env["account.move"].sudo().create({
                "move_type": "out_invoice",
                "partner_id": self.partner.id,
                "invoice_origin": so.name,
                "invoice_line_ids": [Command.create(line_vals)],
            })

        def test_real_01_postcommit_only_after_commit_and_clear_on_rollback(self):
            so = self._make_so("QA-S2-001", is_sub=True)
            inv1 = self._make_invoice(so, deferred_start=date(2026, 12, 15))
            inv1.with_context(monta_skip_push=True).action_post()
            # Seed initial base picking
            p1 = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "origin": f"{so.name} (Subscription Renewal - {inv1.name})",
                "monta_pushed": True,
                "monta_webshop_order_id": so.name,
                "monta_renewal_invoice_id": inv1.id,
            })
            p1.with_context(monta_skip_push=True).action_confirm()

            # Simulate rollback: post inv2 -> zero HTTP before postcommit; clear postcommit -> still zero HTTP
            inv2 = self._make_invoice(so, deferred_start=date(2027, 1, 15))
            with self.env.cr.savepoint():
                inv2.action_post()
                self.assertEqual(len(self.client_calls), 0, "Zero HTTP calls before commit")
            self.env.cr.postcommit.clear()
            self.assertEqual(len(self.client_calls), 0)

            # Now run postcommit explicitly for a fresh renewal (Feb)
            inv3 = self._make_invoice(so, deferred_start=date(2027, 2, 15))
            inv3.action_post()
            self.assertEqual(len(self.client_calls), 0, "Zero HTTP calls before postcommit.run()")
            self._run_postcommit()

            if "deferred_start_date" in self.env["account.move.line"]._fields:
                posts = [c for c in self.client_calls if c[0] == "POST"]
                self.assertEqual(len(posts), 1)
                self.assertEqual(posts[0][2]["WebshopOrderId"], "QA-S2-001-20270215")

        def test_real_02_duplicate_exists_blocked_vs_cancelled_and_extra_resend(self):
            so = self._make_so("QA-S2-002", is_sub=False)
            group = self.env["procurement.group"].sudo().create({
                "name": so.name,
                "sale_id": so.id,
            })
            p = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "group_id": group.id,
                "origin": so.name,
                "monta_webshop_order_id": "QA-S2-002-20270115",
                "move_ids": [Command.create({
                    "name": self.product.name,
                    "product_id": self.product.id,
                    "product_uom_qty": 1.0,
                    "product_uom": self.product.uom_id.id,
                    "location_id": self.stock_loc.id,
                    "location_dest_id": self.customer_loc.id,
                    "group_id": group.id,
                })],
            })
            p.with_context(monta_skip_push=True).action_confirm()
            p = p.with_context(monta_skip_push=False)

            dup_body = {"OrderInvalidReasons": [{"Message": "WebshopOrderId already exists"}]}
            self.mock_handler = lambda m, path, pl: (
                (400, dup_body) if m == "POST" else (200, {"Order": {"WebshopOrderId": "QA-S2-002-20270115", "IsCancelled": True}})
            )
            res = p.action_send_renewal_to_monta()
            self.assertEqual(res, "queued")
            self._run_postcommit()
            self.assertFalse(p.monta_pushed)
            self.assertEqual(p.monta_push_state, "error")
            self.assertIn("Mark this as an extra delivery to send it again.", p.monta_push_error or "")

            # Mark extra and resend -> gets -EXTRA1
            self.mock_handler = lambda m, path, pl: (200, {"OrderId": 9999})
            p.write({"monta_is_extra_delivery": True})
            p.action_send_renewal_to_monta()
            self.assertEqual(p.monta_webshop_order_id, "QA-S2-002-EXTRA1")
            self._run_postcommit()
            self.assertTrue(p.monta_pushed)
            self.assertEqual(p.monta_push_state, "sent")


if __name__ == "__main__":
    unittest.main(verbosity=2)
