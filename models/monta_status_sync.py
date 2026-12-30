# -*- coding: utf-8 -*-
import logging
import threading
from collections import defaultdict
from datetime import timedelta

from odoo import api, fields, models, tools, _
from odoo.exceptions import AccessError

from ..services.monta_status_normalizer import MontaStatusNormalizer
from ..services.monta_status_resolver import MontaResolverHttpError, MontaStatusResolver

_logger = logging.getLogger(__name__)

_BACKFILL_PARAM_KEY = "monta.status_group_backfilled_v1"


def _split_open_and_other_pools(open_pool, other_pool, batch_limit):
    """
    Allocate at most 60% of batch_limit (120 of 200) to open deliveries and
    reserve 40% (80 of 200) for closed/other records, with free slots spilling
    over to whichever side still has waiting candidates.
    Works on both Odoo recordsets and plain Python lists.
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


def _build_non_terminal_and_age_domain(now, enforce_age_limits=True):
    """
    Build domain tail that:
      - Explicitly includes empty monta_status_group (False/NULL) alongside
        groups not in ('delivered', 'returned', 'cancelled') — keeping
        'blocked' and 'error' in rotation.
      - When enforce_age_limits=True:
          * Stops after 180 days.
          * Throttles records 60–180 days old to at most 1 check per 24 hours.
    """
    domain = [
        "|",
        ("monta_status_group", "=", False),
        ("monta_status_group", "not in", list(MontaStatusNormalizer.TERMINAL_GROUPS)),
    ]
    if enforce_age_limits:
        cutoff_60d = now - timedelta(days=60)
        cutoff_180d = now - timedelta(days=180)
        cutoff_24h = now - timedelta(hours=24)
        domain.extend([
            ("create_date", ">", cutoff_180d),
            "|",
            ("create_date", ">=", cutoff_60d),
            "|",
            ("monta_last_status_check", "=", False),
            ("monta_last_status_check", "<=", cutoff_24h),
        ])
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
        NEVER backfill renewal pickings whose monta_webshop_order_id contains '-PICK',
        because their historical status text may have been copied from the base order.
        """
        ICP = self.env["ir.config_parameter"].sudo()
        if not force and ICP.get_param(_BACKFILL_PARAM_KEY) == "1":
            return {"orders": 0, "pickings": 0}

        so_count = 0
        pick_count = 0

        # 1. Sale Orders (exclude any with -PICK in monta_order_id just in case)
        orders = self.sudo().search([
            ("monta_status", "!=", False),
            ("monta_status_group", "=", False),
        ])
        so_by_group = defaultdict(list)
        for so in orders:
            if "-pick" in (so.monta_order_id or "").lower():
                continue
            grp = MontaStatusNormalizer.group_from_text(so.monta_status)
            if grp:
                so_by_group[grp].append(so.id)
        for grp, ids in so_by_group.items():
            self.sudo().browse(ids).with_context(skip_monta_write_hook=True).write({
                "monta_status_group": grp,
            })
            so_count += len(ids)

        # 2. Stock Pickings (strictly exclude renewals where monta_webshop_order_id contains '-PICK')
        Picking = self.env["stock.picking"].sudo()
        pickings = Picking.search([
            ("monta_status", "!=", False),
            ("monta_status_group", "=", False),
            "|",
            ("monta_webshop_order_id", "=", False),
            ("monta_webshop_order_id", "not ilike", "-PICK"),
        ])
        pick_by_group = defaultdict(list)
        for p in pickings:
            if "-pick" in (p.monta_webshop_order_id or "").lower():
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
    # Queue Selection
    # ------------------------------------------------------------------
    def _monta_candidate_reference(self):
        self.ensure_one()
        return self.name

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

        # Open SOs = SOs with at least one open pushed/linked outgoing picking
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
        """
        Manual sync from Sale Order form button. Never calls cr.commit().
        Checks renewal pickings ONLY when invoked manually on a single Sale Order,
        and only renewals not yet in ('delivered', 'returned', 'cancelled').
        """
        _logger.info("[Monta] Manual sync for %d sales orders", len(self))
        self._monta_sync_batch(
            include_renewals=(len(self) == 1),
            allow_commit=False,
        )
        return True

    @api.model
    def cron_monta_sync_status(self, batch_limit=200):
        self._monta_backfill_status_groups()
        now = fields.Datetime.now()

        # 1. Sync Sale Orders (initial/base orders only — NEVER renewal pickings here!)
        orders = self._monta_select_sale_orders_for_status_sync(
            batch_limit=batch_limit, enforce_age_limits=True, now=now
        )
        _logger.info("[Monta] Cron sync starting for %d orders", len(orders))
        orders._monta_sync_batch(
            include_renewals=False,
            allow_commit=True,
            commit_every=20,
        )

        # 2. Sync Pickings (independent queue for base & renewal pickings, 120/80 split)
        Picking = self.env["stock.picking"]
        pickings = Picking._monta_select_pickings_for_status_sync(
            batch_limit=batch_limit, enforce_age_limits=True, now=fields.Datetime.now()
        )
        _logger.info("[Monta] Cron sync starting for %d pickings", len(pickings))
        pickings._monta_sync_batch(
            allow_commit=True,
            commit_every=20,
        )

        # 3. Pull Monta-originated shipped outbound orders (BUN & Portal)
        try:
            self.env["monta.outbound.import.service"].sudo().run_outbound_import()
        except Exception:
            _logger.exception("[Monta] Outbound/BUN import failed inside cron_monta_sync_status")

        # 4. Pull received Monta /inbounds PO receipts
        try:
            self.env["monta.inbound.receipt.service"].sudo().run_inbound_receipt_sync()
        except Exception:
            _logger.exception("[Monta] Inbound receipt sync failed inside cron_monta_sync_status")

        # 5. Process due confirmation retries with exponential back-off
        try:
            self.env["monta.confirmation.retry"].sudo().process_due_retries()
        except Exception:
            _logger.exception("[Monta] Confirmation retry processing failed inside cron_monta_sync_status")

        _logger.info("[Monta] Cron sync finished")
        return True

    @api.model
    def action_monta_cleanup_old_statuses(self, batch_limit=50):
        """
        Manual one-time clean-up action (50 records per click, Monta Admins only).
        Never starts automatically. Bypasses the 60d/180d age throttle so all
        historical non-terminal parcels receive their final status.
        """
        if not (self.env.is_superuser() or self.env.user.has_group("base.group_system")):
            raise AccessError(_("Only Monta Administrators can run the parcel status clean-up."))

        self._monta_backfill_status_groups()
        batch_limit = max(1, int(batch_limit or 50))
        now = fields.Datetime.now()

        Picking = self.env["stock.picking"]
        pickings = Picking._monta_select_pickings_for_status_sync(
            batch_limit=batch_limit, enforce_age_limits=False, now=now
        )
        checked_count = len(pickings)
        if pickings:
            pickings._monta_sync_batch(allow_commit=True, commit_every=20)

        rem_slots = batch_limit - checked_count
        if rem_slots > 0:
            orders = self._monta_select_sale_orders_for_status_sync(
                batch_limit=rem_slots, enforce_age_limits=False, now=fields.Datetime.now()
            )
            checked_count += len(orders)
            if orders:
                orders._monta_sync_batch(
                    include_renewals=False,
                    allow_commit=True,
                    commit_every=20,
                )

        remaining_pickings = Picking.sudo().search_count(
            Picking._monta_base_picking_sync_domain()
            + _build_non_terminal_and_age_domain(now, enforce_age_limits=False)
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Monta Parcel Status Clean-Up"),
                "message": _(
                    "Checked %(checked)d parcel(s) in this batch. Remaining non-terminal deliveries: %(rem)d.",
                    checked=checked_count,
                    rem=remaining_pickings,
                ),
                "type": "success",
                "sticky": False,
            },
        }

    # ------------------------------------------------------------------
    # Sale Order Batch Sync
    # ------------------------------------------------------------------
    def _monta_stamp_so_check_time(self, now, base_pickings=None):
        self.ensure_one()
        try:
            self.with_context(skip_monta_write_hook=True).write({"monta_last_status_check": now})
            if base_pickings:
                base_pickings.write({"monta_last_status_check": now})
        except Exception:
            _logger.exception("[Monta] Failed to stamp monta_last_status_check on SO %s", self.name)

    def _monta_sync_batch(self, include_renewals=False, allow_commit=False, commit_every=20):
        Snapshot = self.env["monta.order.status"].sudo()
        Log = self.env["monta.sale.log"].sudo()
        resolver_by_company = {}
        processed = 0

        for so in self:
            now = fields.Datetime.now()
            base_pickings = so.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing"
                and not p.monta_bun_import
                and (p.monta_pushed or p.monta_webshop_order_id)
                and (p.monta_webshop_order_id == so.name or not p.monta_webshop_order_id)
            )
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
                    _logger.error(
                        "[Monta] Resolver init failed for company %s (%s): %s",
                        company.display_name, company.id, exc,
                    )
                    Log.log_event(
                        name=f"Status Sync Config Error [{so.name}]",
                        payload={"order": so.name, "error": str(exc)},
                        level="error",
                        sale_order=so,
                        category="status_sync",
                    )
                    so._monta_stamp_so_check_time(now, base_pickings=base_pickings)
                    processed += 1
                    self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                    continue

            try:
                status, meta = resolver.resolve(ref)
            except MontaResolverHttpError as http_exc:
                # Timeout / HTTP 5xx / 429 is NOT "not found": keep old status, set check date, log error.
                _logger.error("[Monta] %s (%s) -> API error during status check: %s", so.name, ref, http_exc)
                Log.log_event(
                    name=f"Status Sync API Error [{ref}]",
                    payload={"order": so.name, "ref": ref, "status_code": http_exc.status_code, "error": str(http_exc)},
                    level="error",
                    sale_order=so,
                    category="status_sync",
                )
                so._monta_stamp_so_check_time(now, base_pickings=base_pickings)
                processed += 1
                self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue
            except Exception as exc:
                _logger.exception("[Monta] %s (%s) -> resolve() failed: %s", so.name, ref, exc)
                Log.log_event(
                    name=f"Status Sync Exception [{ref}]",
                    payload={"order": so.name, "ref": ref, "error": str(exc)},
                    level="error",
                    sale_order=so,
                    category="status_sync",
                )
                so._monta_stamp_so_check_time(now, base_pickings=base_pickings)
                processed += 1
                self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue

            meta = meta or {}
            now = fields.Datetime.now()

            # Genuine Not Found -> keep delivery open, keep old status text, stamp check time, log reason
            if not status:
                so_not_found_vals = {"monta_last_status_check": now}
                if "monta_on_monta" in so._fields:
                    so_not_found_vals["monta_on_monta"] = False
                try:
                    so.with_context(skip_monta_write_hook=True).write(so_not_found_vals)
                    if base_pickings:
                        base_pickings.write({"monta_last_status_check": now})
                    Log.log_event(
                        name=f"Order Not Found in Monta [{ref}]",
                        payload={"order": so.name, "ref": ref, "reason": meta.get("reason")},
                        level="info",
                        sale_order=so,
                        category="status_sync",
                    )
                except Exception:
                    _logger.exception("[Monta] Failed recording not-found check date for %s", so.name)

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
                so.with_context(skip_monta_write_hook=True).write(vals_so)

                if base_pickings:
                    vals_pick = {
                        "monta_status": raw_status,
                        "monta_status_group": group,
                        "monta_status_code": meta.get("status_code"),
                        "monta_track_trace": meta.get("track_trace"),
                        "monta_delivery_date": meta.get("delivery_date"),
                        "monta_last_status_check": now,
                    }
                    base_pickings.write(vals_pick)

                    if MontaStatusNormalizer.should_close_delivery(group, shipped_dt=shipped_dt):
                        for picking in base_pickings:
                            if picking.state not in ("done", "cancel"):
                                _logger.info("[Monta propagation] Closing base picking %s (group=%s, shipped_dt=%s)", picking.name, group, shipped_dt)
                                picking._monta_validate_on_shipped_confirmation(webshop_order_id=ref, meta=meta)
            except Exception as exc:
                _logger.exception("[Monta] SO status propagation to base pickings failed for %s: %s", so.name, exc)
                so._monta_stamp_so_check_time(now, base_pickings=base_pickings)

            try:
                Snapshot.upsert_for_order(
                    so,
                    monta_order_ref=meta.get("monta_order_ref") or so.name,
                    monta_raw_status=raw_status,
                    order_status=status,
                    delivery_message=meta.get("delivery_message"),
                    track_trace_url=meta.get("track_trace"),
                    delivery_date=meta.get("delivery_date"),
                    status_raw=meta.get("status_raw"),
                    last_sync=now,
                )
            except Exception as exc:
                _logger.exception("[Monta] Snapshot upsert failed for %s: %s", so.name, exc)

            # Manual single-SO sync ONLY: check non-terminal renewals via their own independent Picking sync
            # (Zero fallback to SO status/meta; cron never enters this branch).
            if include_renewals:
                renewal_pickings = so.picking_ids.filtered(
                    lambda p: p.picking_type_code == "outgoing"
                    and not p.monta_bun_import
                    and p.monta_pushed
                    and p.monta_webshop_order_id
                    and p.monta_webshop_order_id != so.name
                    and (not p.monta_status_group or p.monta_status_group not in MontaStatusNormalizer.TERMINAL_GROUPS)
                )
                if renewal_pickings:
                    renewal_pickings._monta_sync_batch(allow_commit=False)

            processed += 1
            self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)

        self._monta_maybe_commit(allow_commit, processed, commit_every=commit_every, force=True)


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
        """
        Select up to batch_limit outgoing Monta pickings:
          - At most 120 of 200 slots for open pickings (state != 'done'),
            and 80 of 200 for closed ('done') pickings awaiting final T&T status,
            with unused slots spilling over to the other group.
          - Within each group: never-checked first, then oldest check date.
        """
        now = now or fields.Datetime.now()
        common_domain = self._monta_base_picking_sync_domain() + _build_non_terminal_and_age_domain(
            now, enforce_age_limits=enforce_age_limits
        )
        open_domain = common_domain + [("state", "!=", "done")]
        closed_domain = common_domain + [("state", "=", "done")]

        open_pool = _search_priority_bucket(self, open_domain, batch_limit)
        closed_pool = _search_priority_bucket(self, closed_domain, batch_limit)
        return _split_open_and_other_pools(open_pool, closed_pool, batch_limit)

    def action_monta_sync_status(self):
        _logger.info("[Monta] Manual sync for %d pickings", len(self))
        self._monta_sync_batch(allow_commit=False)
        return True

    @api.model
    def cron_monta_sync_status(self, batch_limit=200):
        self.env["sale.order"]._monta_backfill_status_groups()
        pickings = self._monta_select_pickings_for_status_sync(
            batch_limit=batch_limit, enforce_age_limits=True, now=fields.Datetime.now()
        )
        _logger.info("[Monta] Picking Cron sync starting for %d pickings", len(pickings))
        pickings._monta_sync_batch(allow_commit=True, commit_every=20)
        _logger.info("[Monta] Picking Cron sync finished")
        return True

    def _monta_stamp_picking_check_time(self, now):
        self.ensure_one()
        try:
            self.write({"monta_last_status_check": now})
        except Exception:
            _logger.exception("[Monta] Failed to stamp monta_last_status_check on picking %s", self.name)

    def _monta_sync_batch(self, allow_commit=False, commit_every=20):
        Snapshot = self.env["monta.order.status"].sudo()
        Log = self.env["monta.sale.log"].sudo()
        SaleOrderModel = self.env["sale.order"]
        resolver_by_company = {}
        processed = 0

        for picking in self:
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
                    _logger.error("[Monta] Resolver init failed for company %s: %s", company.display_name, exc)
                    Log.log_event(
                        name=f"Picking Status Sync Config Error [{picking.name}]",
                        payload={"picking": picking.name, "ref": ref, "error": str(exc)},
                        level="error",
                        sale_order=picking.sale_id,
                        picking=picking,
                        category="status_sync",
                    )
                    picking._monta_stamp_picking_check_time(now)
                    processed += 1
                    SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                    continue

            try:
                status, meta = resolver.resolve(ref)
            except MontaResolverHttpError as http_exc:
                # Timeout / HTTP 5xx / 429 is NOT "not found": keep old status, set check date, log error.
                _logger.error("[Monta] Picking %s (%s) -> API error during status check: %s", picking.name, ref, http_exc)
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
                picking._monta_stamp_picking_check_time(now)
                processed += 1
                SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue
            except Exception as exc:
                _logger.exception("[Monta] Picking %s (%s) -> resolve() failed: %s", picking.name, ref, exc)
                Log.log_event(
                    name=f"Picking Status Sync Exception [{ref}]",
                    payload={"picking": picking.name, "ref": ref, "error": str(exc)},
                    level="error",
                    sale_order=picking.sale_id,
                    picking=picking,
                    category="status_sync",
                )
                picking._monta_stamp_picking_check_time(now)
                processed += 1
                SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)
                continue

            meta = meta or {}
            now = fields.Datetime.now()

            # Genuine Not Found -> keep delivery open, keep old status text, stamp check time, log reason
            if not status:
                picking._monta_stamp_picking_check_time(now)
                Log.log_event(
                    name=f"Picking Order Not Found in Monta [{ref}]",
                    payload={"picking": picking.name, "ref": ref, "reason": meta.get("reason")},
                    level="info",
                    sale_order=picking.sale_id,
                    picking=picking,
                    category="status_sync",
                )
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
            }
            try:
                picking.write(vals)

                # Mirror ONLY to parent SO if this is the BASE delivery (never for renewals!)
                is_base_picking = (
                    picking.sale_id
                    and "-pick" not in (picking.monta_webshop_order_id or "").lower()
                    and (picking.monta_webshop_order_id == picking.sale_id.name or not picking.monta_webshop_order_id)
                )
                if picking.sale_id and is_base_picking:
                    vals_so = {
                        "monta_status": raw_status,
                        "monta_status_group": group,
                        "monta_status_code": meta.get("status_code"),
                        "monta_track_trace": meta.get("track_trace"),
                        "monta_last_sync": now,
                        "monta_last_status_check": now,
                    }
                    if "monta_delivery_date" in picking.sale_id._fields:
                        vals_so["monta_delivery_date"] = meta.get("delivery_date")
                    if "monta_delivery_message" in picking.sale_id._fields:
                        vals_so["monta_delivery_message"] = meta.get("delivery_message")
                    picking.sale_id.with_context(skip_monta_write_hook=True).write(vals_so)

                # Close delivery when shipped_dt is set OR group is in warehouse-left groups
                if MontaStatusNormalizer.should_close_delivery(group, shipped_dt=shipped_dt) and picking.state not in ("done", "cancel"):
                    _logger.info("[Monta] Closing picking %s (group=%s, shipped_dt=%s)", picking.name, group, shipped_dt)
                    picking._monta_validate_on_shipped_confirmation(webshop_order_id=ref, meta=meta)
            except Exception as exc:
                _logger.exception("[Monta] Picking %s (%s) -> write/validate failed: %s", picking.name, ref, exc)
                picking._monta_stamp_picking_check_time(now)

            try:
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
            except Exception as exc:
                _logger.exception("[Monta] Snapshot upsert failed for picking %s: %s", picking.name, exc)

            processed += 1
            SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every)

        SaleOrderModel._monta_maybe_commit(allow_commit, processed, commit_every=commit_every, force=True)
