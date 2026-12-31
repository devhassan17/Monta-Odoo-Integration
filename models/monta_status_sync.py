# -*- coding: utf-8 -*-
import json
import logging
import re
import threading
from collections import defaultdict
from datetime import timedelta

from odoo import api, fields, models, tools, _
from odoo.exceptions import AccessError

from ..services.monta_status_normalizer import MontaStatusNormalizer
from ..services.monta_status_resolver import MontaResolverHttpError, MontaStatusResolver

_logger = logging.getLogger(__name__)

_BACKFILL_PARAM_KEY = "monta.status_group_backfilled_v1"
_CONNECTION_HALT_CODES = (401, 403, 429)
_MAX_CONSECUTIVE_TRANSIENT_ERRORS = 5
_NON_BASE_WEBSHOP_SUFFIX_RE = re.compile(r"-(?:PICK\d+|\d{8}|EXTRA\d+)$", re.IGNORECASE)


def _is_non_base_webshop_id(webshop_id, so_name=None):
    """
    Return True if webshop_id is a renewal (-PICK<id>, -YYYYMMDD) or manual extra (-EXTRA<n>)
    reference rather than a base Sale Order number.
    """
    w = str(webshop_id or "").strip()
    if not w:
        return False
    if _NON_BASE_WEBSHOP_SUFFIX_RE.search(w):
        return True
    if so_name:
        return not _is_base_webshop_id_for_so(w, so_name)
    return False


def _is_base_webshop_id_for_so(webshop_id, so_name):
    """
    Return True if webshop_id is empty or matches the Sale Order's base reference
    in live mode ('C12345') or staging mode ('Test C12345').
    Returns False for renewals ('C12345-PICK99', 'Test C12345-PICK99', 'C12345-20270115')
    and manual extra deliveries ('C12345-EXTRA1', 'Test C12345-EXTRA1').
    """
    if not webshop_id:
        return True
    w = str(webshop_id).strip().lower()
    if not w:
        return True
    s = str(so_name or "").strip().lower()
    if not s:
        return False
    s_dash = s.replace("/", "-")
    return w in (s, f"test {s}", s_dash, f"test {s_dash}")


def _split_open_and_other_pools(open_pool, other_pool, batch_limit):
    """
    Allocate at most 60% of batch_limit (120 of 200) to open deliveries and
    reserve 40% (80 of 200) for closed/other records, with free slots spilling
    over to whichever side still has waiting candidates.
    """
    batch_limit = max(1, int(batch_limit or 200))
    open_cap = int(batch_limit * 0.6)
    other_cap = batch_limit - open_cap

    take_open = min(len(open_pool), open_cap)
    take_other = min(len(other_pool), other_cap)

    rem = batch_limit - (take_open + take_other)
    if rem > 0 and len(open_pool) > take_open:
        extra = min(rem, len(open_pool) - take_open)
        take_open += extra
        rem -= extra
    if rem > 0 and len(other_pool) > take_other:
        extra = min(rem, len(other_pool) - take_other)
        take_other += extra

    return open_pool[:take_open] + other_pool[:take_other]


def _build_age_limits_domain(now, enforce_age_limits=True):
    """Build age/not-found throttling domain (without status-group terminal filter)."""
    if not enforce_age_limits:
        return []
    cutoff_60d = now - timedelta(days=60)
    cutoff_180d = now - timedelta(days=180)
    cutoff_24h = now - timedelta(hours=24)
    return [
        ("create_date", ">", cutoff_180d),
        "|",
        ("create_date", ">=", cutoff_60d),
        "|",
        ("monta_last_status_check", "=", False),
        ("monta_last_status_check", "<=", cutoff_24h),
        "|",
        ("monta_not_found", "=", False),
        "|",
        ("create_date", ">=", cutoff_24h),
        "|",
        ("monta_last_status_check", "=", False),
        ("monta_last_status_check", "<=", cutoff_24h),
    ]


def _build_non_terminal_and_age_domain(now, enforce_age_limits=True, include_open_delivered_returned=False):
    """
    Build domain tail that:
      - Explicitly includes empty monta_status_group (False/NULL) alongside
        groups not in ('delivered', 'returned', 'cancelled') — keeping
        'blocked' and 'error' in rotation.
      - When include_open_delivered_returned=True (for open deliveries, state != 'done'):
        keeps 'delivered' and 'returned' in rotation until closed in Odoo
        (only excludes 'cancelled' when not waiting for cancel).
      - When enforce_age_limits=True:
          * Stops after 180 days.
          * Throttles records 60–180 days old to at most 1 check per 24 hours.
          * Throttles 'not found' records older than 24 hours to at most 1 check
            per 24 hours (orders younger than 24 hours may be checked every run).
    """
    if include_open_delivered_returned:
        domain = [
            "|",
            ("monta_status_group", "=", False),
            ("monta_status_group", "!=", "cancelled"),
        ]
    else:
        domain = [
            "|",
            ("monta_status_group", "=", False),
            ("monta_status_group", "not in", list(MontaStatusNormalizer.TERMINAL_GROUPS)),
        ]
    domain.extend(_build_age_limits_domain(now, enforce_age_limits=enforce_age_limits))
    return domain


def _search_priority_bucket(model, domain, limit):
    """
    Select never-checked records (monta_last_status_check == False) first,
    then oldest checked records (monta_last_status_check ASC, id ASC).
    Avoids PostgreSQL's default ASC NULLS LAST starvation.
    """
    if limit <= 0:
        return model.browse()
    unchecked = model.search(
        domain + [("monta_last_status_check", "=", False)],
        limit=limit,
        order="id asc",
    )
    rem = limit - len(unchecked)
    if rem <= 0:
        return unchecked
    checked_domain = domain + [("monta_last_status_check", "!=", False)]
    if unchecked:
        checked_domain.append(("id", "not in", unchecked.ids))
    checked = model.search(
        checked_domain,
        limit=rem,
        order="monta_last_status_check asc, id asc",
    )
    return unchecked + checked


class SaleOrder(models.Model):
    _inherit = "sale.order"

    monta_status = fields.Char(string="Monta Status", copy=False, index=True)
    monta_status_group = fields.Selection(
        selection=MontaStatusNormalizer.STATUS_GROUP_SELECTION,
        string="Monta Status Group",
        copy=False,
        index=True,
    )
    monta_status_code = fields.Char(string="Monta Status Code", copy=False)
    monta_status_source = fields.Selection(
        selection=[("shipments", "Shipments"), ("orderevents", "Order Events"), ("orders", "Orders Header")],
        string="Monta Status Source",
        copy=False,
    )
    monta_track_trace = fields.Char(string="Monta Track & Trace", copy=False)
    monta_last_sync = fields.Datetime(string="Monta Last Sync", copy=False)
    monta_last_status_check = fields.Datetime(
        string="Monta Last Status Check",
        copy=False,
        index=True,
    )
    monta_not_found = fields.Boolean(
        string="Monta Not Found",
        default=False,
        copy=False,
        index=True,
    )
    monta_last_not_found_log_at = fields.Datetime(
        string="Monta Last Not-Found Log At",
        copy=False,
    )

    # ------------------------------------------------------------------
    # Commit & Backfill Helpers
    # ------------------------------------------------------------------
    @api.model
    def _monta_in_test_mode(self):
        return (
            bool(getattr(threading.current_thread(), "testing", False))
            or bool(self.env.registry.in_test_mode())
            or bool(tools.config.get("test_enable"))
            or bool(self.env.context.get("monta_no_commit"))
        )

    @api.model
    def _monta_commit_cursor(self):
        self.env.cr.commit()

    @api.model
    def _monta_maybe_commit(self, allow_commit, processed_count, commit_every=20, force=False):
        if not allow_commit or self._monta_in_test_mode():
            return False
        if processed_count <= 0:
            return False
        if force or (commit_every and processed_count % commit_every == 0):
            self._monta_commit_cursor()
            return True
        return False

    @api.model
    def _monta_backfill_status_groups(self, force=False):
        """
        Fill empty monta_status_group once from existing monta_status text
        locally in Python (zero HTTP calls to Monta).
        NEVER backfill renewal or extra pickings (-PICK<id>, -YYYYMMDD, -EXTRA<n>).
        """
        ICP = self.env["ir.config_parameter"].sudo()
        if not force and ICP.get_param(_BACKFILL_PARAM_KEY) == "1":
            return {"orders": 0, "pickings": 0}

        so_count = 0
        pick_count = 0

        orders = self.sudo().search([
            ("monta_status", "!=", False),
            ("monta_status_group", "=", False),
        ])
        so_by_group = defaultdict(list)
        for so in orders:
            if _is_non_base_webshop_id(so.monta_order_id, so.name):
                continue
            grp = MontaStatusNormalizer.group_from_text(so.monta_status)
            if grp:
                so_by_group[grp].append(so.id)
        for grp, ids in so_by_group.items():
            self.sudo().browse(ids).with_context(skip_monta_write_hook=True).write({
                "monta_status_group": grp,
            })
            so_count += len(ids)

        Picking = self.env["stock.picking"].sudo()
        pickings = Picking.search([
            ("monta_status", "!=", False),
            ("monta_status_group", "=", False),
        ])
        pick_by_group = defaultdict(list)
        for p in pickings:
            so_name = p.sale_id.name if p.sale_id else None
            if _is_non_base_webshop_id(p.monta_webshop_order_id, so_name):
                continue
            grp = MontaStatusNormalizer.group_from_text(p.monta_status)
            if grp:
                pick_by_group[grp].append(p.id)
        for grp, ids in pick_by_group.items():
            Picking.browse(ids).write({"monta_status_group": grp})
            pick_count += len(ids)

        if not force:
            ICP.set_param(_BACKFILL_PARAM_KEY, "1")
        return {"orders": so_count, "pickings": pick_count}

    # ------------------------------------------------------------------
    # Base Picking & Reference Helpers (Staging "Test " Aware)
    # ------------------------------------------------------------------
    def _monta_get_base_pickings(self):
        self.ensure_one()
        return self.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and not p.monta_bun_import
            and (p.monta_pushed or p.monta_webshop_order_id)
            and _is_base_webshop_id_for_so(p.monta_webshop_order_id, self.name)
        )

    def _monta_candidate_reference(self):
        """
        Prefer the monta_webshop_order_id of the base delivery when set
        (critical in staging mode where orders carry the 'Test ' prefix).
        """
        self.ensure_one()
        base_pickings = self._monta_get_base_pickings()
        active_with_wid = base_pickings.filtered(
            lambda p: bool(p.monta_webshop_order_id) and p.state != "cancel"
        )
        if active_with_wid:
            return active_with_wid[-1].monta_webshop_order_id
        any_with_wid = base_pickings.filtered(lambda p: bool(p.monta_webshop_order_id))
        if any_with_wid:
            return any_with_wid[-1].monta_webshop_order_id
        return self.monta_order_id or self.name

    @api.model
    def _monta_select_sale_orders_for_status_sync(self, batch_limit=200, enforce_age_limits=True, now=None):
        """
        Select up to batch_limit Sale Orders that have an outgoing delivery sent to Monta
        (monta_pushed or monta_webshop_order_id), splitting max 120/200 open vs 80/200 other.
        """
        now = now or fields.Datetime.now()
        base_domain = [
            ("state", "in", ["sale", "done"]),
            ("monta_bun_import", "=", False),
            ("picking_ids.picking_type_code", "=", "outgoing"),
            "|",
            ("picking_ids.monta_pushed", "=", True),
            ("picking_ids.monta_webshop_order_id", "!=", False),
        ] + _build_non_terminal_and_age_domain(now, enforce_age_limits=enforce_age_limits)

        open_pick_domain = [
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("state", "not in", ("done", "cancel")),
            ("sale_id", "!=", False),
            "|",
            ("monta_pushed", "=", True),
            ("monta_webshop_order_id", "!=", False),
        ]
        open_so_ids = self.env["stock.picking"].sudo().search(open_pick_domain).mapped("sale_id").ids

        if open_so_ids:
            open_pool = _search_priority_bucket(
                self, base_domain + [("id", "in", open_so_ids)], batch_limit
            )
            other_pool = _search_priority_bucket(
                self, base_domain + [("id", "not in", open_so_ids)], batch_limit
            )
        else:
            open_pool = self.browse()
            other_pool = _search_priority_bucket(self, base_domain, batch_limit)

        return _split_open_and_other_pools(open_pool, other_pool, batch_limit)

    def action_monta_sync_status(self):
        _logger.info("[Monta] Manual sync for %d sales orders", len(self))
        self._monta_sync_batch(
            include_renewals=(len(self) == 1),
            allow_commit=False,
        )
        return True

    @api.model
    def cron_monta_sync_status(self, batch_limit=200):
        cfg = self.env["monta.config"].sudo().get_singleton()
        if cfg and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta] Skipping status sync cron: shared HTTP 429 cooldown is active.")
            return True

        self._monta_backfill_status_groups()
        now = fields.Datetime.now()
        shared_resolvers = {}

        # 1. Sync Sale Orders (base orders only — NEVER renewal pickings here)
        orders = self._monta_select_sale_orders_for_status_sync(
            batch_limit=batch_limit, enforce_age_limits=True, now=now
        )
        _logger.info("[Monta] Cron sync starting for %d orders", len(orders))
        so_stats = orders._monta_sync_batch(
            include_renewals=False,
            allow_commit=True,
            commit_every=20,
            resolver_cache=shared_resolvers,
            wait_on_rate_limit=True,
        ) or {}

        # 2. Sync Pickings (independent queue for base & renewal pickings, 120/80 split)
        #    Skipped when the order batch already stopped on 401/403/429 (same connection)
        #    or another job set the shared HTTP 429 cooldown.
        if so_stats.get("stopped") and so_stats.get("stop_code") in _CONNECTION_HALT_CODES:
            _logger.warning(
                "[Monta] Skipping picking status batch: order batch stopped on HTTP %s.",
                so_stats.get("stop_code"),
            )
        elif cfg and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta] Skipping picking status batch: shared HTTP 429 cooldown is active.")
        else:
            Picking = self.env["stock.picking"]
            pickings = Picking._monta_select_pickings_for_status_sync(
                batch_limit=batch_limit, enforce_age_limits=True, now=fields.Datetime.now()
            )
            _logger.info("[Monta] Cron sync starting for %d pickings", len(pickings))
            pickings._monta_sync_batch(
                allow_commit=True,
                commit_every=20,
                resolver_cache=shared_resolvers,
                wait_on_rate_limit=True,
            )

        _logger.info("[Monta] Cron sync finished")
        return True

    @api.model
    def action_monta_cleanup_old_statuses(self, batch_limit=50):
        """
        Manual one-time clean-up action (50 records per click, Monta Admins only).
        Never starts automatically.
        """
        if not (self.env.is_superuser() or self.env.user.has_group("base.group_system")):
            raise AccessError(_("Only Monta Administrators can run the parcel status clean-up."))

        self._monta_backfill_status_groups()
        batch_limit = max(1, int(batch_limit or 50))
        now = fields.Datetime.now()
        shared_resolvers = {}

        Picking = self.env["stock.picking"]
        pickings = Picking._monta_select_pickings_for_status_sync(
            batch_limit=batch_limit, enforce_age_limits=False, now=now
        )
        totals = {"checked": 0, "not_found": 0, "errors": 0, "stopped": False, "stop_code": 0}

        def _add(stats):
            stats = stats or {}
            for key in ("checked", "not_found", "errors"):
                totals[key] += int(stats.get(key) or 0)
            if stats.get("stopped"):
                totals["stopped"] = True
                totals["stop_code"] = stats.get("stop_code")

        # Clean-up button: never wait on HTTP 429, stop at once.
        if pickings:
            _add(pickings._monta_sync_batch(
                allow_commit=True,
                commit_every=20,
                resolver_cache=shared_resolvers,
                wait_on_rate_limit=False,
            ))

        rem_slots = batch_limit - len(pickings)
        if rem_slots > 0 and not totals["stopped"]:
            orders = self._monta_select_sale_orders_for_status_sync(
                batch_limit=rem_slots, enforce_age_limits=False, now=fields.Datetime.now()
            )
            if orders:
                _add(orders._monta_sync_batch(
                    include_renewals=False,
                    allow_commit=True,
                    commit_every=20,
                    resolver_cache=shared_resolvers,
                    wait_on_rate_limit=False,
                ))

        remaining_pickings = Picking.sudo().search_count(
            Picking._monta_base_picking_sync_domain()
            + [
                "|",
                "&",
                ("state", "!=", "done"),
                "|",
                ("monta_status_group", "=", False),
                ("monta_status_group", "!=", "cancelled"),
                "&",
                ("state", "=", "done"),
                "|",
                ("monta_status_group", "=", False),
                ("monta_status_group", "not in", list(MontaStatusNormalizer.TERMINAL_GROUPS)),
            ]
        )
        message = _(
            "Checked %(checked)d, not found %(not_found)d, errors %(errors)d, remaining %(rem)d.",
            checked=totals["checked"],
            not_found=totals["not_found"],
            errors=totals["errors"],
            rem=remaining_pickings,
        )
        if totals["stopped"]:
            code = totals["stop_code"]
            if code == 429:
                message += " " + _("Stopped: too many requests.")
            elif code in (401, 403):
                message += " " + _("Stopped: Monta refused the login (HTTP %(code)s).", code=code)
            else:
                message += " " + _("Stopped: %(n)d errors in a row.", n=_MAX_CONSECUTIVE_TRANSIENT_ERRORS)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Monta Parcel Status Clean-Up"),
                "message": message,
                "type": "warning" if totals["stopped"] else "success",
                "sticky": bool(totals["stopped"]),
            },
        }

    # ------------------------------------------------------------------
    # Sale Order Batch Sync
    # ------------------------------------------------------------------
    def _monta_stamp_so_check_time(self, now, base_pickings=None):
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                self.with_context(skip_monta_write_hook=True).write({"monta_last_status_check": now})
                if base_pickings:
                    base_pickings.write({"monta_last_status_check": now})
        except Exception:
            _logger.exception("[Monta] Failed to stamp monta_last_status_check on SO %s", self.name)

    def _monta_sync_batch(
        self,
        include_renewals=False,
        allow_commit=False,
        commit_every=20,
        resolver_cache=None,
        wait_on_rate_limit=False,
    ):
        Snapshot = self.env["monta.order.status"].sudo()
        Log = self.env["monta.sale.log"].sudo()
        resolver_by_company = resolver_cache if resolver_cache is not None else {}
        processed = 0
        consecutive_transient_errors = 0
        stats = {"checked": 0, "not_found": 0, "errors": 0, "stopped": False, "stop_code": 0}

        for so in self:
            now = fields.Datetime.now()
            base_pickings = so._monta_get_base_pickings()
            if allow_commit and base_pickings:
                locked_all = True
                for bp in base_pickings:
                    if callable(getattr(bp, "_monta_try_lock_picking_skip_locked", None)) and not bp._monta_try_lock_picking_skip_locked():
                        locked_all = False
                        break
                if not locked_all:
                    _logger.info("[Monta] SO %s skipped: base delivery is locked by another job.", so.name)
                    continue
            ref = so._monta_candidate_reference()
            if not ref:
                _logger.warning("[Monta] %s has no reference; skipping", so.display_name)
                so._monta_stamp_so_check_time(now, base_pickings=base_pickings)
                processed += 1
                self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue

            company = so.company_id or self.env.company
            resolver = resolver_by_company.get(company.id)
            if not resolver:
                try:
                    resolver = MontaStatusResolver(self.env, company=company)
                    resolver_by_company[company.id] = resolver
                except Exception as exc:
                    stats["errors"] += 1
                    _logger.error(
                        "[Monta] Resolver init failed for company %s (%s): %s",
                        company.display_name, company.id, exc,
                    )
                    try:
                        with self.env.cr.savepoint():
                            Log.log_event(
                                name=f"Status Sync Config Error [{so.name}]",
                                payload={"order": so.name, "error": str(exc)},
                                level="error",
                                sale_order=so,
                                category="status_sync",
                            )
                    except Exception:
                        pass
                    so._monta_stamp_so_check_time(now, base_pickings=base_pickings)
                    processed += 1
                    self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                    continue

            resolver.wait_on_rate_limit = bool(wait_on_rate_limit)
            try:
                status, meta = resolver.resolve(ref)
            except MontaResolverHttpError as http_exc:
                # Connection-wide errors (401, 403, 429): stop batch immediately, do NOT set check date, write ONE log.
                if http_exc.status_code in _CONNECTION_HALT_CODES:
                    if http_exc.status_code == 429:
                        try:
                            cfg_rl = self.env["monta.config"].sudo().get_singleton()
                            if cfg_rl and callable(getattr(cfg_rl, "set_rate_limit_until", None)):
                                cfg_rl.set_rate_limit_until(seconds=getattr(http_exc, "retry_after", None))
                        except Exception:
                            pass
                    stats["stopped"] = True
                    stats["stop_code"] = http_exc.status_code
                    _logger.error("[Monta] Connection-level HTTP %s on %s; halting SO status batch.", http_exc.status_code, ref)
                    try:
                        with self.env.cr.savepoint():
                            Log.log_event(
                                name=f"Monta Status Batch Halted (HTTP {http_exc.status_code})",
                                payload={"order": so.name, "ref": ref, "status_code": http_exc.status_code, "error": str(http_exc)},
                                level="error",
                                category="status_sync",
                            )
                    except Exception:
                        pass
                    break

                # Per-order timeout / 5xx: keep old status, set check date, log error, stop after 5 in a row.
                consecutive_transient_errors += 1
                stats["errors"] += 1
                _logger.error("[Monta] %s (%s) -> API error (%d/%d): %s", so.name, ref, consecutive_transient_errors, _MAX_CONSECUTIVE_TRANSIENT_ERRORS, http_exc)
                try:
                    with self.env.cr.savepoint():
                        Log.log_event(
                            name=f"Status Sync API Error [{ref}]",
                            payload={"order": so.name, "ref": ref, "status_code": http_exc.status_code, "error": str(http_exc)},
                            level="error",
                            sale_order=so,
                            category="status_sync",
                        )
                except Exception:
                    pass
                so._monta_stamp_so_check_time(now, base_pickings=base_pickings)
                processed += 1
                self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                if consecutive_transient_errors >= _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                    stats["stopped"] = True
                    stats["stop_code"] = "errors"
                    try:
                        with self.env.cr.savepoint():
                            Log.log_event(
                                name=f"Monta Status Batch Stopped After {_MAX_CONSECUTIVE_TRANSIENT_ERRORS} Consecutive Errors",
                                payload={"last_ref": ref, "error": str(http_exc)},
                                level="error",
                                category="status_sync",
                            )
                    except Exception:
                        pass
                    break
                continue
            except Exception as exc:
                consecutive_transient_errors += 1
                stats["errors"] += 1
                _logger.exception("[Monta] %s (%s) -> resolve() failed: %s", so.name, ref, exc)
                try:
                    with self.env.cr.savepoint():
                        Log.log_event(
                            name=f"Status Sync Exception [{ref}]",
                            payload={"order": so.name, "ref": ref, "error": str(exc)},
                            level="error",
                            sale_order=so,
                            category="status_sync",
                        )
                except Exception:
                    pass
                so._monta_stamp_so_check_time(now, base_pickings=base_pickings)
                processed += 1
                self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                if consecutive_transient_errors >= _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                    stats["stopped"] = True
                    stats["stop_code"] = "errors"
                    break
                continue

            # Reset consecutive transient counter on any valid Monta response (found or genuine 404)
            consecutive_transient_errors = 0
            meta = meta or {}
            now = fields.Datetime.now()

            # Genuine Not Found -> keep delivery open, keep old status text, log at most once per 24h
            if not status:
                nf_timestamps = [t for t in [so.monta_last_not_found_log_at] + [bp.monta_last_not_found_log_at for bp in base_pickings] if t]
                last_nf_log = max(nf_timestamps) if nf_timestamps else False
                should_log_nf = (
                    not last_nf_log
                    or last_nf_log <= now - timedelta(hours=24)
                )
                so_nf_vals = {
                    "monta_last_status_check": now,
                    "monta_not_found": True,
                }
                if should_log_nf:
                    so_nf_vals["monta_last_not_found_log_at"] = now
                if "monta_on_monta" in so._fields:
                    so_nf_vals["monta_on_monta"] = False

                try:
                    with self.env.cr.savepoint():
                        so.with_context(skip_monta_write_hook=True).write(so_nf_vals)
                        if base_pickings:
                            pick_nf_vals = {
                                "monta_last_status_check": now,
                                "monta_not_found": True,
                            }
                            if should_log_nf:
                                pick_nf_vals["monta_last_not_found_log_at"] = now
                            base_pickings.write(pick_nf_vals)
                        if should_log_nf:
                            Log.log_event(
                                name=f"Order Not Found in Monta [{ref}]",
                                payload={"order": so.name, "ref": ref, "reason": meta.get("reason")},
                                level="info",
                                sale_order=so,
                                category="status_sync",
                            )
                except Exception:
                    _logger.exception("[Monta] Failed recording not-found state for %s", so.name)
                    so._monta_stamp_so_check_time(now, base_pickings=base_pickings)

                stats["not_found"] += 1
                _logger.warning("[Monta] %s (%s) -> not found in Monta (%s)", so.name, ref, meta.get("reason"))
                processed += 1
                self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue

            raw_status = meta.get("monta_raw_status") or status
            shipped_dt = meta.get("shipped_dt")
            group = MontaStatusNormalizer.classify_group(
                raw_status,
                is_blocked=bool(meta.get("header_blocked")),
                is_backorder=bool(meta.get("header_backorder")),
                shipped_dt=shipped_dt,
            )

            vals_so = {
                "monta_status": raw_status,
                "monta_status_group": group,
                "monta_status_code": meta.get("status_code"),
                "monta_status_source": meta.get("source") or "orders",
                "monta_track_trace": meta.get("track_trace"),
                "monta_last_sync": now,
                "monta_last_status_check": now,
                "monta_not_found": False,
            }
            if "monta_order_ref" in so._fields:
                vals_so["monta_order_ref"] = meta.get("monta_order_ref")
            if "monta_delivery_message" in so._fields:
                vals_so["monta_delivery_message"] = meta.get("delivery_message")
            if "monta_delivery_date" in so._fields:
                vals_so["monta_delivery_date"] = meta.get("delivery_date")
            if "monta_status_raw" in so._fields:
                vals_so["monta_status_raw"] = meta.get("status_raw")
            if "monta_on_monta" in so._fields:
                vals_so["monta_on_monta"] = bool(meta.get("monta_order_ref"))

            try:
                with self.env.cr.savepoint():
                    so.with_context(skip_monta_write_hook=True).write(vals_so)

                    prev_by_pid = {}
                    if base_pickings:
                        for picking in base_pickings:
                            prev_by_pid[picking.id] = (
                                picking.monta_status_group,
                                not bool(picking.monta_last_status_check),
                            )
                        vals_pick = {
                            "monta_status": raw_status,
                            "monta_status_group": group,
                            "monta_status_code": meta.get("status_code"),
                            "monta_track_trace": meta.get("track_trace"),
                            "monta_delivery_date": meta.get("delivery_date"),
                            "monta_last_status_check": now,
                            "monta_not_found": False,
                        }
                        base_pickings.write(vals_pick)

                        if group == "cancelled":
                            for picking in base_pickings:
                                if picking.state not in ("done", "cancel"):
                                    picking._monta_handle_status_cancelled_in_monta(ref)
                        elif MontaStatusNormalizer.should_close_delivery(group, shipped_dt=shipped_dt):
                            for picking in base_pickings:
                                if picking.state not in ("done", "cancel"):
                                    if getattr(picking, "monta_cancel_state", "none") == "pending":
                                        picking._monta_handle_cancel_refused_already_shipped(ref)
                                    _logger.info("[Monta propagation] Closing base picking %s (group=%s, shipped_dt=%s)", picking.name, group, shipped_dt)
                                    picking._monta_validate_on_shipped_confirmation(webshop_order_id=ref, meta=meta)
                                elif hasattr(picking, "_monta_check_and_record_order_change"):
                                    order_payload_chk = {}
                                    if meta.get("status_raw"):
                                        try:
                                            pr = json.loads(meta["status_raw"]) if isinstance(meta["status_raw"], str) else meta["status_raw"]
                                            order_payload_chk = pr.get("order") or {} if isinstance(pr, dict) else {}
                                        except Exception:
                                            order_payload_chk = {}
                                    picking._monta_check_and_record_order_change(order_payload=order_payload_chk)
                        else:
                            order_payload_chk = {}
                            if meta.get("status_raw"):
                                try:
                                    pr = json.loads(meta["status_raw"]) if isinstance(meta["status_raw"], str) else meta["status_raw"]
                                    order_payload_chk = pr.get("order") or {} if isinstance(pr, dict) else {}
                                except Exception:
                                    order_payload_chk = {}
                            for picking in base_pickings:
                                if hasattr(picking, "_monta_check_and_record_order_change"):
                                    picking._monta_check_and_record_order_change(order_payload=order_payload_chk)

                    Snapshot.upsert_for_order(
                        so,
                        monta_order_ref=meta.get("monta_order_ref") or ref,
                        monta_raw_status=raw_status,
                        order_status=status,
                        delivery_message=meta.get("delivery_message"),
                        track_trace_url=meta.get("track_trace"),
                        delivery_date=meta.get("delivery_date"),
                        status_raw=meta.get("status_raw"),
                        last_sync=now,
                    )

                    if base_pickings:
                        for picking in base_pickings:
                            if hasattr(picking, "_monta_handle_status_group_change"):
                                prev_grp, was_first = prev_by_pid.get(picking.id, (False, False))
                                picking._monta_handle_status_group_change(
                                    prev_group=prev_grp,
                                    new_group=group,
                                    was_first_check=was_first,
                                    raw_status=raw_status,
                                    meta=meta,
                                    now=now,
                                )
            except Exception as exc:
                stats["errors"] += 1
                _logger.exception("[Monta] SO status write/propagation failed for %s: %s", so.name, exc)
                so._monta_stamp_so_check_time(now, base_pickings=base_pickings)

            # Manual single-SO sync ONLY: check non-terminal renewals independently
            if include_renewals:
                renewal_pickings = so.picking_ids.filtered(
                    lambda p: p.picking_type_code == "outgoing"
                    and not p.monta_bun_import
                    and p.monta_pushed
                    and p.monta_webshop_order_id
                    and not p._monta_is_base_picking_of_so()
                    and (not p.monta_status_group or p.monta_status_group not in MontaStatusNormalizer.TERMINAL_GROUPS)
                )
                if renewal_pickings:
                    renewal_pickings._monta_sync_batch(
                        allow_commit=False,
                        resolver_cache=resolver_by_company,
                    )

            processed += 1
            self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)

        self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every, force=True)
        stats["checked"] = processed
        return stats


class StockPicking(models.Model):
    _inherit = "stock.picking"

    monta_status_group = fields.Selection(
        selection=MontaStatusNormalizer.STATUS_GROUP_SELECTION,
        string="Monta Status Group",
        copy=False,
        index=True,
    )
    monta_last_status_check = fields.Datetime(
        string="Monta Last Status Check",
        copy=False,
        index=True,
    )
    monta_not_found = fields.Boolean(
        string="Monta Not Found",
        default=False,
        copy=False,
        index=True,
    )
    monta_last_not_found_log_at = fields.Datetime(
        string="Monta Last Not-Found Log At",
        copy=False,
    )

    def _monta_is_base_picking_of_so(self):
        self.ensure_one()
        return bool(
            self.sale_id
            and self.picking_type_code == "outgoing"
            and not self.monta_bun_import
            and _is_base_webshop_id_for_so(self.monta_webshop_order_id, self.sale_id.name)
        )

    def _monta_candidate_reference(self):
        self.ensure_one()
        if self.monta_webshop_order_id:
            return self.monta_webshop_order_id
        if self.sale_id and self.monta_pushed:
            return self.sale_id.name
        return False

    @api.model
    def _monta_base_picking_sync_domain(self):
        return [
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("state", "!=", "cancel"),
            "|",
            ("monta_pushed", "=", True),
            ("monta_webshop_order_id", "!=", False),
        ]

    @api.model
    def _monta_select_pickings_for_status_sync(self, batch_limit=200, enforce_age_limits=True, now=None):
        now = now or fields.Datetime.now()
        base = self._monta_base_picking_sync_domain()
        # Open deliveries stay in the queue even when monta_status_group is 'delivered'
        # or 'returned', until they are closed ('done'/'cancel') in Odoo.
        open_domain = (
            base
            + [("state", "!=", "done")]
            + _build_non_terminal_and_age_domain(
                now,
                enforce_age_limits=enforce_age_limits,
                include_open_delivered_returned=True,
            )
        )
        closed_domain = (
            base
            + [("state", "=", "done")]
            + _build_non_terminal_and_age_domain(
                now,
                enforce_age_limits=enforce_age_limits,
                include_open_delivered_returned=False,
            )
        )

        open_pool = _search_priority_bucket(self, open_domain, batch_limit)
        closed_pool = _search_priority_bucket(self, closed_domain, batch_limit)
        return _split_open_and_other_pools(open_pool, closed_pool, batch_limit)

    def action_monta_sync_status(self):
        _logger.info("[Monta] Manual sync for %d pickings", len(self))
        self._monta_sync_batch(allow_commit=False)
        return True

    @api.model
    def cron_monta_sync_status(self, batch_limit=200):
        cfg = self.env["monta.config"].sudo().get_singleton()
        if cfg and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta] Skipping picking status sync cron: shared HTTP 429 cooldown is active.")
            return True
        self.env["sale.order"]._monta_backfill_status_groups()
        pickings = self._monta_select_pickings_for_status_sync(
            batch_limit=batch_limit, enforce_age_limits=True, now=fields.Datetime.now()
        )
        _logger.info("[Monta] Picking Cron sync starting for %d pickings", len(pickings))
        pickings._monta_sync_batch(allow_commit=True, commit_every=20, wait_on_rate_limit=True)
        _logger.info("[Monta] Picking Cron sync finished")
        return True

    def _monta_stamp_picking_check_time(self, now):
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                self.write({"monta_last_status_check": now})
        except Exception:
            _logger.exception("[Monta] Failed to stamp monta_last_status_check on picking %s", self.name)

    def _monta_sync_batch(self, allow_commit=False, commit_every=20, resolver_cache=None, wait_on_rate_limit=False):
        Snapshot = self.env["monta.order.status"].sudo()
        Log = self.env["monta.sale.log"].sudo()
        SaleOrderModel = self.env["sale.order"]
        resolver_by_company = resolver_cache if resolver_cache is not None else {}
        processed = 0
        consecutive_transient_errors = 0
        stats = {"checked": 0, "not_found": 0, "errors": 0, "stopped": False, "stop_code": 0}

        for picking in self:
            if allow_commit and callable(getattr(picking, "_monta_try_lock_picking_skip_locked", None)):
                if not picking._monta_try_lock_picking_skip_locked():
                    _logger.info("[Monta] Picking %s skipped: locked by another job.", picking.name)
                    continue
            now = fields.Datetime.now()
            ref = picking._monta_candidate_reference()
            if not ref:
                picking._monta_stamp_picking_check_time(now)
                processed += 1
                SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue

            company = picking.company_id or self.env.company
            resolver = resolver_by_company.get(company.id)
            if not resolver:
                try:
                    resolver = MontaStatusResolver(self.env, company=company)
                    resolver_by_company[company.id] = resolver
                except Exception as exc:
                    stats["errors"] += 1
                    _logger.error("[Monta] Resolver init failed for company %s: %s", company.display_name, exc)
                    try:
                        with self.env.cr.savepoint():
                            Log.log_event(
                                name=f"Picking Status Sync Config Error [{picking.name}]",
                                payload={"picking": picking.name, "ref": ref, "error": str(exc)},
                                level="error",
                                sale_order=picking.sale_id,
                                picking=picking,
                                category="status_sync",
                            )
                    except Exception:
                        pass
                    picking._monta_stamp_picking_check_time(now)
                    processed += 1
                    SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                    continue

            resolver.wait_on_rate_limit = bool(wait_on_rate_limit)
            try:
                status, meta = resolver.resolve(ref)
            except MontaResolverHttpError as http_exc:
                # Connection-wide errors (401, 403, 429): stop batch immediately, do NOT set check date, write ONE log.
                if http_exc.status_code in _CONNECTION_HALT_CODES:
                    if http_exc.status_code == 429:
                        try:
                            cfg_rl = self.env["monta.config"].sudo().get_singleton()
                            if cfg_rl and callable(getattr(cfg_rl, "set_rate_limit_until", None)):
                                cfg_rl.set_rate_limit_until(seconds=getattr(http_exc, "retry_after", None))
                        except Exception:
                            pass
                    stats["stopped"] = True
                    stats["stop_code"] = http_exc.status_code
                    _logger.error("[Monta] Connection-level HTTP %s on %s; halting Picking status batch.", http_exc.status_code, ref)
                    try:
                        with self.env.cr.savepoint():
                            Log.log_event(
                                name=f"Monta Picking Status Batch Halted (HTTP {http_exc.status_code})",
                                payload={"picking": picking.name, "ref": ref, "status_code": http_exc.status_code, "error": str(http_exc)},
                                level="error",
                                category="status_sync",
                            )
                    except Exception:
                        pass
                    break

                # Per-order timeout / 5xx: keep old status, set check date, log error, stop after 5 in a row.
                consecutive_transient_errors += 1
                stats["errors"] += 1
                _logger.error("[Monta] Picking %s (%s) -> API error (%d/%d): %s", picking.name, ref, consecutive_transient_errors, _MAX_CONSECUTIVE_TRANSIENT_ERRORS, http_exc)
                try:
                    with self.env.cr.savepoint():
                        Log.log_event(
                            name=f"Picking Status Sync API Error [{ref}]",
                            payload={
                                "picking": picking.name,
                                "ref": ref,
                                "status_code": http_exc.status_code,
                                "error": str(http_exc),
                            },
                            level="error",
                            sale_order=picking.sale_id,
                            picking=picking,
                            category="status_sync",
                        )
                except Exception:
                    pass
                picking._monta_stamp_picking_check_time(now)
                processed += 1
                SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                if consecutive_transient_errors >= _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                    stats["stopped"] = True
                    stats["stop_code"] = "errors"
                    try:
                        with self.env.cr.savepoint():
                            Log.log_event(
                                name=f"Monta Picking Status Batch Stopped After {_MAX_CONSECUTIVE_TRANSIENT_ERRORS} Consecutive Errors",
                                payload={"last_ref": ref, "error": str(http_exc)},
                                level="error",
                                category="status_sync",
                            )
                    except Exception:
                        pass
                    break
                continue
            except Exception as exc:
                consecutive_transient_errors += 1
                stats["errors"] += 1
                _logger.exception("[Monta] Picking %s (%s) -> resolve() failed: %s", picking.name, ref, exc)
                try:
                    with self.env.cr.savepoint():
                        Log.log_event(
                            name=f"Picking Status Sync Exception [{ref}]",
                            payload={"picking": picking.name, "ref": ref, "error": str(exc)},
                            level="error",
                            sale_order=picking.sale_id,
                            picking=picking,
                            category="status_sync",
                        )
                except Exception:
                    pass
                picking._monta_stamp_picking_check_time(now)
                processed += 1
                SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                if consecutive_transient_errors >= _MAX_CONSECUTIVE_TRANSIENT_ERRORS:
                    stats["stopped"] = True
                    stats["stop_code"] = "errors"
                    break
                continue

            consecutive_transient_errors = 0
            meta = meta or {}
            now = fields.Datetime.now()

            # Genuine Not Found -> keep delivery open, keep old status text, log at most once per 24h
            if not status:
                is_base_of_so = picking._monta_is_base_picking_of_so()
                nf_timestamps = [picking.monta_last_not_found_log_at]
                if is_base_of_so and picking.sale_id.monta_last_not_found_log_at:
                    nf_timestamps.append(picking.sale_id.monta_last_not_found_log_at)
                nf_timestamps = [t for t in nf_timestamps if t]
                last_nf_log = max(nf_timestamps) if nf_timestamps else False
                should_log_nf = (
                    not last_nf_log
                    or last_nf_log <= now - timedelta(hours=24)
                )
                nf_vals = {
                    "monta_last_status_check": now,
                    "monta_not_found": True,
                }
                if should_log_nf:
                    nf_vals["monta_last_not_found_log_at"] = now
                try:
                    with self.env.cr.savepoint():
                        picking.write(nf_vals)
                        if is_base_of_so:
                            so_nf_vals = {
                                "monta_last_status_check": now,
                                "monta_not_found": True,
                            }
                            if should_log_nf:
                                so_nf_vals["monta_last_not_found_log_at"] = now
                            picking.sale_id.with_context(skip_monta_write_hook=True).write(so_nf_vals)
                        if should_log_nf:
                            Log.log_event(
                                name=f"Picking Order Not Found in Monta [{ref}]",
                                payload={"picking": picking.name, "ref": ref, "reason": meta.get("reason")},
                                level="info",
                                sale_order=picking.sale_id,
                                picking=picking,
                                category="status_sync",
                            )
                except Exception:
                    _logger.exception("[Monta] Failed recording not-found state on picking %s", picking.name)
                    picking._monta_stamp_picking_check_time(now)

                stats["not_found"] += 1
                _logger.warning("[Monta] Picking %s (%s) -> not found in Monta (%s)", picking.name, ref, meta.get("reason"))
                processed += 1
                SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue

            raw_status = meta.get("monta_raw_status") or status
            shipped_dt = meta.get("shipped_dt")
            group = MontaStatusNormalizer.classify_group(
                raw_status,
                is_blocked=bool(meta.get("header_blocked")),
                is_backorder=bool(meta.get("header_backorder")),
                shipped_dt=shipped_dt,
            )

            vals = {
                "monta_status": raw_status,
                "monta_status_group": group,
                "monta_status_code": meta.get("status_code"),
                "monta_track_trace": meta.get("track_trace"),
                "monta_delivery_date": meta.get("delivery_date"),
                "monta_last_status_check": now,
                "monta_not_found": False,
            }
            try:
                with self.env.cr.savepoint():
                    prev_group = picking.monta_status_group
                    was_first_check = not bool(picking.monta_last_status_check)
                    picking.write(vals)

                    # Mirror ONLY to parent SO if this is the BASE delivery (supports 'Test ' staging prefix; never renewals)
                    if picking._monta_is_base_picking_of_so():
                        vals_so = {
                            "monta_status": raw_status,
                            "monta_status_group": group,
                            "monta_status_code": meta.get("status_code"),
                            "monta_track_trace": meta.get("track_trace"),
                            "monta_last_sync": now,
                            "monta_last_status_check": now,
                            "monta_not_found": False,
                        }
                        if "monta_delivery_date" in picking.sale_id._fields:
                            vals_so["monta_delivery_date"] = meta.get("delivery_date")
                        if "monta_delivery_message" in picking.sale_id._fields:
                            vals_so["monta_delivery_message"] = meta.get("delivery_message")
                        picking.sale_id.with_context(skip_monta_write_hook=True).write(vals_so)

                    if group == "cancelled" and picking.state not in ("done", "cancel"):
                        picking._monta_handle_status_cancelled_in_monta(ref)
                    elif MontaStatusNormalizer.should_close_delivery(group, shipped_dt=shipped_dt) and picking.state not in ("done", "cancel"):
                        if getattr(picking, "monta_cancel_state", "none") == "pending":
                            picking._monta_handle_cancel_refused_already_shipped(ref)
                        _logger.info("[Monta] Closing picking %s (group=%s, shipped_dt=%s)", picking.name, group, shipped_dt)
                        picking._monta_validate_on_shipped_confirmation(webshop_order_id=ref, meta=meta)
                    elif hasattr(picking, "_monta_check_and_record_order_change"):
                        order_payload_chk = {}
                        if meta.get("status_raw"):
                            try:
                                pr = json.loads(meta["status_raw"]) if isinstance(meta["status_raw"], str) else meta["status_raw"]
                                order_payload_chk = pr.get("order") or {} if isinstance(pr, dict) else {}
                            except Exception:
                                order_payload_chk = {}
                        picking._monta_check_and_record_order_change(order_payload=order_payload_chk)

                    if picking.sale_id:
                        Snapshot.upsert_for_renewal(
                            picking.sale_id,
                            picking,
                            ref,
                            monta_order_ref=meta.get("monta_order_ref") or ref,
                            monta_raw_status=raw_status,
                            status=status,
                            delivery_message=meta.get("delivery_message"),
                            track_trace=meta.get("track_trace"),
                            delivery_date=meta.get("delivery_date"),
                            status_raw=meta.get("status_raw"),
                            last_sync=now,
                        )

                    if hasattr(picking, "_monta_handle_status_group_change"):
                        picking._monta_handle_status_group_change(
                            prev_group=prev_group,
                            new_group=group,
                            was_first_check=was_first_check,
                            raw_status=raw_status,
                            meta=meta,
                            now=now,
                        )
            except Exception as exc:
                stats["errors"] += 1
                _logger.exception("[Monta] Picking %s (%s) -> write/validate failed: %s", picking.name, ref, exc)
                picking._monta_stamp_picking_check_time(now)

            processed += 1
            SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)

        SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every, force=True)
        stats["checked"] = processed
        return stats
