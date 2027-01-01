# -*- coding: utf-8 -*-
import json
import logging
import threading
from datetime import timedelta

from odoo import api, fields, models, tools, _

_logger = logging.getLogger(__name__)

_BASE_BACKOFF_MINUTES = 15
_CANCEL_BACKOFF_SCHEDULE_MINUTES = (2, 5, 10, 15, 30, 60)


class MontaConfirmationRetry(models.Model):
    _name = "monta.confirmation.retry"
    _description = "Failed Monta Shipment & Receipt Confirmations (Exponential Back-Off)"
    _order = "last_attempt_at desc, id desc"
    _rec_name = "picking_id"

    picking_id = fields.Many2one(
        "stock.picking",
        string="Picking",
        required=True,
        ondelete="cascade",
        index=True,
    )
    sale_order_id = fields.Many2one(
        "sale.order",
        related="picking_id.sale_id",
        string="Sales Order",
        store=True,
    )
    operation_type = fields.Selection(
        selection=[
            ("outbound_push", "Outbound Order Push"),
            ("outbound_cancel", "Outbound Order Cancellation"),
            ("outbound_cancel_verify", "Post-Timeout Cancel Re-Check"),
            ("shipment_confirm", "Outbound Shipment Validation"),
            ("receipt_confirm", "Inbound Receipt Validation"),
        ],
        string="Operation",
        required=True,
        index=True,
    )
    monta_ref = fields.Char(string="Monta Reference", index=True)
    state = fields.Selection(
        selection=[
            ("pending", "Pending Retry"),
            ("resolved", "Resolved"),
            ("failed_permanent", "Permanent Failure"),
        ],
        string="State",
        default="pending",
        required=True,
        index=True,
    )
    attempt_count = fields.Integer(string="Attempts", default=1)
    max_attempts = fields.Integer(string="Max Attempts", default=6)
    first_failed_at = fields.Datetime(
        string="First Failed At",
        default=fields.Datetime.now,
        required=True,
    )
    last_attempt_at = fields.Datetime(
        string="Last Attempt At",
        default=fields.Datetime.now,
    )
    next_retry_at = fields.Datetime(
        string="Next Retry At",
        index=True,
    )
    resolved_at = fields.Datetime(string="Resolved At")
    last_error = fields.Text(string="Last Error")
    payload_json = fields.Text(string="Retry Context (JSON)")
    waiting_for_lot = fields.Boolean(
        string="Waiting for Lot",
        default=False,
        index=True,
    )

    @api.model
    def _compute_backoff_next_dt(self, attempts, operation_type=None, waiting_for_lot=False):
        if waiting_for_lot:
            # Adjustment 2: waiting-for-lot retries after 1 hour, then every 6 hours
            hours = 1 if int(attempts or 1) <= 1 else 6
            return fields.Datetime.now() + timedelta(hours=hours)
        if operation_type == "outbound_cancel":
            idx = max(0, min(int(attempts or 1) - 1, len(_CANCEL_BACKOFF_SCHEDULE_MINUTES) - 1))
            return fields.Datetime.now() + timedelta(minutes=_CANCEL_BACKOFF_SCHEDULE_MINUTES[idx])
        if operation_type == "outbound_cancel_verify":
            return fields.Datetime.now() + timedelta(minutes=5)
        exponent = max(0, min(int(attempts or 1) - 1, 7))
        delay_mins = _BASE_BACKOFF_MINUTES * (2 ** exponent)
        return fields.Datetime.now() + timedelta(minutes=delay_mins)

    @api.model
    def record_failure(
        self,
        picking,
        operation_type,
        monta_ref,
        error_message,
        payload=None,
        next_retry_at=None,
        skip_alert=False,
        waiting_for_lot=False,
    ):
        """
        Log or increment a failed confirmation/cancellation with exponential back-off.
        Safe to call from inside another failure handler.
        For 'outbound_cancel' (and 'outbound_cancel_verify'): NEVER gives up (never becomes
        'failed_permanent'). After max_attempts (6), alerts ONCE and keeps retrying every 60 min
        until Monta accepts, refuses, or ships the parcel.
        For waiting_for_lot=True: NEVER gives up and NEVER fires hourly alerts; retries after
        1 hour, then every 6 hours (separate from normal retries in process_due_retries).
        """
        if not picking:
            return self.browse()

        now = fields.Datetime.now()
        existing = self.sudo().search([
            ("picking_id", "=", picking.id),
            ("operation_type", "=", operation_type),
            ("state", "in", ("pending", "failed_permanent")),
        ], limit=1)

        is_lot_wait = bool(
            waiting_for_lot or (isinstance(payload, dict) and payload.get("waiting_for_lot"))
        )
        serialized = json.dumps(payload or {}, default=str, ensure_ascii=False)
        never_give_up = is_lot_wait or (operation_type in ("outbound_cancel", "outbound_cancel_verify"))

        if existing:
            new_attempts = existing.attempt_count + 1
            hit_threshold = new_attempts >= existing.max_attempts
            is_perm = False if never_give_up else hit_threshold
            computed_next = (
                next_retry_at
                if next_retry_at is not None
                else (
                    False
                    if is_perm
                    else self._compute_backoff_next_dt(
                        new_attempts, operation_type=operation_type, waiting_for_lot=is_lot_wait
                    )
                )
            )
            vals = {
                "attempt_count": new_attempts,
                "last_attempt_at": now,
                "last_error": error_message,
                "monta_ref": monta_ref or existing.monta_ref,
                "state": "failed_permanent" if is_perm else "pending",
                "next_retry_at": computed_next,
                "waiting_for_lot": is_lot_wait,
            }
            if payload:
                vals["payload_json"] = serialized
            existing.write(vals)

            should_alert = False
            if not skip_alert and not is_lot_wait:
                if never_give_up:
                    # Alert ONCE right when hitting max_attempts (attempt 6), then keep retrying silently every 60 min
                    should_alert = (new_attempts == existing.max_attempts)
                else:
                    should_alert = is_perm

            if should_alert:
                cfg = self.env["monta.config"].sudo().get_singleton()
                if cfg:
                    if never_give_up:
                        cfg.notify_alert(
                            subject=f"Monta Cancel Still Waiting After {new_attempts} Tries: {picking.name}",
                            body_text=(
                                f"Delivery {picking.name} ({monta_ref}) is still waiting for cancel in Monta "
                                f"after {new_attempts} attempts. Odoo will continue retrying every 60 minutes:\n{error_message}"
                            ),
                            target_record=picking,
                        )
                    elif (
                        operation_type == "outbound_push"
                        and getattr(cfg, "enable_error_classification_and_tickets", False)
                        and hasattr(picking, "_monta_create_support_ticket")
                    ):
                        picking._monta_create_support_ticket(
                            kind="push_retry_exhausted",
                            reason=f"Delivery failed to send to Monta after {new_attempts} automatic retries.",
                            action_hint="Check the Monta error on the delivery, fix any issue, and click 'Push to Monta'.",
                            details=error_message,
                        )
                    else:
                        cfg.notify_alert(
                            subject=f"Monta Retry Exhausted: {picking.name} ({operation_type})",
                            body_text=f"Picking {picking.name} ({monta_ref}) failed {new_attempts} times:\n{error_message}",
                            target_record=picking,
                        )
            return existing

        initial_next = (
            next_retry_at
            if next_retry_at is not None
            else self._compute_backoff_next_dt(1, operation_type=operation_type, waiting_for_lot=is_lot_wait)
        )
        return self.sudo().create({
            "picking_id": picking.id,
            "operation_type": operation_type,
            "monta_ref": monta_ref or picking.monta_webshop_order_id or picking.name,
            "state": "pending",
            "attempt_count": 1,
            "first_failed_at": now,
            "last_attempt_at": now,
            "next_retry_at": initial_next,
            "last_error": error_message,
            "payload_json": serialized,
            "waiting_for_lot": is_lot_wait,
        })

    @api.model
    def mark_resolved(self, picking, operation_type):
        if not picking:
            return
        open_recs = self.sudo().search([
            ("picking_id", "=", picking.id),
            ("operation_type", "=", operation_type),
            ("state", "!=", "resolved"),
        ])
        if open_recs:
            open_recs.write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
            })

    def action_retry_now(self):
        """Manual UI trigger to execute retry immediately for selected records."""
        for rec in self:
            rec._execute_single_retry()
        return True

    def _execute_single_retry(self):
        self.ensure_one()
        picking = self.picking_id
        if not picking:
            self.sudo().write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
            })
            return True

        # Never push or cancel a Monta-imported (BUN/Portal) delivery back to Monta
        if self.operation_type in ("outbound_push", "outbound_cancel", "outbound_cancel_verify") and (
            getattr(picking, "monta_bun_import", False)
            or (picking.sale_id and getattr(picking.sale_id, "monta_bun_import", False))
        ):
            self.sudo().write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
            })
            return True

        # Row lock (FOR NO KEY UPDATE SKIP LOCKED): skip without incrementing attempts if another job holds it
        if callable(getattr(picking, "_monta_try_lock_picking_skip_locked", None)):
            if not picking._monta_try_lock_picking_skip_locked():
                _logger.info(
                    "[Monta Retry] Skipping %s for picking %s (locked by another job).",
                    self.operation_type, picking.name,
                )
                return False

        # Post-timeout 404 re-check runs specifically on an ALREADY-CANCELLED picking!
        if self.operation_type == "outbound_cancel_verify":
            try:
                payload = json.loads(self.payload_json or "{}")
            except Exception:
                payload = {}
            try:
                with self.env.cr.savepoint():
                    return bool(picking._monta_execute_cancel_verify_after_timeout(
                        webshop_order_id=self.monta_ref or payload.get("webshop_order_id"),
                        retry_rec=self,
                    ))
            except Exception as exc:
                self.record_failure(
                    picking=picking,
                    operation_type="outbound_cancel_verify",
                    monta_ref=self.monta_ref,
                    error_message=str(exc),
                    payload=payload,
                )
                return False

        if picking.state in ("done", "cancel"):
            self.sudo().write({
                "state": "resolved",
                "resolved_at": fields.Datetime.now(),
                "next_retry_at": False,
            })
            return True

        try:
            payload = json.loads(self.payload_json or "{}")
        except Exception:
            payload = {}

        try:
            with self.env.cr.savepoint():
                if self.operation_type == "outbound_cancel":
                    return bool(picking._monta_execute_pending_cancel_retry(
                        webshop_order_id=self.monta_ref or payload.get("webshop_order_id"),
                        retry_rec=self,
                    ))

                if self.operation_type == "outbound_push":
                    if picking.monta_pushed:
                        self.mark_resolved(picking, "outbound_push")
                        return True
                    prev_attempts = int(self.attempt_count or 0)
                    prev_next = self.next_retry_at
                    ok = picking.with_context(
                        monta_create_delivery=True,
                        monta_push_now=True,
                    ).action_push_to_monta()
                    if ok is True:
                        self.mark_resolved(picking, "outbound_push")
                        return True
                    if picking.monta_push_state == "pending":
                        self.mark_resolved(picking, "outbound_push")
                        return True
                    if self.state != "pending":
                        return False
                    if int(self.attempt_count or 0) == prev_attempts and self.next_retry_at == prev_next:
                        self.record_failure(
                            picking=picking,
                            operation_type="outbound_push",
                            monta_ref=self.monta_ref or picking.monta_webshop_order_id or picking.name,
                            error_message=(
                                getattr(picking, "monta_push_error", False)
                                or self.last_error
                                or f"Delivery {picking.name} could not be sent to Monta."
                            ),
                            payload=payload,
                        )
                    return False

                if self.operation_type == "shipment_confirm":
                    if (
                        not payload.get("use_monta_products")
                        and not self.waiting_for_lot
                        and getattr(picking, "monta_order_changed", False)
                    ):
                        self.mark_resolved(picking, "shipment_confirm")
                        return True
                    prev_attempts = int(self.attempt_count or 0)
                    prev_next = self.next_retry_at
                    if payload.get("use_monta_products"):
                        ok = bool(picking._monta_close_applied_monta_products_waiting_for_lot())
                    elif payload.get("immediate_validate"):
                        ok = bool(picking._monta_auto_validate_immediately())
                    elif payload.get("bun_import") or getattr(picking, "monta_bun_import", False):
                        s_dt = (
                            fields.Datetime.from_string(payload["shipped_dt"])
                            if payload.get("shipped_dt")
                            else getattr(picking, "monta_shipped_at", False)
                        )
                        ok = bool(picking._monta_validate_bun_waiting_for_lot(shipped_dt=s_dt))
                    else:
                        ok = bool(picking._monta_validate_on_shipped_confirmation(
                            webshop_order_id=self.monta_ref,
                            meta=payload.get("meta") or {},
                        ))
                    if ok:
                        self.mark_resolved(picking, "shipment_confirm")
                        return True
                    if (
                        not payload.get("use_monta_products")
                        and not self.waiting_for_lot
                        and getattr(picking, "monta_order_changed", False)
                    ):
                        self.mark_resolved(picking, "shipment_confirm")
                        return True
                    if (
                        self.waiting_for_lot
                        and getattr(picking, "monta_waiting_for_lot", False)
                        and int(self.attempt_count or 0) == prev_attempts
                    ):
                        # Advance retry timer silently (6h) without writing to picking or alerting
                        now = fields.Datetime.now()
                        new_attempts = prev_attempts + 1
                        self.sudo().write({
                            "attempt_count": new_attempts,
                            "last_attempt_at": now,
                            "next_retry_at": self._compute_backoff_next_dt(
                                new_attempts, operation_type=self.operation_type, waiting_for_lot=True
                            ),
                        })
                        return False
                    if (
                        self.state == "pending"
                        and not self.waiting_for_lot
                        and not getattr(picking, "monta_waiting_for_lot", False)
                        and int(self.attempt_count or 0) == prev_attempts
                        and self.next_retry_at == prev_next
                    ):
                        self.record_failure(
                            picking=picking,
                            operation_type="shipment_confirm",
                            monta_ref=self.monta_ref or picking.monta_webshop_order_id or picking.name,
                            error_message=(
                                getattr(picking, "monta_confirm_error", False)
                                or self.last_error
                                or f"Delivery {picking.name} could not be validated."
                            ),
                            payload=payload,
                        )
                    return False

                if self.operation_type == "receipt_confirm":
                    InboundSvc = self.env["monta.inbound.receipt.service"].sudo()
                    cfg = self.env["monta.config"].sudo().get_singleton()
                    company = picking.company_id or InboundSvc._resolve_target_company(cfg)
                    dest_loc = InboundSvc._resolve_monta_dest_location(cfg, company)
                    po = picking.purchase_id

                    raw_items = payload.get("items") or []
                    rebuilt = []
                    seen_ev_ids = set()
                    for it in raw_items:
                        prod = self.env["product.product"].sudo().browse(int(it.get("product_id") or 0))
                        ev_id = int(it.get("event_id") or 0)
                        ev = self.env["monta.inbound.event"].sudo().browse(ev_id) if ev_id else self.env["monta.inbound.event"].browse()
                        if ev_id:
                            if ev_id in seen_ev_ids:
                                continue
                            seen_ev_ids.add(ev_id)
                        rec_dt = (
                            fields.Datetime.from_string(it["received_dt"])
                            if it.get("received_dt")
                            else fields.Datetime.now()
                        )
                        if prod.exists():
                            rebuilt.append({
                                "event": ev,
                                "product": prod,
                                "qty": float(it.get("qty") or 0.0),
                                "received_dt": rec_dt,
                            })
                    # Also include any additional needs_review / to_book events linked to this picking
                    if "monta.inbound.event" in self.env:
                        extra_evs = self.env["monta.inbound.event"].sudo().search([
                            ("picking_id", "=", picking.id),
                            ("state", "in", ("needs_review", "to_book")),
                            ("product_id", "!=", False),
                            ("id", "not in", list(seen_ev_ids)),
                        ], order="monta_inbound_id asc")
                        for ev in extra_evs:
                            seen_ev_ids.add(ev.id)
                            rebuilt.append({
                                "event": ev,
                                "product": ev.product_id,
                                "qty": float(ev.quantity or 0.0),
                                "received_dt": ev.received_at or fields.Datetime.now(),
                            })
                    if not rebuilt:
                        raise ValueError("No valid receipt line items stored for retry.")

                    ok = bool(InboundSvc._apply_grouped_picking_receipt(cfg, company, dest_loc, po, picking, rebuilt))
                    if ok:
                        for it in rebuilt:
                            if it["event"].exists():
                                it["event"].sudo().write({"state": "booked", "note": "Resolved on retry"})
                        self.mark_resolved(picking, "receipt_confirm")
                        return True
                    return False
        except Exception as exc:
            self.record_failure(
                picking=picking,
                operation_type=self.operation_type,
                monta_ref=self.monta_ref,
                error_message=str(exc),
                payload=payload,
            )
            return False
        return False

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
    def process_due_cancel_retries(self, limit=50, allow_commit=False):
        """
        Process due outbound_cancel and outbound_cancel_verify retries (run every 5 min,
        BEFORE pending pushes). Commits after each cancel when allow_commit=True (in cron,
        never in tests) so a later crash does not roll back earlier cancel results.
        """
        now = fields.Datetime.now()
        due = self.sudo().search([
            ("operation_type", "in", ("outbound_cancel", "outbound_cancel_verify")),
            ("state", "=", "pending"),
            "|",
            ("next_retry_at", "=", False),
            ("next_retry_at", "<=", now),
        ], limit=limit, order="next_retry_at asc, id asc")

        can_commit = bool(allow_commit) and not self._monta_in_test_mode()
        resolved = 0
        for rec in due:
            try:
                if rec._execute_single_retry():
                    resolved += 1
                if can_commit:
                    self._monta_commit_cursor()
            except Exception:
                _logger.exception("[Monta Cancel Retry] Unexpected error on retry id=%s", rec.id)
                if can_commit:
                    try:
                        self.env.cr.rollback()
                    except Exception:
                        pass
        if due:
            _logger.info("[Monta Cancel Retry] Processed %d due cancel retries (%d resolved).", len(due), resolved)
        return len(due)

    @api.model
    def process_due_retries(self, limit=50, lot_limit=20, allow_commit=False):
        """
        Adjustment 2: Process normal retries FIRST (up to ``limit``), then at most
        ``lot_limit`` (20) waiting-for-lot retries in one run so waiting-for-lot
        deliveries can never push out real retries.
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        if allow_commit and cfg and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta Retry] Skipping retry cron: shared HTTP 429 cooldown is active.")
            return 0

        now = fields.Datetime.now()
        due_normal = self.sudo().search([
            ("state", "=", "pending"),
            ("waiting_for_lot", "=", False),
            "|",
            ("next_retry_at", "=", False),
            ("next_retry_at", "<=", now),
        ], limit=limit, order="next_retry_at asc, id asc")

        due_lot = self.sudo().search([
            ("state", "=", "pending"),
            ("waiting_for_lot", "=", True),
            "|",
            ("next_retry_at", "=", False),
            ("next_retry_at", "<=", now),
        ], limit=lot_limit, order="next_retry_at asc, id asc")

        can_commit = bool(allow_commit) and not self._monta_in_test_mode()
        resolved = 0
        for rec in list(due_normal) + list(due_lot):
            if allow_commit and cfg and callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
                _logger.info("[Monta Retry] Stopping retry cron early: shared HTTP 429 cooldown became active.")
                break
            try:
                if rec._execute_single_retry():
                    resolved += 1
                if can_commit:
                    self._monta_commit_cursor()
            except Exception:
                _logger.exception("[Monta Retry] Unexpected error on retry id=%s", rec.id)
                if can_commit:
                    try:
                        self.env.cr.rollback()
                    except Exception:
                        pass

        total = len(due_normal) + len(due_lot)
        if total:
            _logger.info(
                "[Monta Retry] Processed %d due retries (%d normal, %d waiting-for-lot; %d resolved).",
                total, len(due_normal), len(due_lot), resolved,
            )
        return total

    @api.model
    def _cron_process_due_retries(self, limit=50, lot_limit=20):
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled:
            return 0
        if callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta Retry Cron] Skipping run: shared HTTP 429 cooldown is active.")
            return 0
        return self.process_due_retries(limit=limit, lot_limit=lot_limit, allow_commit=True)

