# -*- coding: utf-8 -*-
import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

from odoo import SUPERUSER_ID, api, fields, models, tools, _

_logger = logging.getLogger(__name__)

_EXTRA_SUFFIX_RE = re.compile(r"-EXTRA(\d+)$", re.IGNORECASE)
_COPY_EXTRA_HINT = "Mark this as an extra delivery to send it again."
_DAILY_UNSHIPPED_ACTIVITY_SUMMARY = "Monta: Sent deliveries not shipped after 2 business days"
_CANCEL_NOT_VERIFIED_MARKERS = (
    "not yet verified",
    "not verified",
    "nog niet geverifieerd",
)
_CANCEL_ALREADY_CANCELLED_MARKERS = (
    "already cancelled",
    "already canceled",
    "reeds geannuleerd",
    "al geannuleerd",
)


def _monta_lock_key_int64(tag, value):
    raw = f"{tag}:{value}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big", signed=True)


class StockPicking(models.Model):
    _inherit = "stock.picking"

    monta_pushed = fields.Boolean(string="Pushed to Monta", default=False, copy=False)
    monta_webshop_order_id = fields.Char(string="Monta Webshop Order ID", copy=False, index=True)
    monta_last_push = fields.Datetime(string="Monta Last Push", copy=False, index=True)
    monta_cancel_state = fields.Selection(
        selection=[
            ("none", "Not Cancelled"),
            ("pending", "Waiting for Cancel in Monta"),
            ("cancelled", "Cancelled in Monta"),
            ("refused", "Cancel Refused by Monta"),
        ],
        string="Monta Cancel State",
        default="none",
        copy=False,
        index=True,
    )
    monta_cancel_error = fields.Text(
        string="Monta Cancel Error",
        copy=False,
    )
    monta_cancel_requested_at = fields.Datetime(
        string="Monta Cancel Requested At",
        copy=False,
    )
    monta_last_stock_alert_date = fields.Date(
        string="Last Monta Low-Stock Alert Date",
        copy=False,
    )
    monta_renewal_invoice_id = fields.Many2one(
        comodel_name="account.move",
        string="Monta Renewal Invoice",
        copy=False,
        index=True,
        ondelete="set null",
    )
    monta_renewal_period_start = fields.Date(
        string="Monta Renewal Period Start",
        copy=False,
        index=True,
    )
    monta_is_extra_delivery = fields.Boolean(
        string="Extra Monta Delivery (-EXTRA)",
        default=False,
        copy=False,
        help="Check this to send an additional manual delivery with a unique -EXTRA number.",
    )
    monta_mollie_payment_id = fields.Char(
        string="Mollie Payment ID",
        copy=False,
        index=True,
        help="Mollie payment ID (or checkout transaction reference) that authorized this delivery.",
    )
    monta_push_state = fields.Selection(
        selection=[
            ("none", "Not Queued"),
            ("pending", "Pending Push"),
            ("sent", "Sent"),
            ("error", "Error"),
        ],
        string="Monta Push State",
        default="none",
        copy=False,
        index=True,
    )
    monta_push_queued_at = fields.Datetime(
        string="Monta Push Queued At",
        copy=False,
        index=True,
    )
    monta_push_error = fields.Text(
        string="Monta Push Error",
        copy=False,
    )
    monta_push_attempts = fields.Integer(
        string="Monta Pending Push Attempts",
        default=0,
        copy=False,
    )
    monta_push_next_retry_at = fields.Datetime(
        string="Monta Next Pending Retry At",
        copy=False,
        index=True,
    )
    monta_push_last_error_kind = fields.Char(
        string="Monta Last Pending Error Kind",
        copy=False,
    )
    monta_bun_import = fields.Boolean(
        string="Imported from Monta (BUN/Portal)",
        default=False,
        copy=False,
        index=True,
    )
    monta_eorder_guid = fields.Char(string="Monta Eorder GUID", copy=False, index=True)
    monta_eorder_id = fields.Integer(string="Monta Eorder ID", copy=False, index=True)

    monta_status = fields.Char(string="Monta Status", copy=False, index=True)
    monta_status_code = fields.Char(string="Monta Status Code", copy=False)
    monta_track_trace = fields.Char(string="Monta Track & Trace", copy=False)
    monta_delivery_date = fields.Date(string="Monta Delivery Date", copy=False)
    monta_shipped_at = fields.Datetime(
        string="Monta Shipped Timestamp",
        copy=False,
        index=True,
        help="Exact timestamp when Monta reported this order as Shipped.",
    )
    monta_confirm_error = fields.Text(
        string="Last Monta Confirmation Error",
        copy=False,
    )
    monta_over_delivery = fields.Boolean(
        string="Monta Over-Delivery Flagged",
        default=False,
        copy=False,
        index=True,
    )
    monta_unforecasted_inbound = fields.Boolean(
        string="Unforecasted Monta Inbound",
        default=False,
        copy=False,
        index=True,
    )
    is_monta_managed_receipt = fields.Boolean(
        string="Is Monta/IN Managed Receipt",
        compute="_compute_monta_receipt_flags",
    )
    monta_days_overdue = fields.Integer(
        string="Days Past Scheduled Date",
        compute="_compute_monta_receipt_flags",
    )
    monta_hours_open_since_shipped = fields.Float(
        string="Hours Open Since Monta Shipped",
        compute="_compute_monta_receipt_flags",
        digits=(10, 1),
    )

    def _compute_monta_receipt_flags(self):
        cfg = self.env["monta.config"].sudo().get_singleton()
        monta_loc = cfg.bun_location_id if cfg else self.env["stock.location"]
        monta_in_type = cfg.inbound_picking_type_id if cfg else self.env["stock.picking.type"]
        now = fields.Datetime.now()

        monta_loc_ids = set()
        if monta_loc:
            monta_loc_ids = set(
                self.env["stock.location"].sudo().search([("id", "child_of", monta_loc.id)]).ids
            )

        for p in self:
            is_managed = False
            if p.picking_type_code == "incoming":
                if monta_in_type and p.picking_type_id.id == monta_in_type.id:
                    is_managed = True
                elif monta_loc_ids and p.location_dest_id.id in monta_loc_ids:
                    is_managed = True
                elif p.picking_type_id and "monta" in (p.picking_type_id.warehouse_id.name or "").lower():
                    is_managed = True
            p.is_monta_managed_receipt = is_managed

            if p.scheduled_date and p.state not in ("done", "cancel") and p.scheduled_date < now:
                p.monta_days_overdue = max(0, (now - p.scheduled_date).days)
            else:
                p.monta_days_overdue = 0

            if p.state not in ("done", "cancel") and p.monta_shipped_at and p.monta_shipped_at < now:
                p.monta_hours_open_since_shipped = round((now - p.monta_shipped_at).total_seconds() / 3600.0, 1)
            elif p.state not in ("done", "cancel") and "shipped" in (p.monta_status or "").lower() and p.write_date and p.write_date < now:
                p.monta_hours_open_since_shipped = round((now - p.write_date).total_seconds() / 3600.0, 1)
            else:
                p.monta_hours_open_since_shipped = 0.0

    def button_validate(self):
        if not self.env.context.get("monta_automated_inbound") and not self.env.is_superuser():
            cfg = self.env["monta.config"].sudo().get_singleton()
            if cfg and cfg.inbound_restrict_manual_edit:
                managed_in = self.filtered(lambda p: p.is_monta_managed_receipt)
                if managed_in:
                    from odoo.exceptions import UserError
                    if not self.env.user.has_group(
                        "Monta-Odoo-Integration.group_monta_manual_receipt_override"
                    ):
                        raise UserError(
                            _(
                                "Monta/IN receipt '%s' is validated automatically when Monta reports received inbounds. "
                                "Manual validation requires the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                            )
                            % ", ".join(managed_in.mapped("name"))
                        )
                    self.env["monta.sale.log"].sudo().log_event(
                        name=f"Manual Override Validation on Monta/IN Receipt ({', '.join(managed_in.mapped('name'))})",
                        payload={"user": self.env.user.login, "pickings": managed_in.mapped("name")},
                        level="info",
                        picking=managed_in[:1],
                        category="manual_receipt_override",
                    )
        return super(StockPicking, self).button_validate()

    @api.model
    def action_open_stale_monta_in_receipts(self):
        """Open list of Monta/IN incoming receipts still open >14 days past scheduled_date."""
        from datetime import timedelta
        cfg = self.env["monta.config"].sudo().get_singleton()
        cutoff = fields.Datetime.now() - timedelta(days=14)
        domain = [
            ("picking_type_code", "=", "incoming"),
            ("state", "not in", ("done", "cancel")),
            ("scheduled_date", "!=", False),
            ("scheduled_date", "<", cutoff),
        ]
        or_clauses = []
        if cfg and cfg.inbound_picking_type_id:
            or_clauses.append(("picking_type_id", "=", cfg.inbound_picking_type_id.id))
        if cfg and cfg.bun_location_id:
            or_clauses.append(("location_dest_id", "child_of", cfg.bun_location_id.id))
        or_clauses.append(("picking_type_id.warehouse_id.name", "ilike", "monta"))

        if len(or_clauses) == 2:
            domain.extend(["|"] + or_clauses)
        elif len(or_clauses) == 3:
            domain.extend(["|", "|"] + or_clauses)
        else:
            domain.extend(or_clauses)

        view = self.env.ref("Monta-Odoo-Integration.view_monta_stale_receipts_list", raise_if_not_found=False)
        return {
            "type": "ir.actions.act_window",
            "name": _("Stale Open Monta/IN Receipts (>14 Days)"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": domain,
            "target": "current",
        }

    @api.model
    def action_open_shipped_open_24h_pickings(self):
        """Open list of outgoing Odoo pickings reported as Shipped in Monta but still open >24 hours."""
        from datetime import timedelta
        cutoff = fields.Datetime.now() - timedelta(hours=24)
        domain = [
            ("picking_type_code", "=", "outgoing"),
            ("state", "not in", ("done", "cancel")),
            "|",
            "&",
            ("monta_shipped_at", "!=", False),
            ("monta_shipped_at", "<=", cutoff),
            "&",
            ("monta_shipped_at", "=", False),
            "&",
            "|",
            ("monta_status", "ilike", "shipped"),
            ("monta_status", "ilike", "delivered"),
            ("write_date", "<=", cutoff),
        ]
        view = self.env.ref("Monta-Odoo-Integration.view_monta_shipped_open_24h_list", raise_if_not_found=False)
        return {
            "type": "ir.actions.act_window",
            "name": _("Shipped in Monta — Still Open in Odoo (>24h)"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": domain,
            "target": "current",
        }

    @api.model
    def _monta_get_warehouse_tz(self, cfg=None):
        tz_name = ((cfg.warehouse_tz if cfg else None) or "Europe/Amsterdam").strip() or "Europe/Amsterdam"
        if ZoneInfo is not None:
            try:
                return ZoneInfo(tz_name)
            except Exception:
                pass
        try:
            import pytz
            return pytz.timezone(tz_name)
        except Exception:
            return timezone.utc

    @api.model
    def _monta_today_in_warehouse_tz(self, cfg=None, now=None):
        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)
        tz = self._monta_get_warehouse_tz(cfg=cfg)
        utc_dt = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        return utc_dt.astimezone(tz).date()

    @api.model
    def _monta_subtract_business_days(self, now, business_days=2, cfg=None):
        """
        Subtract ``business_days`` Mon–Fri working days from UTC-naive ``now`` in the
        warehouse timezone (Europe/Amsterdam) and return a UTC-naive datetime.
        Weekends (Sat/Sun) do not count as working days: a timestamp falling on
        Saturday or Sunday is clamped to Saturday 00:00 (end of Friday) before stepping back.
        """
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)
        tz = self._monta_get_warehouse_tz(cfg=cfg)
        utc_dt = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        local_dt = utc_dt.astimezone(tz)

        # If currently on Saturday (5) or Sunday (6), clamp to end of Friday (Saturday 00:00)
        if local_dt.weekday() == 5:
            local_dt = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        elif local_dt.weekday() == 6:
            local_dt = (local_dt - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

        remaining = max(0, int(business_days or 0))
        while remaining > 0:
            local_dt -= timedelta(days=1)
            if local_dt.weekday() < 5:
                remaining -= 1

        return local_dt.astimezone(timezone.utc).replace(tzinfo=None)

    @api.model
    def _monta_unshipped_2d_base_domain(self, now=None, use_alert_baseline=False):
        """
        Shared base domain for deliveries sent to Monta (monta_pushed=True, including 'done'
        deliveries) with no shipped/cancelled Monta status group after 2 business days from
        monta_last_push (last 30 days; alert baseline applied only when use_alert_baseline=True).
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)

        cutoff_2bd = self._monta_subtract_business_days(now, business_days=2, cfg=cfg)
        floor_dt = now - timedelta(days=30)
        if use_alert_baseline and cfg and cfg.unshipped_alert_since:
            baseline = cfg.unshipped_alert_since
            if isinstance(baseline, str):
                baseline = fields.Datetime.from_string(baseline)
            if baseline > floor_dt:
                floor_dt = baseline

        return [
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("state", "!=", "cancel"),
            ("monta_pushed", "=", True),
            ("monta_last_push", "!=", False),
            ("monta_last_push", "<=", cutoff_2bd),
            ("monta_last_push", ">=", floor_dt),
            "|",
            ("monta_status_group", "=", False),
            ("monta_status_group", "not in", ["in_transit", "pickup_ready", "delivered", "returned", "cancelled"]),
        ]

    @api.model
    def _monta_unshipped_2d_domain(self, now=None, use_alert_baseline=False, checked_only=True):
        """
        Domain for deliveries sent to Monta with no shipped/cancelled status group
        after 2 business days from monta_last_push.
        By default (checked_only=True), requires monta_last_status_check != False so
        never-checked records do not inflate the list or alert count.
        """
        domain = self._monta_unshipped_2d_base_domain(now=now, use_alert_baseline=use_alert_baseline)
        if checked_only:
            domain.append(("monta_last_status_check", "!=", False))
        return domain

    @api.model
    def _monta_unshipped_2d_unchecked_domain(self, now=None, use_alert_baseline=False):
        """Domain for deliveries sent >2 business days ago whose status was never checked."""
        return self._monta_unshipped_2d_base_domain(
            now=now, use_alert_baseline=use_alert_baseline
        ) + [("monta_last_status_check", "=", False)]

    @api.model
    def action_open_unshipped_2d_pickings(self):
        """
        Open list of deliveries sent to Monta but not shipped after 2 business days (last 30 days).
        Default search filter shows only deliveries with monta_last_status_check filled;
        a separate 'Status Never Checked' filter is available for unchecked records.
        """
        domain = self._monta_unshipped_2d_domain(use_alert_baseline=False, checked_only=False)
        view = self.env.ref("Monta-Odoo-Integration.view_monta_unshipped_2d_list", raise_if_not_found=False)
        search_view = self.env.ref("Monta-Odoo-Integration.view_monta_unshipped_2d_search", raise_if_not_found=False)
        action = {
            "type": "ir.actions.act_window",
            "name": _("Sent to Monta, Not Shipped After 2 Days"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": domain,
            "context": {"search_default_status_checked": 1},
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action

    @api.model
    def _cron_monta_alert_unshipped_2d(self, now=None):
        """
        Daily internal alert for deliveries sent to Monta that have not shipped after
        2 business days.
        - Uses cfg.unshipped_alert_since baseline so old deliveries never flood the first alert.
        - Counts ONLY checked deliveries (monta_last_status_check != False), plus one line
          reporting how many deliveries after the baseline were never checked.
        - Internal users only (never portal/customer users), NO emails added.
        - Creates ONE Odoo To-Do activity per internal user (updates yesterday's open
          activity instead of creating a second one).
        - Runs at most once per warehouse day.
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled:
            return 0

        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)
        today = self._monta_today_in_warehouse_tz(cfg=cfg, now=now)

        if cfg.unshipped_last_alert_date and cfg.unshipped_last_alert_date == today:
            return 0

        if not self._monta_try_advisory_xact_lock("monta_unshipped_daily_alert", today.isoformat()):
            return 0

        # Initialize baseline on very first run so historical open/done deliveries do not flood
        if not cfg.unshipped_alert_since:
            cfg.sudo().write({
                "unshipped_alert_since": now,
                "unshipped_last_alert_date": today,
            })
            return 0

        pickings = self.sudo().search(
            self._monta_unshipped_2d_domain(now=now, use_alert_baseline=True, checked_only=True),
            order="monta_last_push asc, id asc",
        )
        unchecked_count = self.sudo().search_count(
            self._monta_unshipped_2d_unchecked_domain(now=now, use_alert_baseline=True)
        )
        count = len(pickings)
        if count <= 0 and unchecked_count <= 0:
            return 0

        from odoo.tools import html_escape

        sample_rows = []
        for p in pickings[:20]:
            order_label = p.sale_id.name if p.sale_id else "-"
            cust_label = p.partner_id.name if p.partner_id else "-"
            sent_str = fields.Datetime.to_string(p.monta_last_push) if p.monta_last_push else "-"
            status_label = p.monta_status or "Unknown"
            sample_rows.append(
                f"<li>{html_escape(p.name)} ({html_escape(order_label)} — {html_escape(cust_label)}): "
                f"sent {html_escape(sent_str)}, status: {html_escape(status_label)}</li>"
            )
        extra_note = f"<p>… and {count - 20} more.</p>" if count > 20 else ""
        list_html = f"<ul>{''.join(sample_rows)}</ul>{extra_note}" if sample_rows else ""
        unchecked_line = (
            f"<p>{unchecked_count} deliveries sent more than 2 working days ago were never checked.</p>"
            if unchecked_count > 0
            else ""
        )
        note_html = (
            f"<p><strong>{count}</strong> delivery(ies) sent to Monta have not shipped after 2 business days "
            f"(checked {html_escape(today.isoformat())}).</p>"
            f"{unchecked_line}"
            f"<p>Open <em>Monta → Not Shipped (&gt;2 Days)</em> to review them.</p>"
            f"{list_html}"
        )

        internal_users = cfg._monta_internal_alert_users()
        Activity = self.env["mail.activity"].sudo()
        for user in internal_users:
            partner = getattr(user, "partner_id", False)
            if not partner:
                continue
            try:
                with self.env.cr.savepoint():
                    existing = Activity.search([
                        ("res_model", "=", "res.partner"),
                        ("res_id", "=", partner.id),
                        ("user_id", "=", user.id),
                        ("summary", "=", _DAILY_UNSHIPPED_ACTIVITY_SUMMARY),
                    ], limit=1)
                    if existing:
                        existing.write({
                            "note": note_html,
                            "date_deadline": today,
                        })
                    elif hasattr(partner, "activity_schedule"):
                        partner.sudo().activity_schedule(
                            "mail.mail_activity_data_todo",
                            user_id=user.id,
                            summary=_DAILY_UNSHIPPED_ACTIVITY_SUMMARY,
                            date_deadline=today,
                            note=note_html,
                        )
            except Exception:
                _logger.exception("[Monta] Failed scheduling daily unshipped activity for user %s", user.id)

        cfg.sudo().write({"unshipped_last_alert_date": today})
        if "monta.sale.log" in self.env:
            try:
                self.env["monta.sale.log"].sudo().log_event(
                    name=f"Daily Unshipped (>2 Business Days) Alert: {count} checked, {unchecked_count} never checked",
                    payload={
                        "date": today.isoformat(),
                        "count": count,
                        "unchecked_count": unchecked_count,
                        "sample_pickings": pickings[:20].mapped("name"),
                        "notified_internal_users": internal_users.mapped("login") if internal_users else [],
                    },
                    level="info",
                    category="unshipped_2d_alert",
                )
            except Exception:
                pass
        return count

    def _monta_log_not_sent_reason(self, reason):
        """Helper to post plain text chatter logs on picking and Sales Order when skipped/blocked."""
        self.ensure_one()
        reasons_bucket = self.env.context.get("_monta_ineligible_reasons")
        if isinstance(reasons_bucket, list):
            reasons_bucket.append(reason)
        if self.env.context.get("monta_collect_ineligible_reason"):
            return
        msg = f"⚠️ Monta Integration: Subscription delivery {self.name} is not sent to Monta due to: {reason}"
        self.message_post(body=msg)
        if self.sale_id:
            self.sale_id.message_post(body=msg)

    def _is_monta_push_eligible(self):
        """Check if this picking should be pushed to Monta."""
        self.ensure_one()
        if self.env.context.get("monta_skip_push"):
            return False
        if self.monta_bun_import or (self.sale_id and self.sale_id.monta_bun_import):
            _logger.info("[Monta Eligible] %s: Monta-imported (BUN/Portal) order -- never push back to Monta.", self.name)
            return False
        if self.picking_type_code != 'outgoing':
            _logger.debug("[Monta Eligible] %s: NOT outgoing -- skip.", self.name)
            return False
        if self.state in ('cancel', 'done'):
            _logger.debug("[Monta Eligible] %s: state=%s -- skip.", self.name, self.state)
            return False
        if self.monta_cancel_state in ('pending', 'cancelled'):
            _logger.info("[Monta Eligible] %s: cancel state=%s -- never push.", self.name, self.monta_cancel_state)
            return False
        if not self.sale_id:
            _logger.debug("[Monta Eligible] %s: no sale_id -- skip.", self.name)
            return False
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        if not cfg:
            _logger.info("[Monta Eligible] %s: no Monta config for company %s -- skip.", self.name, self.company_id.name)
            return False
        if cfg.bun_picking_type_id and self.picking_type_id.id == cfg.bun_picking_type_id.id:
            _logger.info("[Monta Eligible] %s: uses BUN picking type -- never push back to Monta.", self.name)
            return False
        if self.sale_id.name and self.sale_id.name.startswith("BC"):
            _logger.debug("[Monta Eligible] %s: BC order -- skip.", self.name)
            return False

        # Block native/regular deliveries of subscription Sales Orders from being sent to Monta.
        # Subscription orders must ONLY send invoice-driven deliveries (origin contains 'Subscription Renewal'),
        # unless staff explicitly marked this picking as an extra manual delivery (when Step 2 switch is ON).
        _sf = self.sale_id._fields
        _allow_manual_extra = bool(cfg.use_fixed_renewal_order_id and self.monta_is_extra_delivery)
        _is_sub_so = (
            'Subscription Renewal' in (self.origin or '')
            or ('subscription_state' in _sf and getattr(self.sale_id, 'subscription_state', '') in ('2_renewal', '3_progress', '4_paused'))
            or ('is_subscription' in _sf and self.sale_id.is_subscription)
            or ('plan_id' in _sf and bool(self.sale_id.plan_id))
        )
        if _is_sub_so and not _allow_manual_extra:
            # Strict state check: Subscription state must be strictly '3_progress' (In Progress)
            # to allow pushing, unless this is a newly created delivery explicitly authorized by context.
            if 'subscription_state' in _sf:
                sub_state = getattr(self.sale_id, 'subscription_state', '')
                if sub_state != '3_progress' and not self.env.context.get('monta_create_delivery'):
                    _logger.info(
                        "[Monta Safety Guard Log] Blocked picking %s for SO %s — "
                        "subscription state is %s, not strictly '3_progress' (In Progress).",
                        self.name, self.sale_id.name, sub_state,
                    )
                    self._monta_log_not_sent_reason(f"Subscription state is {sub_state}, not strictly '3_progress' (In Progress).")
                    return False

            _is_renewal_picking = 'Subscription Renewal' in (self.origin or '')
            if not _is_renewal_picking:
                _logger.info(
                    "[Monta] SO %s: Blocking native delivery %s — "
                    "subscriptions only push invoice-driven deliveries.",
                    self.sale_id.name, self.name,
                )
                self._monta_log_not_sent_reason("Subscriptions only push invoice-driven deliveries (blocking Odoo's native delivery).")
                return False
            
            # --- Safety feature: Block existing waiting/ready pickings ---
            # Do not allow sending renewals that are in 'confirmed' (Waiting) or 'assigned' (Ready) state
            # unless explicitly authorized by context (such as creation or manual sync).
            if self.state in ('confirmed', 'assigned') and not self.env.context.get('monta_create_delivery'):
                _logger.info(
                    "[Monta Safety Guard Log] Blocked existing subscription renewal picking %s in state %s for SO %s — "
                    "already in waiting/ready state and not explicitly forced.",
                    self.name, self.state, self.sale_id.name,
                )
                self._monta_log_not_sent_reason(f"Delivery is in state {self.state} and not explicitly authorized for creation/sync.")
                return False

            # --- Safety feature: Only push the absolute newest renewal picking ---
            # Bypassed when monta_create_delivery=True (explicit creation — we know exactly which picking to push).
            if not self.env.context.get('monta_create_delivery'):
                all_renewals = self.sale_id.picking_ids.filtered(
                    lambda p: p.picking_type_code == "outgoing"
                    and p.state not in ("cancel", "done")
                    and 'Subscription Renewal' in (p.origin or '')
                )
                if all_renewals:
                    latest_renewal = all_renewals.sorted(
                        key=lambda p: (p.create_date or fields.Datetime.now(), p.id),
                        reverse=True
                    )[0]
                    if self.id != latest_renewal.id:
                        _logger.info(
                            "[Monta Safety Guard Log] Blocked older renewal picking %s for SO %s — "
                            "only the absolute most recent subscription delivery (%s) can be pushed.",
                            self.name, self.sale_id.name, latest_renewal.name,
                        )
                        self._monta_log_not_sent_reason(f"Only the absolute most recent subscription delivery ({latest_renewal.name}) can be pushed.")
                        return False
                    else:
                        _logger.info(
                            "[Monta Safety Guard Log] Allowed newest renewal picking %s for SO %s.",
                            self.name, self.sale_id.name
                        )

        # Route Filter (Delivery Product Route)
        if cfg.enable_route_filter:
            # --- Subscription bypass ---
            # Detect if this picking belongs to a subscription SO
            _f = self.sale_id._fields
            _is_sub = (
                'Subscription Renewal' in (self.origin or '')
                or ('is_subscription' in _f and self.sale_id.is_subscription)
                or ('plan_id' in _f and bool(self.sale_id.plan_id))
                or ('subscription_state' in _f and getattr(self.sale_id, 'subscription_state', '') in (
                    '2_renewal', '3_progress', '4_paused'
                ))
            )
            if _is_sub and cfg.route_filter_skip_subscriptions:
                # Subscriptions are allowed through regardless of route configuration
                _logger.info(
                    "[Monta Route] Picking %s belongs to a subscription SO — route filter bypassed "
                    "(Route Filter: Skip Subscriptions is ON).",
                    self.name,
                )
            else:
                # If enabled but no routes are selected in config, block everything (per user request)
                if not cfg.monta_route_ids:
                    _logger.info("[Monta Skip] Picking %s skipped because Route Filter is enabled but no routes are selected in Monta Configuration.", self.name)
                    self._monta_log_not_sent_reason("Route Filter is enabled but no routes are configured in Monta settings.")
                    return False

                carrier = getattr(self.sale_id, 'carrier_id', False)
                has_matching_route = False
                debug_checked_routes = []
                
                def get_all_routes_from_obj(obj):
                    routes = set()
                    if not obj:
                        return routes
                    # 1. Standard routes
                    if hasattr(obj, 'route_ids') and obj.route_ids:
                        routes.update(obj.route_ids.ids)
                    # 2. Product Template routes
                    if hasattr(obj, 'product_tmpl_id') and obj.product_tmpl_id and hasattr(obj.product_tmpl_id, 'route_ids'):
                        routes.update(obj.product_tmpl_id.route_ids.ids)
                    # 3. Custom/Studio fields (x_route_id, x_studio_route_ids, etc.)
                    for field_name in ['x_route_id', 'x_route_ids', 'x_studio_route_id', 'x_studio_route_ids', 'x_route_ids', 'x_route_id']:
                        if hasattr(obj, field_name):
                            val = getattr(obj, field_name)
                            if val:
                                routes.update(val.ids if hasattr(val, 'ids') else [val.id])
                    return routes

                # 1. Check the Delivery Method (Carrier) and its Product
                if carrier:
                    carrier_routes = get_all_routes_from_obj(carrier)
                    if carrier.product_id:
                        carrier_routes.update(get_all_routes_from_obj(carrier.product_id))
                    
                    debug_checked_routes = list(carrier_routes)
                    if set(cfg.monta_route_ids.ids).intersection(carrier_routes):
                        has_matching_route = True

                # 2. If no match yet, check all products on the Sales Order (fallback for API/Webshop orders)
                if not has_matching_route:
                    for line in self.sale_id.order_line:
                        if line.product_id:
                            p_routes = get_all_routes_from_obj(line.product_id)
                            if set(cfg.monta_route_ids.ids).intersection(p_routes):
                                has_matching_route = True
                                break
                
                if not has_matching_route:
                    _logger.info(
                        "[Monta Skip] Picking %s skipped because no delivery/order product matches configured Monta Routes. "
                        "(Carrier: %s, Checked Routes: %s, Config Routes: %s)",
                        self.name,
                        carrier.name if carrier else 'None',
                        debug_checked_routes,
                        cfg.monta_route_ids.ids
                    )
                    self._monta_log_not_sent_reason("Route Filter is enabled but no products or delivery method matched the configured Monta Routes.")
                    return False

        _logger.info(
            "[Monta Eligible] %s (SO %s): ELIGIBLE -- will push to Monta.",
            self.name, self.sale_id.name,
        )
        return True


    def _monta_is_first_delivery(self):
        """Returns True if this is the first (successful or pending) Monta push for the related Sales Order."""
        self.ensure_one()
        if not self.sale_id:
            return False
            
        # The first delivery is simply the oldest non-cancelled outgoing picking created for this SO.
        first_picking = self.search([
            ("sale_id", "=", self.sale_id.id),
            ("picking_type_code", "=", "outgoing"),
            ("state", "!=", "cancel")
        ], order="id asc", limit=1)
        
        return first_picking and first_picking.id == self.id

    @api.model
    def _monta_extract_invoice_deferred_start_date(self, invoice):
        """
        Return the earliest filled deferred_start_date across product lines of the invoice.
        No fallbacks (never invoice_date, next_invoice_date, or today).
        """
        if not invoice:
            return False
        dates = []
        for line in invoice.invoice_line_ids:
            if not getattr(line, "product_id", False):
                continue
            if "deferred_start_date" in line._fields:
                d = line.deferred_start_date
                if d:
                    if hasattr(d, "date") and callable(d.date):
                        d = d.date()
                    dates.append(d)
        return min(dates) if dates else False

    @api.model
    def _monta_is_first_posted_invoice(self, so, invoice):
        """Return True if invoice is the first posted non-reversed customer invoice of so."""
        if not so or not invoice:
            return False
        posted = so.invoice_ids.filtered(
            lambda inv: inv.move_type == "out_invoice"
            and inv.state == "posted"
            and getattr(inv, "payment_state", "") != "reversed"
            and not (hasattr(inv, "reversal_move_ids") and inv.reversal_move_ids)
        ).sorted(key=lambda inv: (inv.create_date or datetime(1970, 1, 1), inv.id))
        return bool(posted and posted[0].id == invoice.id)

    @api.model
    def _monta_is_base_webshop_id(self, webshop_id, so):
        if not webshop_id or not so:
            return False
        w = str(webshop_id).strip().lower()
        s = str(so.name or "").strip().lower()
        if not s:
            return False
        s_dash = s.replace("/", "-")
        return w in (s, f"test {s}", s_dash, f"test {s_dash}")

    def _monta_is_renewal_picking(self):
        self.ensure_one()
        return bool(self.monta_renewal_invoice_id or "Subscription Renewal" in (self.origin or ""))

    def _monta_resolve_picking_invoice(self, so=None):
        self.ensure_one()
        if self.monta_renewal_invoice_id:
            return self.monta_renewal_invoice_id
        so = so or self.sale_id
        origin = self.origin or ""
        marker = "Subscription Renewal - "
        if so and marker in origin:
            tail = origin.split(marker, 1)[1].strip()
            if tail.endswith(")"):
                tail = tail[:-1].strip()
            if tail and tail != "Renewal":
                matches = so.invoice_ids.filtered(
                    lambda inv: inv.move_type == "out_invoice" and inv.name == tail
                )
                posted = matches.filtered(lambda inv: inv.state == "posted")
                if posted:
                    return posted[:1]
                if matches:
                    return matches[:1]
        return self.env["account.move"].browse()

    def _monta_next_extra_webshop_order_id(self, so, prefix):
        self.ensure_one()
        so_name = (so.name or "").replace("/", "-")
        base_extra = f"{prefix}{so_name}-EXTRA"
        pattern = re.compile(rf"^{re.escape(base_extra)}(\d+)$", re.IGNORECASE)
        max_num = 0

        existing_pickings = self.sudo().search([
            ("sale_id", "=", so.id),
            ("monta_webshop_order_id", "!=", False),
        ])
        for p in existing_pickings:
            m = pattern.match((p.monta_webshop_order_id or "").strip())
            if m:
                max_num = max(max_num, int(m.group(1)))

        Status = self.env["monta.order.status"].sudo()
        existing_statuses = Status.search([
            ("sale_order_id", "=", so.id),
            ("order_name", "!=", False),
        ])
        for st in existing_statuses:
            m = pattern.match((st.order_name or "").strip())
            if m:
                max_num = max(max_num, int(m.group(1)))

        return f"{base_extra}{max_num + 1}"

    def _monta_find_blocking_other_picking(self, so=None, webshop_order_id=None, invoice=None, check_all_orders=False):
        """
        Return another non-extra outgoing picking that blocks this picking from using the
        same webshop_order_id or invoice.

        Rule: block ONLY when another non-extra delivery (any state, including done/cancel)
        is OLDER (lower id) OR was already sent (monta_pushed=True).
        Never blocks the original delivery because of a newer unpushed copy.
        """
        self.ensure_one()
        so = so or self.sale_id
        wid_low = (webshop_order_id or "").strip().lower()
        inv_id = invoice.id if invoice else False
        inv_name = invoice.name if invoice else False

        domain = [
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("id", "!=", self.id),
        ]
        if not check_all_orders and so:
            domain.append(("sale_id", "=", so.id))
        elif check_all_orders and webshop_order_id:
            domain.append(("monta_webshop_order_id", "=", webshop_order_id.strip()))

        candidates = self.sudo().search(domain, order="id asc")
        for other in candidates:
            if other.monta_is_extra_delivery:
                continue
            if not (other.id < self.id or other.monta_pushed):
                continue

            if wid_low and (other.monta_webshop_order_id or "").strip().lower() == wid_low:
                return other
            if inv_id and other.monta_renewal_invoice_id and other.monta_renewal_invoice_id.id == inv_id:
                return other
            if inv_name and other.origin and f"Subscription Renewal - {inv_name}" in other.origin:
                return other

        return self.browse()

    def _monta_record_push_error(
        self,
        sale_order,
        error_msg,
        webshop_order_id=None,
        is_renewal=False,
        status_code=0,
        body=None,
        record_retry=False,
    ):
        self.ensure_one()
        self.sudo().write({
            "monta_pushed": False,
            "monta_push_state": "error",
            "monta_push_error": error_msg,
            "monta_push_attempts": 0,
            "monta_push_next_retry_at": False,
            "monta_push_last_error_kind": False,
        })
        if webshop_order_id and sale_order:
            Status = self.env["monta.order.status"].sudo()
            vals_err = {
                "status": "Error",
                "status_code": status_code,
                "source": "orders",
                "status_raw": json.dumps(body if body is not None else {"error": error_msg}, ensure_ascii=False),
                "last_sync": fields.Datetime.now(),
            }
            if is_renewal:
                Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_err)
            else:
                Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_err)

        msg = f"❌ Monta Integration: Delivery {self.name} not sent to Monta: {error_msg}"
        self.message_post(body=msg)
        if sale_order:
            sale_order.message_post(body=msg)

        if "monta.sale.log" in self.env:
            try:
                self.env["monta.sale.log"].sudo().log_event(
                    name=f"Outbound Push Error [{self.name}]",
                    payload={"picking": self.name, "webshop_order_id": webshop_order_id, "error": error_msg},
                    level="error",
                    sale_order=sale_order,
                    picking=self,
                    category="outbound_push",
                )
            except Exception:
                pass

        if record_retry and "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().record_failure(
                picking=self,
                operation_type="outbound_push",
                monta_ref=webshop_order_id or self.monta_webshop_order_id or self.name,
                error_message=error_msg,
            )

    @api.model
    def _monta_classify_pending_error_kind(self, status_code=0, is_get_verify=False):
        prefix = "get" if is_get_verify else "post"
        if status_code == 429:
            return f"{prefix}_429"
        if isinstance(status_code, int) and status_code >= 500:
            return f"{prefix}_5xx"
        if not status_code:
            return f"{prefix}_timeout"
        return f"{prefix}_{status_code}"

    def _monta_record_push_pending(
        self,
        sale_order,
        pending_msg,
        webshop_order_id=None,
        is_renewal=False,
        status_code=0,
        body=None,
        error_kind=None,
    ):
        """
        Keep delivery in 'pending' after a transient failure (timeout, network error,
        429, 5xx, or failed verification GET).
        - Back-off schedule: 5 min, 15 min, then 60 min between retries.
        - Posts a chatter note ONLY on the first transient failure or when the error
          kind changes; otherwise updates monta_push_error without spamming notes.
        - Resolves any open outbound_push monta.confirmation.retry so ONLY the
          recovery cron retries this delivery.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        kind = error_kind or self._monta_classify_pending_error_kind(status_code=status_code)
        prev_kind = (self.monta_push_last_error_kind or "").strip()
        should_post_note = (not prev_kind) or (prev_kind != kind)

        attempts = int(self.monta_push_attempts or 0) + 1
        delay_mins = 5 if attempts == 1 else (15 if attempts == 2 else 60)
        next_retry_at = now + timedelta(minutes=delay_mins)

        self.sudo().write({
            "monta_pushed": False,
            "monta_push_state": "pending",
            "monta_push_queued_at": now,
            "monta_push_error": pending_msg,
            "monta_push_attempts": attempts,
            "monta_push_next_retry_at": next_retry_at,
            "monta_push_last_error_kind": kind,
        })
        if webshop_order_id and sale_order:
            Status = self.env["monta.order.status"].sudo()
            vals_pend = {
                "status": "Not sent",
                "status_code": status_code,
                "source": "orders",
                "status_raw": json.dumps(body if body is not None else {"pending": pending_msg}, ensure_ascii=False),
                "last_sync": now,
            }
            if is_renewal:
                Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_pend)
            else:
                Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_pend)

        # Resolve any existing outbound_push retry so only the recovery cron sends it again
        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")

        if should_post_note:
            msg = f"⏳ Monta Integration: Delivery {self.name} ({webshop_order_id or 'no ref'}) stays pending and will be retried: {pending_msg}"
            self.message_post(body=msg)
            if sale_order:
                sale_order.message_post(body=msg)

    def _monta_make_webshop_order_id(self, so, invoice=None):
        self.ensure_one()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        fixed_mode = bool(cfg and cfg.use_fixed_renewal_order_id)
        so_name = (so.name or "").replace("/", "-")
        prefix = "Test " if cfg and cfg.is_staging_mode else ""
        base_webshop_id = f"{prefix}{so.name}"

        if self.monta_webshop_order_id:
            # Exception: delivery marked as extra after an error (NEVER while pending or sent)
            if (
                fixed_mode
                and self.monta_is_extra_delivery
                and not self.monta_pushed
                and self.monta_push_state == "error"
            ):
                old_wid = self.monta_webshop_order_id
                new_wid = self._monta_next_extra_webshop_order_id(so, prefix)
                self.write({"monta_webshop_order_id": new_wid})
                note = (
                    f"ℹ️ Monta Integration: Delivery {self.name} marked as extra delivery after error — "
                    f"changed Monta order number from {old_wid} to {new_wid}."
                )
                self.message_post(body=note)
                if so:
                    so.message_post(body=note)
                return new_wid
            return self.monta_webshop_order_id

        # Switch OFF: preserve legacy behaviour completely
        if not fixed_mode:
            other_picking = self.search([
                ("sale_id", "=", so.id),
                ("id", "!=", self.id),
                "|",
                ("monta_webshop_order_id", "=", base_webshop_id),
                ("monta_webshop_order_id", "=", so.name),
            ], limit=1)

            Status = self.env["monta.order.status"].sudo()
            status_sent = Status.search([
                ("order_name", "in", [base_webshop_id, so.name]),
                ("status", "in", ["Sent", "sent"]),
                ("picking_id", "!=", False),
                ("picking_id", "!=", self.id),
            ], limit=1)

            if self._monta_is_first_delivery() and not other_picking and not status_sent:
                webshop_order_id = base_webshop_id
            else:
                webshop_order_id = f"{prefix}{so_name}-PICK{self.id}"

            self.write({"monta_webshop_order_id": webshop_order_id})
            return webshop_order_id

        # Switch ON: explicit manual extra delivery gets -EXTRA<n>
        if self.monta_is_extra_delivery:
            webshop_order_id = self._monta_next_extra_webshop_order_id(so, prefix)
            self.write({"monta_webshop_order_id": webshop_order_id})
            return webshop_order_id

        invoice = invoice or self._monta_resolve_picking_invoice(so)
        is_renewal_pick = self._monta_is_renewal_picking()

        other_picking = self.search([
            ("sale_id", "=", so.id),
            ("id", "!=", self.id),
            "|",
            ("monta_webshop_order_id", "=", base_webshop_id),
            ("monta_webshop_order_id", "=", so.name),
        ], limit=1)

        Status = self.env["monta.order.status"].sudo()
        status_sent = Status.search([
            ("order_name", "in", [base_webshop_id, so.name]),
            ("status", "in", ["Sent", "sent"]),
            ("picking_id", "!=", False),
            ("picking_id", "!=", self.id),
        ], limit=1)

        can_use_base = self._monta_is_first_delivery() and not other_picking and not status_sent
        if is_renewal_pick or invoice:
            can_use_base = can_use_base and self._monta_is_first_posted_invoice(so, invoice)

        if can_use_base:
            blocking = self._monta_find_blocking_other_picking(
                so=so,
                webshop_order_id=base_webshop_id,
                invoice=invoice,
            )
            if blocking:
                self._monta_record_push_error(
                    so,
                    f"Another delivery ({blocking.name}) already covers order {base_webshop_id} / "
                    f"invoice {invoice.name if invoice else 'initial'}. {_COPY_EXTRA_HINT}",
                )
                return False

            vals = {"monta_webshop_order_id": base_webshop_id}
            if invoice and not self.monta_renewal_invoice_id:
                vals["monta_renewal_invoice_id"] = invoice.id
            period_start = self._monta_extract_invoice_deferred_start_date(invoice) if invoice else False
            if period_start and not self.monta_renewal_period_start:
                vals["monta_renewal_period_start"] = period_start
            self.write(vals)
            return base_webshop_id

        if is_renewal_pick:
            # Copy guard by invoice first (before checking date/assigning number)
            if invoice:
                blocking_inv = self._monta_find_blocking_other_picking(so=so, invoice=invoice)
                if blocking_inv:
                    self._monta_record_push_error(
                        so,
                        f"Another delivery ({blocking_inv.name}) already exists for invoice {invoice.name}. {_COPY_EXTRA_HINT}",
                    )
                    return False

            # Period start date: strictly deferred_start_date only (no fallbacks)
            period_start = self._monta_extract_invoice_deferred_start_date(invoice)
            if not period_start:
                inv_label = invoice.name if invoice else "none"
                self._monta_record_push_error(
                    so,
                    f"Missing renewal period start date (deferred_start_date) on invoice {inv_label}. "
                    f"Delivery left open and not sent.",
                )
                return False

            webshop_order_id = f"{prefix}{so_name}-{period_start.strftime('%Y%m%d')}"
            blocking_wid = self._monta_find_blocking_other_picking(
                so=so,
                webshop_order_id=webshop_order_id,
                invoice=invoice,
            )
            if blocking_wid:
                self._monta_record_push_error(
                    so,
                    f"Another delivery ({blocking_wid.name}) already uses {webshop_order_id}. {_COPY_EXTRA_HINT}",
                )
                return False

            vals = {
                "monta_webshop_order_id": webshop_order_id,
                "monta_renewal_period_start": period_start,
            }
            if invoice and not self.monta_renewal_invoice_id:
                vals["monta_renewal_invoice_id"] = invoice.id
            self.write(vals)
            return webshop_order_id

        # Backorders and other second deliveries of normal (non-subscription) orders keep -PICK<id>
        webshop_order_id = f"{prefix}{so_name}-PICK{self.id}"
        self.write({"monta_webshop_order_id": webshop_order_id})
        return webshop_order_id

    def _prepare_monta_lines(self):
        """Build Monta lines from stock moves in the picking."""
        self.ensure_one()
        components = []
        # Use move_ids for better compatibility across Odoo versions/configs
        for m in self.move_ids:
            if m.product_id and m.product_uom_qty > 0:
                components.append((m.product_id, m.product_uom_qty))
        
        if not self.sale_id:
             return []
             
        lines = self.sale_id._prepare_monta_lines_from_components(components)
        
        # Log the specific lines being sent
        product_summary = ", ".join([f"{l['Sku']} (qty {l['OrderedQuantity']})" for l in lines])
        _logger.info("[Monta Push] %s: Preparing payload with %s products: %s", self.name, len(lines), product_summary)
        
        return lines

    def _monta_prepare_payload(self, so, webshop_order_id):
        """Reuse existing sale.order payload generator but overwrite lines with picking contents."""
        self.ensure_one()
        payload = so._prepare_monta_order_payload()
        
        # Overwrite lines with what's actually in THIS picking
        payload["Lines"] = self._prepare_monta_lines()
        
        payload["WebshopOrderId"] = webshop_order_id
        payload["Reference"] = (self.name or "").strip()
        
        # Recalculate invoice amount if possible? 
        # Actually, if it's a partial shipment, we might still send the total amount?
        # Usually WMS wants the order total for the first shipment.
        # For now, keeping the SO total to avoid complexity.
        
        payload["Invoice"]["WebshopFactuurID"] = int(self.id) if self.id else 9999
        return payload

    def _monta_ensure_untracked_products(self):
        """Disables Lot/Serial tracking for all products in this picking to prevent validation blockers."""
        self.ensure_one()
        for move in self.move_ids:
            if move.product_id.tracking != 'none':
                _logger.info("[Monta] Disabling tracking for product %s to allow WMS fulfillment", move.product_id.display_name)
                move.product_id.sudo().write({'tracking': 'none'})

    def _monta_auto_validate_immediately(self):
        """Helper to quickly set quantities and validate picking."""
        self.ensure_one()
        if self.state in ("done", "cancel"):
            return
        _logger.info("[Monta] Immediately auto-validating picking %s after successful push", self.name)
        for move in self.move_ids:
            if move.state not in ("done", "cancel"):
                # Odoo 18 quantity field assignment
                move.quantity = move.product_uom_qty
        return self.with_context(skip_backorder=True, picking_label_report=False).button_validate()

    def _monta_validate_on_shipped_confirmation(self, webshop_order_id=None, meta=None):
        """
        Validate an open Monta-pushed picking once Monta confirms it is Shipped,
        using Monta's actual shipped quantities and Monta's shipped timestamp.
        Never drives stock negative silently: if stock in source location is short,
        leaves the picking open and records the confirmation error.
        """
        self.ensure_one()
        if self.state in ("done", "cancel"):
            return True

        from collections import defaultdict
        from ..services.monta_client import MontaClient
        from ..utils.sku import resolve_sku

        meta = meta or {}
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        OutboundSvc = self.env["monta.outbound.import.service"].sudo()
        Log = self.env["monta.sale.log"].sudo()

        ref = (webshop_order_id or self.monta_webshop_order_id or (self.sale_id and self.sale_id.name) or "").strip()
        order_payload = {}
        if meta.get("status_raw"):
            try:
                parsed_raw = json.loads(meta["status_raw"]) if isinstance(meta["status_raw"], str) else meta["status_raw"]
                if isinstance(parsed_raw, dict):
                    order_payload = parsed_raw.get("order") or {}
            except Exception:
                order_payload = {}
        if ref and not order_payload.get("WebshopOrderId"):
            order_payload["WebshopOrderId"] = ref

        tz_name = (cfg.warehouse_tz if cfg else "Europe/Amsterdam") or "Europe/Amsterdam"
        raw_shipped_dt = (
            meta.get("shipped_dt")
            or order_payload.get("Shipped")
            or order_payload.get("ShippedDate")
        )
        shipped_dt = OutboundSvc._parse_monta_dt_to_utc_naive(raw_shipped_dt, tz_name) or fields.Datetime.now()
        if not self.monta_shipped_at:
            self.sudo().write({"monta_shipped_at": shipped_dt})

        client = MontaClient(self.env, company=self.company_id)
        shipped_by_sku = {}
        try:
            shipped_by_sku = OutboundSvc.extract_shipped_sku_quantities(client, order_payload)
        except Exception as exc:
            _logger.warning("[Monta] Could not fetch colli/lines for %s (%s), falling back to move demand: %s", self.name, ref, exc)

        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if not active_moves:
            return True

        # Determine target shipped qty per move
        remaining_sku_pool = dict(shipped_by_sku)
        move_target_qty = {}
        for move in active_moves:
            sku, _src = resolve_sku(move.product_id, env=self.env, allow_synthetic=False)
            if shipped_by_sku and sku and sku in remaining_sku_pool:
                avail_shipped = remaining_sku_pool[sku]
                alloc = min(move.product_uom_qty, avail_shipped) if len(active_moves.filtered(lambda m: m.product_id == move.product_id)) > 1 else avail_shipped
                move_target_qty[move.id] = max(0.0, float(alloc))
                remaining_sku_pool[sku] = max(0.0, avail_shipped - alloc)
            elif shipped_by_sku and sku and sku not in shipped_by_sku:
                # Line was not shipped by Monta
                move_target_qty[move.id] = 0.0
            else:
                # Fallback when no line-level breakdown was returned
                move_target_qty[move.id] = move.product_uom_qty

        # Check available on-hand stock at picking.location_id (e.g. location 224)
        req_by_prod = defaultdict(float)
        for move in active_moves:
            q = move_target_qty.get(move.id, 0.0)
            if q > 0:
                req_by_prod[move.product_id] += q

        shortages = []
        for prod, req_q in req_by_prod.items():
            on_hand = OutboundSvc._get_on_hand_at_location(prod, self.location_id)
            if on_hand + 1e-6 < req_q:
                shortages.append(
                    f"{prod.display_name}: shipped {req_q}, on-hand at {self.location_id.display_name} is {on_hand}"
                )

        if shortages:
            err = f"Cannot auto-validate shipped picking {self.name} ({ref}) — insufficient stock: " + "; ".join(shortages)
            today_wh = self._monta_today_in_warehouse_tz(cfg=cfg)
            should_alert_today = (self.monta_last_stock_alert_date != today_wh)
            shortage_vals = {"monta_confirm_error": err}
            if should_alert_today:
                shortage_vals["monta_last_stock_alert_date"] = today_wh
            self.sudo().write(shortage_vals)
            Log.log_event(
                name=f"Shipped Picking Validation Blocked [{self.name}]",
                payload={"picking": self.name, "monta_ref": ref, "shortages": shortages},
                level="error",
                sale_order=self.sale_id,
                picking=self,
                category="shipment_confirm",
            )
            if should_alert_today and cfg:
                cfg.notify_alert(
                    subject=f"Low Stock Blocking Delivery Close: {self.name}",
                    body_text=err,
                    target_record=self,
                )
            if "monta.confirmation.retry" in self.env:
                self.env["monta.confirmation.retry"].sudo().record_failure(
                    picking=self,
                    operation_type="shipment_confirm",
                    monta_ref=ref,
                    error_message=err,
                    payload={"meta": meta},
                    skip_alert=True,
                )
            return False

        try:
            with self.env.cr.savepoint():
                self._monta_ensure_untracked_products()
                is_short_shipment = False
                for move in active_moves:
                    tgt = move_target_qty.get(move.id, move.product_uom_qty)
                    if tgt + 1e-6 < move.product_uom_qty:
                        is_short_shipment = True
                    move.sudo().quantity = tgt

                res = self.sudo().with_context(
                    skip_backorder=not is_short_shipment,
                    picking_label_report=False,
                    monta_skip_push=True,
                ).button_validate()
                # If Odoo returned a backorder confirmation wizard dict on a short shipment, process it automatically
                if isinstance(res, dict) and res.get("res_model") == "stock.backorder.confirmation":
                    wiz_id = res.get("res_id")
                    wiz = (
                        self.env["stock.backorder.confirmation"].sudo().browse(wiz_id)
                        if wiz_id
                        else self.env["stock.backorder.confirmation"].sudo().with_context(res.get("context") or {}).create({
                            "pick_ids": [(4, self.id)],
                        })
                    )
                    wiz.process()

                self.sudo().write({
                    "date_done": shipped_dt,
                    "monta_confirm_error": False,
                    "monta_last_stock_alert_date": False,
                })
                self.move_ids.filtered(lambda m: m.state == "done").sudo().write({"date": shipped_dt})
                if self.move_line_ids:
                    self.move_line_ids.filtered(lambda ml: ml.state == "done").sudo().write({"date": shipped_dt})

                if "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "shipment_confirm")
            return True
        except Exception as exc:
            err = f"Validation error on shipped picking {self.name} ({ref}): {exc}"
            self.sudo().write({"monta_confirm_error": err})
            Log.log_event(
                name=f"Shipped Picking Validation Error [{self.name}]",
                payload={"picking": self.name, "monta_ref": ref, "error": str(exc)},
                level="error",
                sale_order=self.sale_id,
                picking=self,
                category="shipment_confirm",
            )
            if "monta.confirmation.retry" in self.env:
                self.env["monta.confirmation.retry"].sudo().record_failure(
                    picking=self,
                    operation_type="shipment_confirm",
                    monta_ref=ref,
                    error_message=err,
                    payload={"meta": meta},
                )
            return False

    @api.model
    def _monta_in_test_mode(self):
        return (
            bool(getattr(threading.current_thread(), "testing", False))
            or bool(self.env.registry.in_test_mode())
            or bool(tools.config.get("test_enable"))
        )

    def _monta_acquire_picking_row_lock(self):
        """
        Acquire FOR NO KEY UPDATE NOWAIT on this picking row inside a savepoint.
        Using FOR NO KEY UPDATE preserves full mutual exclusion against concurrent
        push/cancel/updates on stock_picking without blocking FK inserts into
        monta.confirmation.retry or monta.sale.log.
        Returns (acquired_bool, fresh_state, fresh_pushed, fresh_push_state, fresh_cancel_state, fresh_wid).
        """
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "SELECT state, monta_pushed, monta_push_state, monta_cancel_state, monta_webshop_order_id "
                    "FROM stock_picking WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                    (self.id,),
                )
                row = self.env.cr.fetchone()
        except Exception as exc:
            _logger.info(
                "[Monta Push Lock] Picking %s (id=%s) is locked by another job: %s",
                self.name, self.id, exc,
            )
            return False, None, None, None, None, None

        if not row:
            return False, None, None, None, None, None
        if len(row) >= 5:
            return True, row[0], bool(row[1]), row[2], row[3] or "none", row[4]
        # Fallback for 4-column legacy mock cursors
        return True, row[0], bool(row[1]), row[2], (self.monta_cancel_state or "none"), row[3]

    def _monta_acquire_picking_cancel_lock(self, lock_timeout_ms=5000):
        """
        Try to acquire FOR NO KEY UPDATE on this picking with a bounded lock_timeout.
        Handles BOTH lock_timeout (55P03) AND REPEATABLE READ SerializationFailure
        ('could not serialize access due to concurrent update', 40001).
        Always resets lock_timeout afterwards because SET LOCAL persists for the
        entire transaction when a savepoint succeeds.
        Returns (acquired_bool, db_state, db_pushed, db_push_state, db_cancel_state, db_wid, reason).
        """
        self.ensure_one()
        prev_timeout = None
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("SHOW lock_timeout")
                r = self.env.cr.fetchone()
                if r and r[0] is not None:
                    prev_timeout = str(r[0])
        except Exception:
            prev_timeout = None

        timeout_val = f"{max(1, int(lock_timeout_ms))}ms"
        acquired = False
        row = None
        fail_reason = None
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("SET LOCAL lock_timeout = %s", (timeout_val,))
                self.env.cr.execute(
                    "SELECT state, monta_pushed, monta_push_state, monta_cancel_state, monta_webshop_order_id "
                    "FROM stock_picking WHERE id = %s FOR NO KEY UPDATE",
                    (self.id,),
                )
                row = self.env.cr.fetchone()
                acquired = True
        except Exception as exc:
            pgcode = getattr(exc, "pgcode", None)
            msg_low = str(exc).lower()
            if pgcode == "40001" or "could not serialize access" in msg_low:
                fail_reason = "concurrent_update"
            elif pgcode == "55P03" or "lock timeout" in msg_low or "could not obtain lock" in msg_low:
                fail_reason = "lock_timeout"
            else:
                fail_reason = f"lock_error: {exc}"
            _logger.info(
                "[Monta Cancel Lock] Picking %s (id=%s) could not lock (%s): %s",
                self.name, self.id, fail_reason, exc,
            )
        finally:
            try:
                with self.env.cr.savepoint():
                    if prev_timeout is not None:
                        self.env.cr.execute("SET LOCAL lock_timeout = %s", (prev_timeout,))
                    else:
                        self.env.cr.execute("SET LOCAL lock_timeout = '0'")
            except Exception:
                pass

        if not acquired or not row:
            return False, None, None, None, None, None, (fail_reason or "not_found")
        if len(row) >= 5:
            return True, row[0], bool(row[1]), row[2], row[3] or "none", row[4], None
        return True, row[0], bool(row[1]), row[2], (self.monta_cancel_state or "none"), row[3], None

    def _monta_has_open_cancel_retry(self):
        self.ensure_one()
        if "monta.confirmation.retry" not in self.env:
            return False
        return bool(
            self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", self.id),
                ("operation_type", "=", "outbound_cancel"),
                ("state", "=", "pending"),
            ], limit=1)
        )

    def _monta_try_advisory_xact_lock(self, tag, value):
        """Non-blocking transaction-scoped PostgreSQL advisory lock."""
        key = _monta_lock_key_int64(tag, value)
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,))
        row = self.env.cr.fetchone()
        return bool(row and row[0])

    @api.model
    def _monta_is_transient_push_failure(self, status, body):
        """
        Return True for transient failures where we do not know whether Monta received
        the order (timeout, network error, HTTP 429, or 5xx).
        Local config guard blocks (status=0 with note='Blocked: ...') are NOT transient.
        """
        if status == 429 or (isinstance(status, int) and status >= 500):
            return True
        if status == 0:
            if isinstance(body, dict):
                note = str(body.get("note") or "")
                err = str(body.get("error") or "").lower()
                if note.startswith("Blocked:") or "not configured" in err:
                    return False
            return True
        return False

    def _monta_verify_duplicate_exists(self, sale_order, webshop_order_id):
        """
        Verify a Monta 'already exists' response before counting it as sent:
          1. Another non-extra delivery (older or already pushed) uses this number -> error.
          2. One exact GET /order/<webshop_order_id>:
             - GET fails (network/timeout/429/5xx/non-2xx/non-404) -> pending (retry later).
             - 404 or deleted or cancelled -> error (stay open, hint to mark as extra).
             - Blocked (and not cancelled/deleted) -> sent_blocked (count as sent + warning).
             - Active -> sent (count as sent + log note).
        """
        self.ensure_one()
        from ..services.monta_status_normalizer import MontaStatusNormalizer
        from ..services.monta_status_resolver import MontaStatusResolver

        other = self._monta_find_blocking_other_picking(
            so=sale_order,
            webshop_order_id=webshop_order_id,
            check_all_orders=True,
        )
        if other:
            return (
                "error",
                f"Monta order {webshop_order_id} is already used by another delivery ({other.name}). {_COPY_EXTRA_HINT}",
                None,
                None,
            )

        try:
            get_status, get_body = sale_order._monta_request(
                "GET",
                f"/order/{quote(webshop_order_id, safe='')}",
            )
        except Exception as exc:
            return (
                "pending",
                f"Monta reported {webshop_order_id} already exists, but verification GET failed ({exc}). Will check again later.",
                None,
                None,
            )

        if get_status == 404:
            return (
                "error",
                f"Monta reported {webshop_order_id} already exists, but GET returned 404 (order deleted or not found in Monta). {_COPY_EXTRA_HINT}",
                get_body,
                None,
            )

        if not (200 <= get_status < 300):
            return (
                "pending",
                f"Monta reported {webshop_order_id} already exists, but verification GET failed (HTTP {get_status}). Will check again later.",
                {"_get_status_code": get_status, "body": get_body},
                None,
            )

        order_dict = {}
        if isinstance(get_body, dict):
            order_dict = get_body["Order"] if isinstance(get_body.get("Order"), dict) else get_body

        raw_status = (
            MontaStatusResolver._pick(
                order_dict,
                "DeliveryStatusDescription",
                "deliveryStatusDescription",
                "Status",
                "status",
                "CurrentStatus",
                "currentStatus",
            )
            or ""
        )
        raw_low = raw_status.lower()

        is_deleted = any(
            MontaStatusResolver._truthy_flag(order_dict.get(k))
            for k in ("Deleted", "IsDeleted", "deleted", "isDeleted")
        ) or ("deleted" in raw_low) or ("verwijderd" in raw_low)
        if is_deleted:
            return (
                "error",
                f"Monta order {webshop_order_id} is deleted in Monta. {_COPY_EXTRA_HINT}",
                order_dict,
                None,
            )

        is_cancelled = any(
            MontaStatusResolver._truthy_flag(order_dict.get(k))
            for k in ("Cancelled", "Canceled", "IsCancelled", "IsCanceled", "cancelled", "canceled")
        ) or (MontaStatusNormalizer.group_from_text(raw_status) == "cancelled")
        if is_cancelled:
            return (
                "error",
                f"Monta order {webshop_order_id} is cancelled in Monta. {_COPY_EXTRA_HINT}",
                order_dict,
                None,
            )

        is_blocked = (
            MontaStatusResolver._is_blocked_header(order_dict)
            or (MontaStatusNormalizer.group_from_text(raw_status) == "blocked")
        )
        if is_blocked:
            reason = (
                MontaStatusResolver._pick(
                    order_dict,
                    "BlockedMessage",
                    "blockedMessage",
                    "DeliveryMessage",
                    "Message",
                    "Reason",
                )
                or raw_status
                or "Blocked"
            )
            return (
                "sent_blocked",
                f"Order is in Monta but blocked ({webshop_order_id}): {reason}",
                order_dict,
                reason,
            )

        return (
            "sent",
            f"Order {webshop_order_id} already existed in Monta and was verified active.",
            order_dict,
            None,
        )

    def _monta_finalize_sent_picking(
        self,
        sale_order,
        webshop_order_id,
        status,
        body,
        cfg,
        is_renewal,
        is_sub,
        duplicate_outcome=None,
        duplicate_msg=None,
        blocked_reason=None,
    ):
        self.ensure_one()
        Status = self.env["monta.order.status"].sudo()
        now = fields.Datetime.now()
        monta_ref = self._monta_extract_monta_ref(body, webshop_order_id)

        vals_status = {
            "status": "Sent",
            "status_code": status,
            "source": "orders",
            "monta_order_ref": monta_ref,
            "status_raw": json.dumps(body or {}, ensure_ascii=False),
            "last_sync": now,
        }
        if duplicate_outcome == "sent_blocked":
            vals_status["monta_raw_status"] = f"Blocked — {blocked_reason}" if blocked_reason else "Blocked"
            vals_status["delivery_message"] = blocked_reason or "Blocked"

        if is_renewal:
            Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_status)
        else:
            Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_status)

        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")

        pick_vals = {
            "monta_pushed": True,
            "monta_push_state": "sent",
            "monta_push_error": False,
            "monta_push_attempts": 0,
            "monta_push_next_retry_at": False,
            "monta_push_last_error_kind": False,
            "monta_last_push": now,
            "monta_status": (
                (f"Blocked — {blocked_reason}" if blocked_reason else "Blocked")
                if duplicate_outcome == "sent_blocked"
                else "Sent to Monta"
            ),
        }
        if duplicate_outcome == "sent_blocked" and "monta_status_group" in self._fields:
            pick_vals["monta_status_group"] = "blocked"
        self.write(pick_vals)

        if duplicate_outcome == "sent_blocked":
            msg_success = (
                f"⚠️ Monta Integration: Delivery {self.name} ({webshop_order_id}) — "
                f"Order is in Monta but blocked. Reason: {blocked_reason or 'Blocked'}."
            )
        elif duplicate_outcome == "sent":
            msg_success = (
                f"ℹ️ Monta Integration: Delivery {self.name} ({webshop_order_id}) already existed "
                f"in Monta (verified active) — marked as sent without creating a duplicate."
            )
        elif duplicate_outcome == "legacy_duplicate":
            msg_success = (
                f"ℹ️ Monta Integration: Delivery {self.name} ({webshop_order_id}) already existed "
                f"in Monta — marked as sent without creating a duplicate."
            )
        else:
            speed_dict = dict(sale_order._fields["monta_delivery_type"].selection) if sale_order and "monta_delivery_type" in sale_order._fields else {}
            speed_str = speed_dict.get(sale_order.monta_delivery_type, "Standard") if sale_order and getattr(sale_order, "monta_delivery_type", False) else "Standard"
            msg_success = (
                f"✅ Monta Integration: Subscription delivery {self.name} is sent to Monta "
                f"with {speed_str}."
            )

        self.message_post(body=msg_success)
        if sale_order:
            sale_order.message_post(body=msg_success)

        defer_validation = bool(cfg and cfg.validate_only_on_monta_shipped)
        if defer_validation:
            _logger.info(
                "[Monta] Deferring validation of %s until Monta confirms Shipped status.",
                self.name,
            )
            try:
                self.action_assign()
            except Exception:
                pass
        else:
            self._monta_auto_validate_immediately()

    def _monta_queue_push_after_commit(self, sale_order=None):
        """
        Persist the fixed WebshopOrderId and mark the picking 'pending' inside the
        current Odoo transaction, then register a cr.postcommit callback so HTTP
        calls happen ONLY after PostgreSQL commits. Zero HTTP calls happen here.
        Returns 'queued', True (if already pushed), or False (blocked/error).
        """
        self.ensure_one()
        if not self._is_monta_push_eligible():
            return False

        if self.monta_pushed:
            return True

        if not sale_order:
            sale_order = self.sale_id

        webshop_order_id = self._monta_make_webshop_order_id(sale_order)
        if not webshop_order_id:
            return False

        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        is_renewal = not self._monta_is_base_webshop_id(webshop_order_id, sale_order)

        if not self.monta_is_extra_delivery:
            blocking = self._monta_find_blocking_other_picking(
                so=sale_order,
                webshop_order_id=webshop_order_id,
                invoice=self._monta_resolve_picking_invoice(sale_order),
            )
            if blocking:
                self._monta_record_push_error(
                    sale_order,
                    f"Another delivery ({blocking.name}) already uses {webshop_order_id}. {_COPY_EXTRA_HINT}",
                )
                return False

        Status = self.env["monta.order.status"].sudo()
        existing = Status.search(
            [
                ("order_name", "=", webshop_order_id),
                ("status", "in", ["Sent", "sent"]),
            ],
            limit=1,
        )
        if existing and existing.picking_id and existing.picking_id.id != self.id:
            other_p = existing.picking_id
            if not other_p.monta_is_extra_delivery and (other_p.id < self.id or other_p.monta_pushed):
                self._monta_record_push_error(
                    sale_order,
                    f"Monta order {webshop_order_id} was already sent for delivery {other_p.name}. {_COPY_EXTRA_HINT}",
                )
                return False

        now = fields.Datetime.now()
        self.sudo().write({
            "monta_push_state": "pending",
            "monta_push_queued_at": now,
            "monta_push_error": False,
            "monta_push_attempts": 0,
            "monta_push_next_retry_at": False,
            "monta_push_last_error_kind": False,
        })

        if is_renewal:
            Status.upsert_for_renewal(
                sale_order,
                self,
                webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Queued for post-commit push"}, ensure_ascii=False),
            )
        else:
            Status.upsert_for_order(
                sale_order,
                order_name=webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Queued for post-commit push"}, ensure_ascii=False),
            )

        postcommit = self.env.cr.postcommit
        pending_ids = postcommit.data.setdefault("monta_postcommit_picking_ids", [])
        if self.id not in pending_ids:
            pending_ids.append(self.id)

        if not postcommit.data.get("monta_postcommit_registered"):
            postcommit.data["monta_postcommit_registered"] = True
            registry = self.env.registry

            def _run_after_commit():
                ids_to_push = list(pending_ids)
                pending_ids.clear()
                self._monta_dispatch_postcommit_ids(registry, ids_to_push)

            postcommit.add(_run_after_commit)

        _logger.info(
            "[Monta Push] Queued picking %s (%s) for post-commit push.",
            self.name, webshop_order_id,
        )
        return "queued"

    @classmethod
    def _monta_dispatch_postcommit_ids(cls, registry, picking_ids):
        """
        Process queued picking IDs after commit. Each picking runs in its own
        fresh cursor and try/except so one failure never stops the other deliveries,
        and a savepoint-rolled-back picking is safely skipped.
        """
        for pid in picking_ids:
            try:
                with registry.cursor() as new_cr:
                    try:
                        new_env = api.Environment(
                            new_cr,
                            SUPERUSER_ID,
                            {
                                "monta_create_delivery": True,
                                "monta_push_now": True,
                                "monta_finish_pending": True,
                            },
                        )
                        picking = new_env["stock.picking"].browse(pid)
                        if not picking.exists():
                            _logger.info(
                                "[Monta Post-Commit] Picking id=%s no longer exists (rolled back) — skipping.",
                                pid,
                            )
                            continue
                        if picking.state in ("done", "cancel") or picking.monta_pushed:
                            continue
                        if picking.monta_push_state != "pending":
                            continue
                        picking._monta_execute_push_locked()
                        new_cr.commit()
                    except Exception:
                        new_cr.rollback()
                        _logger.exception(
                            "[Monta Post-Commit] Unexpected error pushing picking id=%s", pid
                        )
            except Exception:
                _logger.exception(
                    "[Monta Post-Commit] Failed opening cursor for picking id=%s", pid
                )

    @api.model
    def _cron_monta_process_pending_pushes(self, limit=50):
        """
        Recovery cron (every 5 minutes):
          1. FIRST processes due outbound_cancel and outbound_cancel_verify retries so
             waiting cancels run before any pending push can send a parcel out.
          2. THEN finishes deliveries stuck in monta_push_state='pending'
             (excluding any delivery with a cancel request).
        Handles at most 50 per run, and finishes pending deliveries even if
        use_fixed_renewal_order_id was turned OFF in the meantime.
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled:
            return 0

        cap = min(max(1, int(limit or 50)), 50)

        # 1. Process waiting cancels & post-timeout 404 re-checks FIRST (commit per cancel in cron)
        if "monta.confirmation.retry" in self.env:
            try:
                self.env["monta.confirmation.retry"].sudo().process_due_cancel_retries(
                    limit=cap, allow_commit=True
                )
            except Exception:
                _logger.exception("[Monta Pending Cron] Error processing due cancel retries")

        now = fields.Datetime.now()
        cutoff = now - timedelta(minutes=2)
        pending = self.sudo().search(
            [
                ("picking_type_code", "=", "outgoing"),
                ("monta_bun_import", "=", False),
                ("monta_pushed", "=", False),
                ("monta_push_state", "=", "pending"),
                "|",
                ("monta_cancel_state", "=", False),
                ("monta_cancel_state", "=", "none"),
                ("state", "not in", ("done", "cancel")),
                "|",
                "&",
                ("monta_push_next_retry_at", "!=", False),
                ("monta_push_next_retry_at", "<=", now),
                "&",
                ("monta_push_next_retry_at", "=", False),
                "|",
                ("monta_push_queued_at", "=", False),
                ("monta_push_queued_at", "<=", cutoff),
            ],
            order="monta_push_next_retry_at asc, monta_push_queued_at asc, id asc",
            limit=cap,
        )
        if not pending:
            return 0

        _logger.info(
            "[Monta Pending Cron] Processing %d pending delivery push(es).",
            len(pending),
        )
        self._monta_dispatch_postcommit_ids(self.env.registry, pending.ids)
        return len(pending)

    def _monta_execute_push_locked(self, sale_order=None):
        """
        Execute the actual HTTP POST /order to Monta under row + advisory locks.
        Returns True ONLY when actually sent (2xx or verified active/blocked duplicate,
        or already pushed); returns False on error, transient pending, or lock contention.
        """
        self.ensure_one()
        if not self.exists():
            return False

        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        use_step2_rules = (
            bool(cfg and cfg.use_fixed_renewal_order_id)
            or bool(self.env.context.get("monta_finish_pending"))
            or self.monta_push_state == "pending"
        )

        # Acquire non-blocking row lock on this picking before any HTTP call
        acquired, db_state, db_pushed, db_push_state, db_cancel_state, _db_wid = self._monta_acquire_picking_row_lock()
        if not acquired:
            return False
        if db_pushed:
            return True
        if db_state in ("done", "cancel"):
            return False
        if db_cancel_state in ("pending", "cancelled") or self._monta_has_open_cancel_retry():
            _logger.info(
                "[Monta Push] Aborting push for %s — delivery has an active cancel request (cancel_state=%s).",
                self.name, db_cancel_state,
            )
            return False

        if db_push_state == "pending":
            ineligible_reasons = []
            eligible = self.with_context(
                monta_collect_ineligible_reason=True,
                _monta_ineligible_reasons=ineligible_reasons,
            )._is_monta_push_eligible()
            if not eligible:
                reason = (
                    ineligible_reasons[-1]
                    if ineligible_reasons
                    else "Delivery is not eligible to push to Monta."
                )
                so_ref = sale_order or self.sale_id
                wid_ref = self.monta_webshop_order_id or False
                is_ren_ref = bool(wid_ref and so_ref and not self._monta_is_base_webshop_id(wid_ref, so_ref))
                self._monta_record_push_error(
                    so_ref,
                    reason,
                    webshop_order_id=wid_ref,
                    is_renewal=is_ren_ref,
                    record_retry=False,
                )
                return False
        elif not self._is_monta_push_eligible():
            return False

        if not sale_order:
            sale_order = self.sale_id

        # Clear lot tracking blockers before sending to Monta
        self._monta_ensure_untracked_products()

        webshop_order_id = self._monta_make_webshop_order_id(sale_order)
        if not webshop_order_id:
            return False

        # Acquire non-blocking advisory lock on the exact WebshopOrderId
        if not self._monta_try_advisory_xact_lock("monta_push_wid", webshop_order_id.lower()):
            _logger.info(
                "[Monta Push Lock] WebshopOrderId %s is currently being pushed by another job — skipping %s.",
                webshop_order_id, self.name,
            )
            return False

        is_renewal = not self._monta_is_base_webshop_id(webshop_order_id, sale_order)

        if use_step2_rules and not self.monta_is_extra_delivery:
            blocking = self._monta_find_blocking_other_picking(
                so=sale_order,
                webshop_order_id=webshop_order_id,
                invoice=self._monta_resolve_picking_invoice(sale_order),
            )
            if blocking:
                self._monta_record_push_error(
                    sale_order,
                    f"Another delivery ({blocking.name}) already uses {webshop_order_id}. {_COPY_EXTRA_HINT}",
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    record_retry=False,
                )
                return False

        # Idempotency guard: Monta Status check
        Status = self.env["monta.order.status"].sudo()
        existing = Status.search(
            [
                ("order_name", "=", webshop_order_id),
                ("status", "in", ["Sent", "sent"]),
            ],
            limit=1,
        )
        if existing:
            if not use_step2_rules:
                return True
            if existing.picking_id and existing.picking_id.id != self.id:
                other_p = existing.picking_id
                if not other_p.monta_is_extra_delivery and (other_p.id < self.id or other_p.monta_pushed):
                    self._monta_record_push_error(
                        sale_order,
                        f"Monta order {webshop_order_id} was already sent for delivery {other_p.name}. {_COPY_EXTRA_HINT}",
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        record_retry=False,
                    )
                    return False

        # Warning for old base subscription orders (unchanged)
        f = sale_order._fields
        is_sub = (
            ("is_subscription" in f and sale_order.is_subscription)
            or ("plan_id" in f and bool(sale_order.plan_id))
            or ("subscription_state" in f and getattr(sale_order, "subscription_state", "") in ("2_renewal", "3_progress", "4_paused"))
        )
        if is_sub and not is_renewal:
            if sale_order.create_date and (fields.Datetime.now() - sale_order.create_date).days > 60:
                _logger.warning(
                    "[Monta Push] %s: Subscription SO %s is over 60 days old — "
                    "pushing base delivery anyway (remove this warning if not intended).",
                    self.name, sale_order.name,
                )

        # Snapshot creation
        if is_renewal:
            Status.upsert_for_renewal(
                sale_order,
                self,
                webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Push initiated"}, ensure_ascii=False),
            )
        else:
            Status.upsert_for_order(
                sale_order,
                order_name=webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Push initiated"}, ensure_ascii=False),
            )

        payload = self._monta_prepare_payload(sale_order, webshop_order_id)
        try:
            status, body = sale_order._monta_request("POST", "/order", payload)
        except Exception as exc:
            if use_step2_rules:
                self._monta_record_push_pending(
                    sale_order,
                    f"Transient error during POST /order ({exc}). Will retry with the same number.",
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    status_code=0,
                    body={"error": str(exc)},
                )
                return False
            raise

        if 200 <= status < 300:
            self._monta_finalize_sent_picking(
                sale_order=sale_order,
                webshop_order_id=webshop_order_id,
                status=status,
                body=body,
                cfg=cfg,
                is_renewal=is_renewal,
                is_sub=is_sub,
            )
            return True

        if self._monta_is_duplicate_exists_error(status, body):
            if use_step2_rules:
                outcome, msg, verified_body, blocked_reason = self._monta_verify_duplicate_exists(
                    sale_order, webshop_order_id
                )
                if outcome in ("sent", "sent_blocked"):
                    self._monta_finalize_sent_picking(
                        sale_order=sale_order,
                        webshop_order_id=webshop_order_id,
                        status=status,
                        body=verified_body or body,
                        cfg=cfg,
                        is_renewal=is_renewal,
                        is_sub=is_sub,
                        duplicate_outcome=outcome,
                        duplicate_msg=msg,
                        blocked_reason=blocked_reason,
                    )
                    return True
                if outcome == "pending":
                    get_code = verified_body.get("_get_status_code", 0) if isinstance(verified_body, dict) else 0
                    self._monta_record_push_pending(
                        sale_order,
                        msg,
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=get_code or status,
                        body=verified_body or body,
                        error_kind=self._monta_classify_pending_error_kind(status_code=get_code, is_get_verify=True),
                    )
                    return False
                # outcome == "error" (cancelled, deleted, or used by another delivery)
                self._monta_record_push_error(
                    sale_order,
                    msg,
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    status_code=status,
                    body=verified_body or body,
                    record_retry=False,
                )
                return False

            # Switch OFF: legacy duplicate counts as sent (with log note)
            self._monta_finalize_sent_picking(
                sale_order=sale_order,
                webshop_order_id=webshop_order_id,
                status=status,
                body=body,
                cfg=cfg,
                is_renewal=is_renewal,
                is_sub=is_sub,
                duplicate_outcome="legacy_duplicate",
            )
            return True

        # Transient POST failure when Step 2 rules are active -> stay pending, NO confirmation retry
        if use_step2_rules and self._monta_is_transient_push_failure(status, body):
            err_detail = f"HTTP {status}: {json.dumps(body or {}, ensure_ascii=False)}"
            self._monta_record_push_pending(
                sale_order,
                f"Transient POST error ({err_detail}). Will retry with the same number.",
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                status_code=status,
                body=body,
            )
            return False

        # Clear refusal (other 4xx, local guard, or switch OFF error)
        if use_step2_rules:
            err_detail = f"HTTP {status}: {json.dumps(body or {}, ensure_ascii=False)}"
            self._monta_record_push_error(
                sale_order,
                err_detail,
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                status_code=status,
                body=body,
                record_retry=True,
            )
            return False

        # Legacy switch OFF error handling (unchanged)
        vals_err = {
            "status": "Error",
            "status_code": status,
            "source": "orders",
            "status_raw": json.dumps(body or {}, ensure_ascii=False),
            "last_sync": fields.Datetime.now(),
        }
        if is_renewal:
            Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_err)
        else:
            Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_err)

        msg_err_post = (
            f"❌ Monta Integration: Subscription delivery {self.name} is not sent to Monta "
            f"due to API error: Status {status} (Reason: {json.dumps(body or {})})\n\n"
            f"Payload Sent: {json.dumps(payload)}"
        )
        self.message_post(body=msg_err_post)
        if sale_order:
            sale_order.message_post(body=msg_err_post)

        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().record_failure(
                picking=self,
                operation_type="outbound_push",
                monta_ref=webshop_order_id,
                error_message=f"HTTP {status}: {json.dumps(body or {})}",
            )

        return False

    def action_push_to_monta(self, sale_order=None):
        """
        Pushes the picking to Monta.
        When use_fixed_renewal_order_id is ON (and monta_push_now is not set),
        queues the push to run strictly after Odoo commits via cr.postcommit
        and returns 'queued'. Otherwise executes immediately and returns True/False.
        """
        self.ensure_one()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        if (
            cfg
            and cfg.use_fixed_renewal_order_id
            and not self.env.context.get("monta_push_now")
        ):
            return self._monta_queue_push_after_commit(sale_order=sale_order)
        return self._monta_execute_push_locked(sale_order=sale_order)

    def _monta_is_duplicate_exists_error(self, status, body):
        if status not in (400, 409) or not isinstance(body, dict):
            return False
        reasons = body.get("OrderInvalidReasons") or []
        for r in reasons:
            msg = (r or {}).get("Message") or ""
            if "already exists" in msg.lower():
                return True
        top_msg = str(body.get("Message") or body.get("message") or "")
        if "already exists" in top_msg.lower():
            return True
        return False

    def _monta_extract_monta_ref(self, body, fallback):
        if isinstance(body, dict):
            for k in ("OrderId", "orderId", "Id", "id", "MontaOrderId", "montaOrderId", "OrderNumber", "orderNumber"):
                v = body.get(k)
                if v:
                    return str(v)
        return fallback

    def action_confirm(self):
        res = super(StockPicking, self).action_confirm()
        ctx = self.env.context
        for picking in self:
            picking_ctx = picking.with_context(ctx)
            if picking_ctx._is_monta_push_eligible() and not picking.monta_pushed:
                picking_ctx.action_push_to_monta()
        return res

    @api.model
    def _monta_classify_cancel_response(self, status, body):
        """
        Classify Monta's response to DELETE /order/{webshop_id}:
          - 'accepted'         : 2xx, or 400/409 saying already cancelled
          - 'not_found'        : 404
          - 'not_yet_verified' : 400/409/422 saying 'Order is not yet verified' or code 42
          - 'transient'        : timeout/network (status 0, not local Blocked guard), 429, 5xx, 401/403
          - 'refused'          : any other 4xx (already picked/packed/shipped/handled) or local guard
        Returns (kind, readable_reason).
        """
        if isinstance(status, int) and 200 <= status < 300:
            return "accepted", f"HTTP {status}"
        if status == 404:
            return "not_found", "Order not found in Monta (HTTP 404)."

        messages = []
        codes = set()

        def _collect_item(item):
            if isinstance(item, dict):
                for mk in ("Message", "message", "Error", "error", "Description", "description", "note", "raw"):
                    mv = item.get(mk)
                    if mv and isinstance(mv, (str, int, float)):
                        s = str(mv).strip()
                        if s and s not in messages:
                            messages.append(s)
                for ck in ("Code", "code", "ErrorCode", "errorCode"):
                    cv = item.get(ck)
                    if cv is not None and not isinstance(cv, bool):
                        try:
                            codes.add(int(cv))
                        except (TypeError, ValueError):
                            pass
            elif item and isinstance(item, (str, int, float)):
                s = str(item).strip()
                if s and s not in messages:
                    messages.append(s)

        if isinstance(body, dict):
            _collect_item(body)
            # Explicitly check known Monta reason lists first, then ANY other list value in body
            checked_keys = set()
            for list_key in ("OrderDeleteInvalidReasons", "OrderInvalidReasons", "Errors", "errors"):
                if list_key in body and isinstance(body[list_key], list):
                    checked_keys.add(list_key)
                    for item in body[list_key]:
                        _collect_item(item)
            for k, val in body.items():
                if k in checked_keys or not isinstance(val, list):
                    continue
                for item in val:
                    _collect_item(item)
        elif isinstance(body, list):
            for item in body:
                _collect_item(item)
        elif body:
            _collect_item(body)

        combined = "; ".join(messages).strip()
        low = combined.lower()
        reason = f"HTTP {status}: {combined}" if combined else f"HTTP {status}"

        if status in (400, 409, 422):
            if any(m in low for m in _CANCEL_ALREADY_CANCELLED_MARKERS):
                return "accepted", reason
            if any(m in low for m in _CANCEL_NOT_VERIFIED_MARKERS) or 42 in codes:
                return "not_yet_verified", reason

        if status in (401, 403, 429) or (isinstance(status, int) and status >= 500):
            return "transient", reason
        if not status:
            if isinstance(body, dict):
                note = str(body.get("note") or "")
                err = str(body.get("error") or "").lower()
                if note.startswith("Blocked:") or "not configured" in err:
                    return "refused", reason
            return "transient", reason or "No response / timeout from Monta"

        return "refused", reason

    def _monta_post_internal_note(self, body, include_so=True):
        """Post an internal-only Log Note (subtype_xmlid='mail.mt_note') — never emails customers."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                self.message_post(body=body, subtype_xmlid="mail.mt_note")
        except Exception:
            _logger.exception("[Monta] Failed posting internal note on picking %s", self.name)
        if include_so and self.sale_id:
            try:
                with self.env.cr.savepoint():
                    self.sale_id.message_post(body=body, subtype_xmlid="mail.mt_note")
            except Exception:
                _logger.exception("[Monta] Failed posting internal note on SO %s", self.sale_id.name)

    def _monta_had_timeout_push(self, db_pushed=False, db_push_state=None):
        self.ensure_one()
        if db_pushed:
            return False
        pstate = db_push_state if db_push_state is not None else self.monta_push_state
        if pstate != "pending":
            return False
        kind = (self.monta_push_last_error_kind or "").lower()
        err = (self.monta_push_error or "").lower()
        return bool(
            int(self.monta_push_attempts or 0) > 0
            or "timeout" in kind
            or "timeout" in err
            or "timed out" in err
        )

    def _monta_queue_cancel_retry_without_picking_write(self, webshop_id, reason):
        """
        Called when action_cancel() hits lock_timeout or REPEATABLE READ
        SerializationFailure ('could not serialize access due to concurrent update').
        NEVER writes on self (stock_picking); creates an open outbound_cancel retry
        so the cron cancels in a fresh cursor.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        wid = webshop_id or self.monta_webshop_order_id or self.name
        if "monta.confirmation.retry" in self.env:
            try:
                with self.env.cr.savepoint():
                    self.env["monta.confirmation.retry"].sudo().record_failure(
                        picking=self,
                        operation_type="outbound_cancel",
                        monta_ref=wid,
                        error_message=f"Deferred cancel due to concurrent push ({reason}); will cancel in fresh cursor.",
                        payload={"webshop_order_id": wid, "reason": reason},
                        next_retry_at=now,
                        skip_alert=True,
                    )
            except Exception:
                _logger.exception("[Monta Cancel] Failed queuing outbound_cancel retry for %s", self.name)
        if "monta.sale.log" in self.env:
            try:
                with self.env.cr.savepoint():
                    self.env["monta.sale.log"].sudo().log_event(
                        name=f"Cancel Queued (Concurrent Push) [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": wid, "reason": reason},
                        level="info",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
            except Exception:
                pass
        if self.sale_id and self.sale_id.state == "cancel":
            try:
                with self.env.cr.savepoint():
                    self.sale_id.message_post(
                        body=f"⏳ Monta Integration: Order is cancelled, but delivery {self.name} waits for cancel in Monta.",
                        subtype_xmlid="mail.mt_note",
                    )
            except Exception:
                pass

    def _monta_send_cancel_request(self, webshop_id, note="Delivery Cancelled in Odoo"):
        self.ensure_one()
        headers = {"Content-Type": "application/json-patch+json", "Accept": "application/json"}
        path = f"/order/{quote(str(webshop_id), safe='')}"
        try:
            if self.sale_id:
                return self.sale_id._monta_request("DELETE", path, {"Note": note}, headers=headers)
            from ..services.monta_client import MontaClient
            client = MontaClient(self.env, company=self.company_id)
            return client.request(None, "DELETE", path, payload={"Note": note}, headers=headers)
        except Exception as exc:
            return 0, {"error": str(exc)}

    def _monta_apply_cancel_outcome(
        self,
        webshop_id,
        status,
        body,
        had_timeout_push=False,
        from_retry=False,
    ):
        """
        Apply the result of DELETE /order/{webshop_id}.
        Returns True if the cancel reached a final outcome (cancelled in Odoo OR refused),
        False if still waiting for cancel in Monta ('pending').
        """
        self.ensure_one()
        kind, reason = self._monta_classify_cancel_response(status, body)
        now = fields.Datetime.now()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        Log = self.env["monta.sale.log"].sudo() if "monta.sale.log" in self.env else None
        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None

        if kind in ("accepted", "not_found"):
            if self.state not in ("done", "cancel"):
                super(StockPicking, self).action_cancel()
            write_vals = {
                "monta_cancel_state": "cancelled",
                "monta_cancel_error": False,
                "monta_cancel_requested_at": self.monta_cancel_requested_at or now,
            }
            if self.monta_push_state == "pending":
                write_vals.update({
                    "monta_push_state": "none",
                    "monta_push_next_retry_at": False,
                })
            self.sudo().write(write_vals)

            if Retry is not None:
                Retry.mark_resolved(self, "outbound_push")
                Retry.mark_resolved(self, "outbound_cancel")

            if kind == "not_found" and had_timeout_push:
                # Correction 3: 404 after a push timeout is not final — re-check once after 5 minutes
                if Retry is not None:
                    Retry.record_failure(
                        picking=self,
                        operation_type="outbound_cancel_verify",
                        monta_ref=webshop_id,
                        error_message="DELETE returned 404 after push timeout; scheduled 5-minute re-check in Monta.",
                        payload={"webshop_order_id": webshop_id, "after_timeout_404": True},
                        next_retry_at=now + timedelta(minutes=5),
                        skip_alert=True,
                    )
                self._monta_post_internal_note(
                    f"ℹ️ Monta Integration: Delivery {self.name} ({webshop_id}) cancelled in Odoo after Monta returned 404. "
                    f"Because the earlier send ended in a timeout, Monta will be checked once more in 5 minutes and cancelled if found."
                )
            elif kind == "not_found":
                self._monta_post_internal_note(
                    f"ℹ️ Monta Integration: Delivery {self.name} ({webshop_id}) not found in Monta (404) — cancelled in Odoo."
                )
            else:
                self._monta_post_internal_note(
                    f"✅ Monta Integration: Delivery {self.name} ({webshop_id}) cancelled in Monta ({reason}) and in Odoo."
                )

            if Log is not None:
                try:
                    Log.log_event(
                        name=f"Outbound Cancel Accepted [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": webshop_id, "status": status, "kind": kind, "body": body},
                        level="info",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
                except Exception:
                    pass
            return True

        if kind in ("not_yet_verified", "transient"):
            write_vals = {
                "monta_cancel_state": "pending",
                "monta_cancel_requested_at": self.monta_cancel_requested_at or now,
                "monta_cancel_error": reason,
            }
            if self.monta_push_state == "pending":
                write_vals.update({
                    "monta_push_state": "none",
                    "monta_push_next_retry_at": False,
                })
            self.sudo().write(write_vals)

            if Retry is not None:
                Retry.mark_resolved(self, "outbound_push")
                Retry.record_failure(
                    picking=self,
                    operation_type="outbound_cancel",
                    monta_ref=webshop_id,
                    error_message=reason,
                    payload={"webshop_order_id": webshop_id, "had_timeout_push": bool(had_timeout_push)},
                )

            if not from_retry:
                cancelling_so = bool(self.env.context.get("monta_cancelling_sale_order"))
                if self.sale_id and self.sale_id.state == "cancel":
                    note_msg = (
                        f"⏳ Monta Integration: Order is cancelled, but delivery {self.name} waits for cancel in Monta "
                        f"({reason}). Odoo will keep retrying automatically."
                    )
                else:
                    note_msg = (
                        f"⏳ Monta Integration: Delivery {self.name} ({webshop_id}) is waiting for cancel in Monta "
                        f"({reason}). Odoo will keep retrying automatically."
                    )
                # When called from sale.order.action_cancel(), SaleOrder posts the single order note
                self._monta_post_internal_note(note_msg, include_so=not cancelling_so)

            if status in (401, 403) and cfg:
                cfg.notify_alert(
                    subject=f"Monta Cancel Auth Error: {self.name}",
                    body_text=f"Could not cancel {self.name} ({webshop_id}) in Monta: {reason}",
                    target_record=self,
                )

            if Log is not None:
                try:
                    Log.log_event(
                        name=f"Outbound Cancel Waiting [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": webshop_id, "status": status, "kind": kind, "reason": reason},
                        level="error",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
                except Exception:
                    pass
            return False

        # kind == "refused"
        write_vals = {
            "monta_cancel_state": "refused",
            "monta_cancel_requested_at": self.monta_cancel_requested_at or now,
            "monta_cancel_error": reason,
        }
        if self.monta_push_state == "pending":
            write_vals.update({
                "monta_push_state": "none",
                "monta_push_next_retry_at": False,
            })
        self.sudo().write(write_vals)

        if Retry is not None:
            Retry.mark_resolved(self, "outbound_cancel")

        cancelling_so = bool(self.env.context.get("monta_cancelling_sale_order"))
        if self.sale_id and self.sale_id.state == "cancel":
            note_msg = (
                f"⚠️ Monta Integration: Order is cancelled, but delivery {self.name} still goes out — "
                f"Monta refused cancel ({reason})."
            )
        else:
            note_msg = (
                f"❌ Monta Integration: Cancel refused by Monta for delivery {self.name} ({webshop_id}) — "
                f"delivery was NOT cancelled in Odoo. Reason: {reason}"
            )
        # When called from sale.order.action_cancel(), SaleOrder posts the single order note
        self._monta_post_internal_note(note_msg, include_so=not cancelling_so)

        if Log is not None:
            try:
                Log.log_event(
                    name=f"Outbound Cancel Refused [{self.name}]",
                    payload={"picking": self.name, "webshop_order_id": webshop_id, "status": status, "reason": reason, "body": body},
                    level="error",
                    sale_order=self.sale_id,
                    picking=self,
                    category="outbound_cancel",
                )
            except Exception:
                pass

        if cfg:
            cfg.notify_alert(
                subject=f"Monta Cancel Refused: {self.name}",
                body_text=note_msg,
                target_record=self,
            )
        return True

    def _monta_execute_pending_cancel_retry(self, webshop_order_id=None, retry_rec=None):
        """
        Execute one retry of a waiting outbound_cancel in a clean cursor.
        Returns True when resolved (cancelled in Monta/Odoo or final refusal/shipped),
        False when still waiting.
        """
        self.ensure_one()
        from ..services.monta_status_normalizer import MontaStatusNormalizer

        acquired, db_state, db_pushed, db_push_state, _db_cancel_state, db_wid = self._monta_acquire_picking_row_lock()
        if not acquired:
            return False

        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        if db_state == "cancel":
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel")
            return True

        wid = (db_wid or webshop_order_id or self.monta_webshop_order_id or (self.sale_id.name if (db_pushed and self.sale_id) else "") or "").strip()
        if db_state == "done" or (self.monta_status_group in MontaStatusNormalizer.WAREHOUSE_LEFT_GROUPS):
            self._monta_handle_cancel_refused_already_shipped(wid or self.name)
            return True

        if not wid:
            super(StockPicking, self).action_cancel()
            self.sudo().write({"monta_cancel_state": "cancelled", "monta_push_state": "none"})
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel")
            return True

        if not self._monta_try_advisory_xact_lock("monta_push_wid", wid.lower()):
            return False

        had_timeout_push = self._monta_had_timeout_push(db_pushed=db_pushed, db_push_state=db_push_state)
        if not had_timeout_push and retry_rec and retry_rec.payload_json:
            try:
                had_timeout_push = bool(json.loads(retry_rec.payload_json).get("had_timeout_push"))
            except Exception:
                pass

        # Ensure monta_cancel_state='pending' and push is halted even if queued via lock contention
        if self.monta_cancel_state != "pending" or self.monta_push_state == "pending":
            vals = {"monta_cancel_state": "pending", "monta_cancel_requested_at": self.monta_cancel_requested_at or fields.Datetime.now()}
            if self.monta_push_state == "pending":
                vals.update({"monta_push_state": "none", "monta_push_next_retry_at": False})
            self.sudo().write(vals)

        status, body = self._monta_send_cancel_request(wid, note="Delivery Cancelled in Odoo (Retry)")
        return self._monta_apply_cancel_outcome(
            webshop_id=wid,
            status=status,
            body=body,
            had_timeout_push=had_timeout_push,
            from_retry=True,
        )

    def _monta_execute_cancel_verify_after_timeout(self, webshop_order_id=None, retry_rec=None):
        """
        Correction 3: 5 minutes after a 404 on cancelling a timed-out push, check Monta
        once more via GET /order/{wid}. If found and active, DELETE it and write a log note.
        """
        self.ensure_one()
        from ..services.monta_status_normalizer import MontaStatusNormalizer
        from ..services.monta_status_resolver import MontaStatusResolver

        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        Log = self.env["monta.sale.log"].sudo() if "monta.sale.log" in self.env else None
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()

        wid = (webshop_order_id or self.monta_webshop_order_id or "").strip()
        if not wid:
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        path = f"/order/{quote(wid, safe='')}"
        try:
            if self.sale_id:
                get_status, get_body = self.sale_id._monta_request("GET", path)
            else:
                from ..services.monta_client import MontaClient
                get_status, get_body = MontaClient(self.env, company=self.company_id).request(None, "GET", path)
        except Exception as exc:
            get_status, get_body = 0, {"error": str(exc)}

        if get_status == 404:
            self._monta_post_internal_note(
                f"✅ Monta Integration: 5-minute re-check confirmed order {wid} (delivery {self.name}) does not exist in Monta."
            )
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        if not (isinstance(get_status, int) and 200 <= get_status < 300):
            if Retry is not None:
                Retry.record_failure(
                    picking=self,
                    operation_type="outbound_cancel_verify",
                    monta_ref=wid,
                    error_message=f"5-minute post-timeout GET check failed (HTTP {get_status}): {get_body}",
                    payload={"webshop_order_id": wid, "after_timeout_404": True},
                )
            return False

        order_dict = {}
        if isinstance(get_body, dict):
            order_dict = get_body["Order"] if isinstance(get_body.get("Order"), dict) else get_body
        raw_status = (
            MontaStatusResolver._pick(
                order_dict,
                "DeliveryStatusDescription",
                "deliveryStatusDescription",
                "Status",
                "status",
                "CurrentStatus",
                "currentStatus",
            )
            or ""
        )
        raw_low = raw_status.lower()
        is_already_dead = (
            any(MontaStatusResolver._truthy_flag(order_dict.get(k)) for k in ("Deleted", "IsDeleted", "deleted", "isDeleted", "Cancelled", "Canceled", "IsCancelled", "IsCanceled", "cancelled", "canceled"))
            or ("deleted" in raw_low)
            or ("verwijderd" in raw_low)
            or (MontaStatusNormalizer.group_from_text(raw_status) == "cancelled")
        )
        if is_already_dead:
            self._monta_post_internal_note(
                f"✅ Monta Integration: 5-minute re-check confirmed order {wid} (delivery {self.name}) is already cancelled/deleted in Monta."
            )
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        # Found active in Monta after earlier timeout + 404 -> DELETE it now!
        del_status, del_body = self._monta_send_cancel_request(wid, note="Late cancel after push timeout in Odoo")
        kind, reason = self._monta_classify_cancel_response(del_status, del_body)

        if kind in ("accepted", "not_found"):
            self.sudo().write({"monta_cancel_state": "cancelled", "monta_cancel_error": False})
            self._monta_post_internal_note(
                f"✅ Monta Integration: Late order {wid} (delivery {self.name}) appeared in Monta after earlier push timeout — cancelled in Monta automatically ({reason})."
            )
            if Log is not None:
                try:
                    Log.log_event(
                        name=f"Post-Timeout Late Order Cancelled [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": wid, "status": del_status, "body": del_body},
                        level="info",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
                except Exception:
                    pass
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        if kind in ("not_yet_verified", "transient"):
            prev_reason = (self.monta_cancel_error or "").strip()
            new_reason = (reason or "").strip()
            self.sudo().write({"monta_cancel_error": reason})
            if (not prev_reason) or (prev_reason != new_reason):
                self._monta_post_internal_note(
                    f"⏳ Monta Integration: Late order {wid} (delivery {self.name}) found in Monta after push timeout; DELETE deferred ({reason}) — will retry automatically."
                )
            if Retry is not None:
                Retry.record_failure(
                    picking=self,
                    operation_type="outbound_cancel_verify",
                    monta_ref=wid,
                    error_message=reason,
                    payload={"webshop_order_id": wid, "after_timeout_404": True},
                )
            return False

        # Refused — parcel already being handled even though Odoo cancelled!
        self.sudo().write({"monta_cancel_state": "refused", "monta_cancel_error": reason})
        msg = (
            f"❌ Monta Integration: Late order {wid} (delivery {self.name}) appeared in Monta after push timeout, "
            f"and Monta refused cancellation ({reason})."
        )
        self._monta_post_internal_note(msg)
        if cfg:
            cfg.notify_alert(
                subject=f"Monta Late Cancel Refused: {self.name}",
                body_text=msg,
                target_record=self,
            )
        if Retry is not None:
            Retry.mark_resolved(self, "outbound_cancel_verify")
        return True

    def _monta_handle_status_cancelled_in_monta(self, ref):
        """Called by status sync when Monta reports an open delivery as Cancelled."""
        self.ensure_one()
        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        if self.monta_cancel_state == "pending" or self._monta_has_open_cancel_retry():
            self.with_context(monta_skip_cancel_api=True).action_cancel()
            write_vals = {"monta_cancel_state": "cancelled", "monta_cancel_error": False}
            if self.monta_push_state == "pending":
                write_vals.update({"monta_push_state": "none", "monta_push_next_retry_at": False})
            self.sudo().write(write_vals)
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel")
                Retry.mark_resolved(self, "outbound_push")
            self._monta_post_internal_note(
                f"✅ Monta Integration: Monta status sync confirmed order {ref} is cancelled — delivery {self.name} cancelled in Odoo."
            )
            return True

        # Open delivery cancelled in Monta without pending cancel in Odoo (e.g. outer rollback or Monta Portal cancel)
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        today_wh = self._monta_today_in_warehouse_tz(cfg=cfg)
        if self.monta_last_stock_alert_date != today_wh:
            self.sudo().write({"monta_last_stock_alert_date": today_wh})
            msg = (
                f"⚠️ Monta Integration: Order {ref} is Cancelled in Monta, but delivery {self.name} is still open in Odoo. "
                f"Please cancel delivery {self.name} in Odoo."
            )
            self._monta_post_internal_note(msg)
            if cfg:
                cfg.notify_alert(
                    subject=f"Cancelled in Monta, Still Open in Odoo: {self.name}",
                    body_text=msg,
                    target_record=self,
                )
        return False

    def _monta_handle_cancel_refused_already_shipped(self, ref):
        """Called when Monta already shipped a delivery that was waiting for cancel."""
        self.ensure_one()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        reason = f"Parcel {ref} already shipped in Monta before cancellation completed."
        self.sudo().write({
            "monta_cancel_state": "refused",
            "monta_cancel_error": reason,
        })
        if Retry is not None:
            Retry.mark_resolved(self, "outbound_cancel")
        if self.sale_id and self.sale_id.state == "cancel":
            msg = f"⚠️ Monta Integration: Order is cancelled, but delivery {self.name} still goes out ({reason})"
        else:
            msg = f"❌ Monta Integration: Waiting cancel for {self.name} ({ref}) failed — {reason}"
        self._monta_post_internal_note(msg)
        if cfg:
            cfg.notify_alert(
                subject=f"Monta Cancel Too Late (Shipped): {self.name}",
                body_text=msg,
                target_record=self,
            )
        return True

    def action_cancel(self):
        """
        Ask Monta BEFORE cancelling in Odoo for any outgoing non-BUN delivery that was
        pushed (monta_pushed=True), is pending push (monta_push_state='pending'), or is
        already waiting for cancel (monta_cancel_state='pending').
        Never raises on Monta refusals/errors so scheduled jobs, invoices, and multi-picking
        cancels are never interrupted.
        """
        if self.env.context.get("monta_skip_cancel_api"):
            return super(StockPicking, self).action_cancel()

        postcommit_ids = None
        try:
            postcommit_ids = self.env.cr.postcommit.data.get("monta_postcommit_picking_ids")
        except Exception:
            postcommit_ids = None

        direct_cancel = self.browse()
        monta_pickings = self.browse()

        for picking in self:
            if (
                picking.picking_type_code != "outgoing"
                or picking.monta_bun_import
                or (picking.sale_id and picking.sale_id.monta_bun_import)
                or picking.state in ("done", "cancel")
            ):
                direct_cancel |= picking
                continue

            needs_monta = bool(
                picking.monta_pushed
                or picking.monta_push_state == "pending"
                or picking.monta_cancel_state == "pending"
            )
            if not needs_monta:
                direct_cancel |= picking
                continue

            # Pre-commit cancel (same transaction, e.g. route filter right after action_confirm):
            # no HTTP POST has ever been sent -> dequeue from postcommit and cancel locally with 0 HTTP calls.
            if (
                not picking.monta_pushed
                and picking.monta_push_state == "pending"
                and int(picking.monta_push_attempts or 0) == 0
                and isinstance(postcommit_ids, list)
                and picking.id in postcommit_ids
            ):
                while picking.id in postcommit_ids:
                    postcommit_ids.remove(picking.id)
                picking.sudo().write({
                    "monta_push_state": "none",
                    "monta_push_queued_at": False,
                    "monta_push_next_retry_at": False,
                    "monta_cancel_state": "cancelled",
                })
                direct_cancel |= picking
                continue

            monta_pickings |= picking

        res = True
        if direct_cancel:
            res = super(StockPicking, direct_cancel).action_cancel()

        for picking in monta_pickings:
            try:
                acquired, db_state, db_pushed, db_push_state, db_cancel_state, db_wid, lock_reason = (
                    picking._monta_acquire_picking_cancel_lock(lock_timeout_ms=5000)
                )
                if not acquired:
                    # Correction 1: Lock timeout OR REPEATABLE READ concurrent update ->
                    # do NOT write on picking, queue open outbound_cancel for fresh-cursor cron.
                    picking._monta_queue_cancel_retry_without_picking_write(
                        picking.monta_webshop_order_id, lock_reason or "lock_contention"
                    )
                    continue

                if db_state in ("done", "cancel"):
                    continue

                still_needs_monta = bool(
                    db_pushed
                    or db_push_state == "pending"
                    or db_cancel_state == "pending"
                )
                if not still_needs_monta:
                    super(StockPicking, picking).action_cancel()
                    continue

                webshop_id = (
                    db_wid
                    or picking.monta_webshop_order_id
                    or (picking.sale_id.name if (db_pushed and picking.sale_id) else "")
                    or ""
                ).strip()
                if not webshop_id:
                    picking.sudo().write({"monta_push_state": "none", "monta_cancel_state": "cancelled"})
                    super(StockPicking, picking).action_cancel()
                    continue

                if not picking._monta_try_advisory_xact_lock("monta_push_wid", webshop_id.lower()):
                    picking._monta_queue_cancel_retry_without_picking_write(webshop_id, "advisory_lock_busy")
                    continue

                had_timeout_push = picking._monta_had_timeout_push(
                    db_pushed=db_pushed, db_push_state=db_push_state
                )
                status, body = picking._monta_send_cancel_request(
                    webshop_id, note="Delivery Cancelled in Odoo"
                )
                picking._monta_apply_cancel_outcome(
                    webshop_id=webshop_id,
                    status=status,
                    body=body,
                    had_timeout_push=had_timeout_push,
                    from_retry=False,
                )
            except Exception as exc:
                _logger.exception("[Monta Cancel] Unexpected error cancelling delivery %s: %s", picking.name, exc)
                try:
                    picking._monta_queue_cancel_retry_without_picking_write(
                        picking.monta_webshop_order_id, f"exception: {exc}"
                    )
                except Exception:
                    pass

        return res

    def action_send_renewal_to_monta(self, sale_order=None):
        """Deprecated/Legacy method kept for status button compatibility if needed."""
        return self.with_context(monta_create_delivery=True).action_push_to_monta(sale_order=sale_order)
