# -*- coding: utf-8 -*-
"""
Monta Subscription Renewal - Invoice Post Hook

When Odoo's subscription cron posts a renewal invoice (or checkout posts the
first invoice of a new subscription), this hook creates a new outgoing delivery
and pushes it to Monta.

When monta.config.require_accepted_payment is ON:
  - Automatic renewal runs (marked via sale.order._cron_recurring_create_invoice)
    send coffee only when Mollie charged today with an accepted status
    (open/pending/authorized/paid) and an unused last_payment_id (one payment,
    one delivery), OR when the order has monta_ship_without_mollie=True.
  - First checkout invoices of a new subscription send coffee when backed by a
    payment.transaction in state done/authorized, OR an invoice in payment_state
    paid/in_payment, OR monta_ship_without_mollie=True.
  - All other confirmations (by hand, payment link, portal, Finance correction)
    do not send coffee automatically; qualifying physical-product invoices are
    logged and placed on the "Invoice without coffee" list for staff to trigger
    via the "Send coffee" button.
"""
import logging
from datetime import date, datetime, timedelta, timezone

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError

_logger = logging.getLogger(__name__)


def _monta_post_note_sudo(record, body, subtype_xmlid="mail.mt_note"):
    """Post an internal chatter note with sudo(), preserving the calling user as author, without aborting the tx."""
    if not record:
        return
    user = getattr(record.env, "user", None)
    user_sudo = user.sudo() if user and hasattr(user, "sudo") else user
    partner = getattr(user_sudo, "partner_id", False) if user_sudo else False
    kwargs = {"body": body}
    if subtype_xmlid:
        kwargs["subtype_xmlid"] = subtype_xmlid
    if partner and getattr(partner, "id", False):
        kwargs["author_id"] = partner.id
    try:
        with record.env.cr.savepoint():
            record.sudo().message_post(**kwargs)
    except Exception:
        _logger.exception(
            "[Monta] Failed posting internal note on %s(%s)",
            getattr(record, "_name", "record"),
            getattr(record, "id", "?"),
        )

_ACCEPTED_MOLLIE_RENEWAL_STATUSES = ("open", "pending", "authorized", "paid")
_ACCEPTED_CHECKOUT_TX_STATES = ("done", "authorized")
_ACCEPTED_INVOICE_PAYMENT_STATES = ("paid", "in_payment")
_REQUIRED_MOLLIE_PAYMENT_FIELDS = (
    "last_payment_id",
    "mollie_last_payment_status",
    "mollie_last_charged_date",
)


class AccountMove(models.Model):
    """
    Extends account.move to trigger Monta delivery creation on subscription
    invoice posting, track invoices without coffee, and provide the manual
    "Send coffee" button.

    Deprecated legacy fields kept so existing DB columns don't break.
    """
    _inherit = "account.move"

    monta_renewal_pushed = fields.Boolean(
        string="Pushed to Monta (Deprecated)",
        copy=False,
    )
    monta_renewal_webshop_order_id = fields.Char(
        string="Monta Webshop Order ID (Deprecated)",
        copy=False,
    )
    monta_renewal_last_push = fields.Datetime(
        string="Monta Last Push (Deprecated)",
        copy=False,
    )

    monta_coffee_skipped = fields.Boolean(
        string="Invoice Without Coffee",
        default=False,
        copy=False,
        index=True,
    )
    monta_coffee_skip_reason = fields.Char(
        string="No-Coffee Reason",
        copy=False,
    )
    monta_coffee_skipped_at = fields.Datetime(
        string="Coffee Skipped At",
        copy=False,
        index=True,
    )
    monta_subscription_order_id = fields.Many2one(
        comodel_name="sale.order",
        string="Subscription Order",
        copy=False,
        index=True,
        ondelete="set null",
    )
    monta_renewal_note_keys = fields.Char(
        string="Monta Renewal Note Keys",
        copy=False,
    )
    monta_can_send_coffee = fields.Boolean(
        string="Can Send Coffee",
        compute="_compute_monta_send_coffee_flags",
    )
    monta_send_coffee_as_extra = fields.Boolean(
        string="Send Coffee As Extra (-EXTRA)",
        compute="_compute_monta_send_coffee_flags",
    )

    def _compute_monta_send_coffee_flags(self):
        PickingModel = self.env["stock.picking"]
        for move in self:
            can_send = False
            as_extra = False
            if (
                move.state == "posted"
                and move.move_type == "out_invoice"
                and (move.amount_total or 0.0) > 0
                and getattr(move, "payment_state", "") != "reversed"
                and not (hasattr(move, "reversed_entry_id") and move.reversed_entry_id)
                and not (hasattr(move, "reversal_move_id") and move.reversal_move_id)
                and not (hasattr(move, "debit_origin_id") and move.debit_origin_id)
                and self._monta_invoice_has_physical_products(move)
            ):
                so = self._monta_get_subscription_so(move)
                if (
                    so
                    and not self._monta_find_any_delivery_for_invoice(move, so)
                    and not self._monta_find_first_invoice_unlinked_delivery(move, so)
                ):
                    can_send = True
                    cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
                    if cfg and cfg.use_fixed_renewal_order_id:
                        is_first = PickingModel._monta_is_first_posted_invoice(so, move)
                        period_start = PickingModel._monta_extract_invoice_deferred_start_date(move)
                        if not is_first and not period_start:
                            as_extra = True
            move.monta_can_send_coffee = can_send
            move.monta_send_coffee_as_extra = as_extra

    # -------------------------------------------------------------------------
    # Override _post - hook AFTER Odoo's default posting
    # -------------------------------------------------------------------------

    def _post(self, soft=True):
        """
        Odoo's core invoice posting method - extended for Monta renewals.

        Order of execution:
          1. super()._post(soft=soft) runs first (100% of Odoo's default logic)
          2. Our code runs after, isolated in try/except
          3. Odoo's result is always returned regardless
        """
        # Step 1: Odoo's full default posting runs first
        res = super()._post(soft=soft)

        # Step 2: Create renewal delivery for qualifying invoices.
        # Wrapped in try/except -- any bug here is logged silently and
        # NEVER propagates to affect Odoo's cron or invoice posting.
        try:
            _logger.info("[Monta Invoice Hook] _post triggered for %s invoices.", len(self))
            for move in self:
                _logger.info(
                    "[Monta Invoice Hook] Evaluating invoice %s: state=%s, type=%s, origin=%s",
                    move.name, move.state, move.move_type, move.invoice_origin
                )
                if move.state != "posted":
                    _logger.info("[Monta Invoice Hook] Invoice %s is not posted. Skipping.", move.name)
                    continue
                if move.move_type != "out_invoice":
                    _logger.info("[Monta Invoice Hook] Invoice %s is not out_invoice (type=%s). Skipping.", move.name, move.move_type)
                    continue

                # ── Refund / reversal guards ──────────────────────────────────
                if hasattr(move, 'reversed_entry_id') and move.reversed_entry_id:
                    _logger.info(
                        "[Monta Invoice Hook] Invoice %s is a reversal of %s. Skipping.",
                        move.name, move.reversed_entry_id.name,
                    )
                    continue

                if hasattr(move, 'reversal_move_id') and move.reversal_move_id:
                    _logger.info(
                        "[Monta Invoice Hook] Invoice %s has reversal_move_id (linked to reversal). Skipping.",
                        move.name,
                    )
                    continue

                if hasattr(move, 'debit_origin_id') and move.debit_origin_id:
                    _logger.info(
                        "[Monta Invoice Hook] Invoice %s has debit_origin_id %s. Skipping.",
                        move.name, move.debit_origin_id.name,
                    )
                    continue

                if move.amount_total <= 0:
                    _logger.info(
                        "[Monta Invoice Hook] Invoice %s has amount_total=%.2f (≤ 0). Skipping.",
                        move.name, move.amount_total,
                    )
                    continue

                if self.env.context.get('active_model') == 'account.move.reversal':
                    _logger.info(
                        "[Monta Invoice Hook] Invoice %s created from refund wizard context. Skipping.",
                        move.name,
                    )
                    continue

                # Resolve the linked in-progress subscription SO
                so = self._monta_get_subscription_so(move, log_inactive_sub=True)
                if not so:
                    _logger.info("[Monta Invoice Hook] Invoice %s: Could not resolve a qualifying subscription SO.", move.name)
                    continue

                # Correction 4: An invoice without physical products (only services/fees)
                # never gives a delivery — no log note and never added to the list.
                if not self._monta_invoice_has_physical_products(move):
                    _logger.info(
                        "[Monta Invoice Hook] Invoice %s on SO %s has no physical products — skipping silently.",
                        move.name, so.name,
                    )
                    continue

                cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
                require_payment = bool(cfg and cfg.require_accepted_payment)
                fixed_mode = bool(cfg and cfg.use_fixed_renewal_order_id)
                mollie_payment_id = None

                if not require_payment:
                    # Switch OFF: no Mollie mandate check at all (matches live 1.2.08).
                    if self._monta_renewal_delivery_exists(move, so):
                        _logger.info(
                            "[Monta Invoice Hook] Delivery already exists for invoice %s on SO %s — skipping.",
                            move.name, so.name,
                        )
                        continue
                else:
                    # Switch ON: check existing delivery first (so re-posting an already-delivered
                    # invoice never adds it to "Invoice without coffee").
                    if self._monta_renewal_delivery_exists(move, so):
                        _logger.info(
                            "[Monta Invoice Hook] Delivery already exists for invoice %s on SO %s — skipping.",
                            move.name, so.name,
                        )
                        if move.monta_coffee_skipped:
                            move.sudo().write({
                                "monta_coffee_skipped": False,
                                "monta_coffee_skip_reason": False,
                            })
                        continue

                    ship_without_mollie = bool(getattr(so, "monta_ship_without_mollie", False))
                    is_first_checkout = self._monta_is_first_checkout_invoice(move, so)
                    is_renewal_run = bool(self.env.context.get("monta_renewal_run"))

                    if is_first_checkout:
                        # Change A + Correction 1: First invoice of a new subscription
                        # trusts checkout payment proof (done/authorized tx or paid/in_payment invoice)
                        # without requiring a Mollie mandate yet.
                        if not ship_without_mollie:
                            ok_first, tx_ref, first_reason = self._monta_has_first_delivery_payment_proof(move, so)
                            if not ok_first:
                                self._monta_record_coffee_skipped(move, so, first_reason, cfg)
                                continue
                            mollie_payment_id = tx_ref
                    elif is_renewal_run:
                        # Automatic renewal run: either Ship Without Mollie, or valid mandate +
                        # accepted Mollie charge today + unused last_payment_id (Change B).
                        if not ship_without_mollie:
                            mandate_ok, mandate_reason = self._monta_check_mollie_mandate_detail(so)
                            if not mandate_ok:
                                self._monta_record_coffee_skipped(move, so, mandate_reason, cfg)
                                continue
                            pay_ok, pay_id, pay_reason = self._monta_check_renewal_mollie_payment(move, so, cfg)
                            if not pay_ok:
                                self._monta_record_coffee_skipped(move, so, pay_reason, cfg)
                                continue
                            mollie_payment_id = pay_id
                    else:
                        # Confirmed outside the automatic renewal run (by hand, payment link,
                        # portal non-first, or Finance correction).
                        self._monta_record_coffee_skipped(
                            move,
                            so,
                            "Invoice was confirmed outside the automatic renewal run. "
                            "Use 'Send coffee' if a parcel should be sent.",
                            cfg,
                        )
                        continue

                _logger.info(
                    "[Monta Invoice Hook] Invoice %s posted for SO %s -- creating delivery.",
                    move.name, so.name,
                )

                # Create the delivery and ensure it is pushed (or queued post-commit) to Monta.
                # Use a savepoint ONLY when the Step 2 switch is ON (when OFF, POST runs
                # inside the transaction and rolling back a savepoint after POST would
                # delete a delivery that Monta already accepted).
                try:
                    create_kwargs = {"invoice": move}
                    if mollie_payment_id:
                        create_kwargs["mollie_payment_id"] = mollie_payment_id
                    if fixed_mode:
                        with self.env.cr.savepoint():
                            picking = so._monta_create_subscription_delivery(**create_kwargs)
                            if picking:
                                _logger.info(
                                    "[Monta Invoice Hook] Delivery %s created for SO %s (invoice %s, push_state=%s).",
                                    picking.name, so.name, move.name, picking.monta_push_state,
                                )
                                if (
                                    not picking.monta_pushed
                                    and picking.monta_push_state not in ("pending", "error")
                                ):
                                    _logger.info(
                                        "[Monta Invoice Hook] Delivery %s not yet queued — queueing now.",
                                        picking.name,
                                    )
                                    picking.with_context(monta_create_delivery=True).action_push_to_monta()
                            else:
                                _logger.warning(
                                    "[Monta Invoice Hook] No delivery returned for SO %s invoice %s.",
                                    so.name, move.name,
                                )
                    else:
                        picking = so._monta_create_subscription_delivery(**create_kwargs)
                        if picking:
                            _logger.info(
                                "[Monta Invoice Hook] Delivery %s created for SO %s (invoice %s).",
                                picking.name, so.name, move.name,
                            )
                            if not picking.monta_pushed and picking.monta_push_state != "error":
                                _logger.info(
                                    "[Monta Invoice Hook] Delivery %s not yet pushed — pushing now.",
                                    picking.name,
                                )
                                picking.with_context(monta_create_delivery=True).action_push_to_monta()
                        else:
                            _logger.warning(
                                "[Monta Invoice Hook] No delivery returned for SO %s invoice %s.",
                                so.name, move.name,
                            )
                except Exception as e:
                    _logger.exception(
                        "[Monta Invoice Hook] Error creating renewal delivery for SO %s (invoice %s): %s",
                        so.name, move.name, e,
                    )

        except Exception:
            # Safety net — our code must never crash Odoo's invoice posting
            _logger.exception(
                "[Monta Invoice Hook] Unexpected error — Odoo invoice posting was NOT affected."
            )

        # Step 3: Always return Odoo's result
        return res

    # -------------------------------------------------------------------------
    # Manual "Send coffee" button & "Invoice without coffee" list action
    # -------------------------------------------------------------------------

    def action_monta_send_coffee(self):
        """
        Manual button on a confirmed subscription invoice to create and send one
        coffee delivery to Monta.

        Rules:
          - Internal users only (base.group_user or superuser).
          - Refuses if invoice is not a posted positive non-reversed out_invoice
            with physical products for an active subscription SO.
          - Correction 3: refuses when ANY outgoing delivery (including extra, done,
            or cancelled) already exists for this invoice.
          - Correction 2: when use_fixed_renewal_order_id is ON and this non-first
            invoice has no deferred_start_date, creates the delivery as an extra
            delivery (monta_is_extra_delivery=True, -EXTRA<n>) and sends it.
          - Respects Step 2's same-period check when deferred_start_date is present.
        """
        self.ensure_one()
        move = self

        if (
            hasattr(self.env, "is_superuser")
            and not self.env.is_superuser()
            and hasattr(self.env.user, "has_group")
            and not self.env.user.has_group("base.group_user")
        ):
            raise AccessError(_("Only internal users can send coffee deliveries."))

        if move.state != "posted" or move.move_type != "out_invoice":
            raise UserError(_("Coffee can only be sent for a confirmed customer invoice."))
        if (
            getattr(move, "payment_state", "") == "reversed"
            or (hasattr(move, "reversed_entry_id") and move.reversed_entry_id)
            or (hasattr(move, "reversal_move_id") and move.reversal_move_id)
            or (hasattr(move, "debit_origin_id") and move.debit_origin_id)
            or (move.amount_total or 0.0) <= 0
        ):
            raise UserError(_("Coffee cannot be sent for a reversed, credit, debit, or zero-amount invoice."))

        so = self._monta_get_subscription_so(move)
        if not so:
            raise UserError(
                _("Invoice %s is not linked to an active in-progress subscription order with Monta configured.")
                % move.name
            )

        if not self._monta_invoice_has_physical_products(move):
            raise UserError(
                _("Invoice %s contains no physical products (only services or fees) — no delivery can be created.")
                % move.name
            )

        # Correction 3: Refuse when ANY delivery exists for this invoice (including extra, done, cancelled)
        existing = self._monta_find_any_delivery_for_invoice(move, so)
        if existing:
            raise UserError(
                _(
                    "Delivery %s already exists for invoice %s. "
                    "To send it again, duplicate that delivery and mark it as extra."
                )
                % (existing.name, move.name)
            )

        existing_first = self._monta_find_first_invoice_unlinked_delivery(move, so)
        if existing_first:
            raise UserError(
                _(
                    "Delivery %s already exists for the first invoice %s of order %s. "
                    "To send it again, duplicate that delivery and mark it as extra."
                )
                % (existing_first.name, move.name, so.name)
            )

        cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
        fixed_mode = bool(cfg and cfg.use_fixed_renewal_order_id)
        PickingModel = self.env["stock.picking"]
        is_first_inv = PickingModel._monta_is_first_posted_invoice(so, move)
        period_start = PickingModel._monta_extract_invoice_deferred_start_date(move)

        # Correction 2: Fixed number ON + non-first invoice without deferred_start_date -> -EXTRA
        force_extra = bool(fixed_mode and not is_first_inv and not period_start)

        if fixed_mode and period_start and not force_extra:
            prefix = "Test " if cfg and cfg.is_staging_mode else ""
            so_name = (so.name or "").replace("/", "-")
            target_wid = f"{prefix}{so_name}-{period_start.strftime('%Y%m%d')}" if not is_first_inv else None
            match_id, match_name, match_kind, match_inv = so._monta_find_existing_period_delivery_in_env(
                self.env,
                so.id,
                invoice_id=move.id,
                invoice_name=move.name,
                period_start=period_start,
                target_webshop_id=target_wid,
            )
            if match_id:
                if match_kind == "same_invoice":
                    raise UserError(
                        _(
                            "Delivery %s already exists for invoice %s. "
                            "To send it again, duplicate that delivery and mark it as extra."
                        )
                        % (match_name, move.name)
                    )
                raise UserError(
                    _(
                        "Delivery %s (from %s) already exists for renewal period %s. "
                        "To send it again, duplicate that delivery and mark it as extra."
                    )
                    % (match_name, match_inv or "earlier invoice", period_start)
                )

        existing_picking_ids = set(
            self.env["stock.picking"].sudo().search([
                ("sale_id", "=", so.id),
                ("picking_type_code", "=", "outgoing"),
            ]).ids
        )

        picking = so._monta_create_subscription_delivery(
            invoice=move,
            force_extra_delivery=force_extra,
        )
        if not picking:
            # Concurrent same-period conflict or no valid delivery created
            existing_after = self._monta_find_any_delivery_for_invoice(move, so)
            if existing_after:
                raise UserError(
                    _(
                        "Delivery %s already exists for invoice %s. "
                        "To send it again, duplicate that delivery and mark it as extra."
                    )
                    % (existing_after.name, move.name)
                )
            raise UserError(
                _(
                    "Could not create a delivery for invoice %s (a delivery already exists for this "
                    "renewal period, or no eligible stock lines were found)."
                )
                % move.name
            )

        if picking.id in existing_picking_ids:
            raise UserError(
                _(
                    "Delivery %s already exists for invoice %s. "
                    "To send it again, duplicate that delivery and mark it as extra."
                )
                % (picking.name, move.name)
            )

        if fixed_mode:
            if not picking.monta_pushed and picking.monta_push_state not in ("pending", "error"):
                picking.with_context(monta_create_delivery=True).action_push_to_monta()
        else:
            if not picking.monta_pushed and picking.monta_push_state != "error":
                picking.with_context(monta_create_delivery=True).action_push_to_monta()

        move.sudo().write({
            "monta_coffee_skipped": False,
            "monta_coffee_skip_reason": False,
        })

        user_name = getattr(self.env.user, "name", "") or "staff"
        extra_tag = " as extra delivery (-EXTRA)" if force_extra else ""
        wid_info = f" [{picking.monta_webshop_order_id}]" if picking.monta_webshop_order_id else ""
        note_body = (
            f"☕ Monta Integration: Coffee delivery {picking.name}{wid_info} created manually{extra_tag} "
            f"for invoice {move.name} by {user_name}."
        )
        _monta_post_note_sudo(move, note_body, subtype_xmlid="mail.mt_note")
        _monta_post_note_sudo(so, note_body, subtype_xmlid="mail.mt_note")

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Coffee Delivery Created"),
                "message": _(
                    "Delivery %(picking)s%(wid)s created%(extra)s for invoice %(inv)s.",
                    picking=picking.name,
                    wid=wid_info,
                    extra=extra_tag,
                    inv=move.name,
                ),
                "type": "success",
                "sticky": False,
            },
        }

    @api.model
    def action_open_invoices_without_coffee(self):
        """Open the list of posted subscription invoices that did not trigger a coffee delivery."""
        view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_invoices_without_coffee_list",
            raise_if_not_found=False,
        )
        search_view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_invoices_without_coffee_search",
            raise_if_not_found=False,
        )
        action = {
            "type": "ir.actions.act_window",
            "name": _("Invoice Without Coffee"),
            "res_model": "account.move",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": [
                ("monta_coffee_skipped", "=", True),
                ("state", "=", "posted"),
                ("move_type", "=", "out_invoice"),
                ("payment_state", "!=", "reversed"),
            ],
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------

    @api.model
    def _monta_invoice_has_physical_products(self, move):
        """
        Return True iff the invoice contains at least one physical product line
        with positive quantity — exact same check as _monta_create_subscription_delivery.
        Invoices with only services or fees return False.
        """
        if not move:
            return False
        for line in move.invoice_line_ids:
            product = getattr(line, "product_id", False)
            if not product:
                continue
            if getattr(product, "type", None) not in ("product", "consu"):
                continue
            qty = line.quantity if hasattr(line, "quantity") else getattr(line, "product_uom_qty", 0.0)
            if (qty or 0.0) > 0:
                return True
        return False

    @api.model
    def _monta_get_subscription_so(self, move, log_inactive_sub=False):
        """
        Return the in-progress subscription Sale Order linked to this invoice.
        Returns None if not a qualifying subscription.
        When log_inactive_sub=True (from _post), logs one line in monta.sale.log if a
        subscription with a plan and a physical-product invoice is skipped because
        subscription_state != '3_progress'.
        """
        _logger.info("[Monta Invoice Hook] _monta_get_subscription_so for %s", move.name)

        # 1. Try sale_line_ids
        so = move.invoice_line_ids.mapped("sale_line_ids.order_id")[:1]
        _logger.info("[Monta Invoice Hook] SO from sale_line_ids mapping: %s", so.name if so else "None")

        # 2. Try invoice_origin fallback
        if not so and move.invoice_origin:
            _logger.info("[Monta Invoice Hook] Fallback: Searching SO by origin name '%s'", move.invoice_origin)
            so = self.env["sale.order"].sudo().search([("name", "=", move.invoice_origin)], limit=1)
            _logger.info("[Monta Invoice Hook] Fallback SO found: %s", so.name if so else "None")

        if not so:
            _logger.info("[Monta Invoice Hook] No Sale Order found for invoice %s.", move.name)
            return None

        # Must be an active in-progress subscription SO (do not ship paused/draft/churned subscriptions)
        f = so._fields
        if 'subscription_state' in f:
            sub_state = getattr(so, 'subscription_state', False)
            is_sub = sub_state == '3_progress'
            if not is_sub and log_inactive_sub:
                has_plan = ('plan_id' in f and bool(so.plan_id))
                if (
                    has_plan
                    and not getattr(so, 'monta_bun_import', False)
                    and not (so.name and so.name.startswith("BC"))
                    and self._monta_invoice_has_physical_products(move)
                    and self.env["monta.config"].sudo().get_for_company(so.company_id)
                    and "monta.sale.log" in self.env
                ):
                    try:
                        self.env["monta.sale.log"].sudo().log_event(
                            name=(
                                f"Subscription Invoice Skipped (state={sub_state or 'empty'}) "
                                f"[{so.name} / {move.name}]"
                            ),
                            payload={
                                "sale_order": so.name,
                                "invoice": move.name,
                                "subscription_state": sub_state or "",
                            },
                            level="info",
                            sale_order=so,
                            category="subscription_renewal",
                        )
                    except Exception:
                        _logger.exception(
                            "[Monta Invoice Hook] Failed writing Monta log for inactive subscription SO %s / %s",
                            so.name, move.name,
                        )
        else:
            is_sub = (
                ('plan_id' in f and bool(so.plan_id))
                or ('is_subscription' in f and so.is_subscription)
            )
        if not is_sub:
            _logger.info(
                "[Monta Invoice Hook] SO %s: not an active in-progress subscription — skipping.",
                so.name,
            )
            return None

        if so.monta_bun_import:
            return None

        # Skip BC orders
        if so.name and so.name.startswith("BC"):
            _logger.info("[Monta Invoice Hook] SO %s: Skipping BC order.", so.name)
            return None

        # SO must be confirmed (sale or done)
        if so.state not in ("sale", "done"):
            _logger.info("[Monta Invoice Hook] SO %s: state=%s, not confirmed — skipping.", so.name, so.state)
            return None

        # Monta must be configured for this company
        cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
        if not cfg:
            _logger.info("[Monta Invoice Hook] SO %s: No Monta config for company %s — skipping.", so.name, so.company_id.name)
            return None

        return so

    @api.model
    def _monta_find_any_delivery_for_invoice(self, move, so=None):
        """
        Return ANY outgoing non-BUN stock.picking (open, done, cancelled, OR extra)
        linked to this invoice via monta_renewal_invoice_id or origin.
        """
        if not move:
            return self.env["stock.picking"].browse()

        Picking = self.env["stock.picking"].sudo()
        by_m2o = Picking.search([
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("monta_renewal_invoice_id", "=", move.id),
        ], order="id asc", limit=1)
        if by_m2o:
            return by_m2o

        invoice_ref = move.name or ""
        if so and invoice_ref:
            by_origin = Picking.search([
                ("sale_id", "=", so.id),
                ("picking_type_code", "=", "outgoing"),
                ("monta_bun_import", "=", False),
                ("origin", "like", f"Subscription Renewal - {invoice_ref}"),
            ], order="id asc", limit=1)
            if by_origin:
                return by_origin

        return Picking.browse()

    @api.model
    def _monta_find_first_invoice_unlinked_delivery(self, move, so):
        """
        Safety check for the FIRST posted invoice of a subscription:
        return an outgoing non-BUN delivery of the same order without
        monta_renewal_invoice_id that is sent, pending, or done.
        Later invoices always return an empty recordset.
        """
        Picking = self.env["stock.picking"].sudo()
        if not move or not so:
            return Picking.browse()
        if not self.env["stock.picking"]._monta_is_first_posted_invoice(so, move):
            return Picking.browse()
        candidates = Picking.search([
            ("sale_id", "=", so.id),
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("monta_renewal_invoice_id", "=", False),
        ], order="id asc")
        for p in candidates:
            if (
                p.monta_pushed
                or p.monta_push_state in ("sent", "pending")
                or p.state == "done"
            ):
                return p
        return Picking.browse()

    @api.model
    def _monta_renewal_delivery_exists(self, move, so):
        """
        Duplicate guard -- return True if any invoice-driven delivery
        (open, done, cancelled, or extra) already exists for this invoice.
        """
        existing = self._monta_find_any_delivery_for_invoice(move, so)
        if existing:
            _logger.info(
                "[Monta Invoice Hook] SO %s: delivery %s already exists for invoice %s "
                "-- skipping duplicate.",
                so.name, existing.name, move.name if move else "Renewal",
            )
            return True
        return False

    @api.model
    def _monta_find_delivery_with_payment_id(self, so, payment_id):
        """
        Change B (one payment, one delivery): return any outgoing non-extra delivery
        of this order (any state, including done/cancelled) that already used payment_id.
        """
        clean_id = (payment_id or "").strip()
        if not so or not clean_id:
            return self.env["stock.picking"].browse()
        return self.env["stock.picking"].sudo().search([
            ("sale_id", "=", so.id),
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("monta_is_extra_delivery", "=", False),
            ("monta_mollie_payment_id", "=", clean_id),
        ], order="id asc", limit=1)

    @api.model
    def _monta_is_first_checkout_invoice(self, move, so):
        """
        Change A: Return True iff move is the first (and sole) posted non-reversed
        customer invoice of a brand-new subscription that has no prior Monta-pushed,
        pending, or renewal delivery.
        """
        if not so or not move:
            return False
        PickingModel = self.env["stock.picking"]
        if not PickingModel._monta_is_first_posted_invoice(so, move):
            return False

        posted = so.invoice_ids.filtered(
            lambda inv: inv.move_type == "out_invoice"
            and inv.state == "posted"
            and getattr(inv, "payment_state", "") != "reversed"
            and not (hasattr(inv, "reversal_move_ids") and inv.reversal_move_ids)
        )
        if len(posted) != 1 or posted[0].id != move.id:
            return False

        outgoing = so.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and not p.monta_bun_import
        )
        for p in outgoing:
            if (
                p.monta_pushed
                or p.monta_push_state == "pending"
                or p.monta_renewal_invoice_id
                or "Subscription Renewal" in (p.origin or "")
                or (p.state == "done" and p.monta_webshop_order_id)
            ):
                return False
        return True

    @api.model
    def _monta_has_first_delivery_payment_proof(self, move, so):
        """
        Change A + Correction 1:
        Verify payment proof for the first delivery of a new subscription.
        Accepted proof:
          - A linked payment.transaction on the invoice or order in state
            'done' or 'authorized' (strictly NOT 'pending'), OR
          - Invoice payment_state in ('paid', 'in_payment').
        Returns (ok, payment_ref_or_none, factual_reason_or_none).
        """
        txs = []
        seen_ids = set()
        for owner in (move, so):
            if owner and "transaction_ids" in owner._fields:
                for tx in getattr(owner, "transaction_ids", ()):
                    if tx.id not in seen_ids:
                        seen_ids.add(tx.id)
                        txs.append(tx)

        reused_detail = None
        tx_states = []
        for tx in txs:
            st = (getattr(tx, "state", "") or "").strip().lower()
            if st:
                tx_states.append(st)
            if st in _ACCEPTED_CHECKOUT_TX_STATES:
                tx_ref = (getattr(tx, "provider_reference", "") or "").strip()
                if tx_ref:
                    used = self._monta_find_delivery_with_payment_id(so, tx_ref)
                    if used:
                        reused_detail = (tx_ref, used.name)
                        continue
                    return True, tx_ref, None
                return True, None, None

        inv_pay_state = (getattr(move, "payment_state", "") or "").strip().lower()
        if inv_pay_state in _ACCEPTED_INVOICE_PAYMENT_STATES:
            if reused_detail:
                return (
                    False,
                    None,
                    f"Checkout payment {reused_detail[0]} was already used for delivery {reused_detail[1]}.",
                )
            return True, None, None

        if reused_detail:
            return (
                False,
                None,
                f"Checkout payment {reused_detail[0]} was already used for delivery {reused_detail[1]}.",
            )

        if tx_states:
            unique_states = ", ".join(sorted(set(tx_states)))
            return (
                False,
                None,
                f"First subscription invoice has no confirmed checkout payment "
                f"(invoice payment status: {inv_pay_state or 'not_paid'}; transaction state: {unique_states}).",
            )
        return (
            False,
            None,
            f"First subscription invoice has no confirmed checkout payment "
            f"(invoice payment status: {inv_pay_state or 'not_paid'}; no done or authorized transaction).",
        )

    @api.model
    def _monta_valid_mollie_charge_dates(self, cfg=None, now=None):
        """
        Compute the set of accepted 'today' dates for mollie_last_charged_date:
          - Current UTC date and current warehouse TZ date (Europe/Amsterdam).
          - Run-start UTC date and warehouse TZ date (if cron started before midnight).
          - 60-minute post-midnight rollover grace (00:00-00:59 in UTC or warehouse TZ)
            covering the Monta-before-Mollie load order where Mollie charged at 23:58
            and entered super() at 00:02.
        """
        PickingModel = self.env["stock.picking"]
        now_dt = now or fields.Datetime.now()
        if isinstance(now_dt, str):
            now_dt = fields.Datetime.from_string(now_dt)

        tz = PickingModel._monta_get_warehouse_tz(cfg=cfg)
        valid_dates = set()

        def _add_dt(dt_val, allow_midnight_grace=False):
            utc_dt = dt_val.replace(tzinfo=timezone.utc) if dt_val.tzinfo is None else dt_val.astimezone(timezone.utc)
            local_dt = utc_dt.astimezone(tz)
            valid_dates.add(utc_dt.date())
            valid_dates.add(local_dt.date())
            if allow_midnight_grace:
                if utc_dt.hour == 0:
                    valid_dates.add(utc_dt.date() - timedelta(days=1))
                if local_dt.hour == 0:
                    valid_dates.add(local_dt.date() - timedelta(days=1))

        _add_dt(now_dt, allow_midnight_grace=True)

        run_started = self.env.context.get("monta_renewal_run_started_utc")
        if run_started:
            if isinstance(run_started, str):
                run_started = fields.Datetime.from_string(run_started)
            if isinstance(run_started, datetime):
                _add_dt(run_started, allow_midnight_grace=False)

        return valid_dates, tz

    @api.model
    def _monta_check_renewal_mollie_payment(self, move, so, cfg=None, now=None):
        """
        Verify that the Mollie module charged this order today with an accepted
        status and an unused last_payment_id (Change B + Correction 5).

        Fails CLOSED if Mollie or any required field is missing on sale.order.
        Returns (ok, payment_id_or_none, factual_reason_or_none).
        """
        missing_fields = [f for f in _REQUIRED_MOLLIE_PAYMENT_FIELDS if f not in so._fields]
        if missing_fields:
            reason = f"Mollie payment field(s) missing on sale.order ({', '.join(missing_fields)})."
            if "monta.sale.log" in self.env:
                try:
                    self.env["monta.sale.log"].sudo().log_event(
                        name=f"Missing Mollie Payment Fields [{so.name}]",
                        payload={"sale_order": so.name, "invoice": move.name, "missing_fields": missing_fields},
                        level="error",
                        sale_order=so,
                        category="mollie_payment_check",
                    )
                except Exception:
                    pass
            return False, None, reason

        raw_date = getattr(so, "mollie_last_charged_date", False)
        status = (getattr(so, "mollie_last_payment_status", "") or "").strip().lower()
        payment_id = (getattr(so, "last_payment_id", "") or "").strip()

        valid_dates, tz = self._monta_valid_mollie_charge_dates(cfg=cfg, now=now)

        if not raw_date:
            return False, None, "No Mollie charge today (no previous Mollie charge recorded on this order)."

        # Normalise Date / Datetime / string safely
        candidate_dates = set()
        date_str = ""
        parsed = raw_date
        if isinstance(raw_date, str):
            try:
                parsed = fields.Datetime.from_string(raw_date) if len(raw_date) > 10 else fields.Date.from_string(raw_date)
            except Exception:
                parsed = raw_date

        if isinstance(parsed, datetime):
            utc_d = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
            local_d = utc_d.astimezone(tz)
            candidate_dates.add(utc_d.date())
            candidate_dates.add(local_d.date())
            date_str = local_d.date().isoformat()
        elif isinstance(parsed, date):
            candidate_dates.add(parsed)
            date_str = parsed.isoformat()
        else:
            date_str = str(raw_date)

        if not (candidate_dates & valid_dates):
            # Correction 5: Factual reason with actual date & status — never claim "payment refused"
            return (
                False,
                None,
                f"No Mollie charge today. Last charge: {date_str}, {status or 'no status'}.",
            )

        if status not in _ACCEPTED_MOLLIE_RENEWAL_STATUSES:
            return (
                False,
                None,
                f"Mollie charge today ({date_str}) has unaccepted status: {status or 'empty'}.",
            )

        if not payment_id:
            return (
                False,
                None,
                f"Mollie charge today ({date_str}, {status}) has no payment ID (last_payment_id is empty).",
            )

        used = self._monta_find_delivery_with_payment_id(so, payment_id)
        if used:
            return (
                False,
                None,
                f"Mollie payment {payment_id} ({date_str}, {status}) was already used for delivery {used.name}.",
            )

        return True, payment_id, None

    @api.model
    def _monta_record_coffee_skipped(self, move, so, reason, cfg=None):
        """
        Post a factual internal log note (never emailing customers) on the invoice
        and sale order, and place the invoice on the "Invoice without coffee" list
        unless it predates cfg.require_accepted_payment_since.
        """
        _logger.info(
            "[Monta Invoice Hook] Invoice %s on SO %s skipped — %s",
            move.name, so.name, reason,
        )
        note_body = f"ℹ️ Monta Integration: No coffee delivery created for invoice {move.name}. {reason}"
        _monta_post_note_sudo(move, note_body, subtype_xmlid="mail.mt_note")
        _monta_post_note_sudo(so, note_body, subtype_xmlid="mail.mt_note")

        # Keep historical pre-Step-4 invoices off the list even if Finance resets one to draft later
        baseline = cfg.require_accepted_payment_since if cfg else False
        if baseline and move.create_date:
            if isinstance(baseline, str):
                baseline = fields.Datetime.from_string(baseline)
            inv_created = (
                fields.Datetime.from_string(move.create_date)
                if isinstance(move.create_date, str)
                else move.create_date
            )
            if inv_created < baseline:
                _logger.info(
                    "[Monta Invoice Hook] Invoice %s predates require_accepted_payment_since (%s) — "
                    "not added to 'Invoice without coffee' list.",
                    move.name, baseline,
                )
                return

        move.sudo().write({
            "monta_coffee_skipped": True,
            "monta_coffee_skip_reason": reason,
            "monta_coffee_skipped_at": fields.Datetime.now(),
            "monta_subscription_order_id": so.id,
        })

    @api.model
    def _monta_check_mollie_mandate_detail(self, so):
        """
        Return (ok, reason_str) for Mollie mandate validation.
        Skips when so.monta_ship_without_mollie is True, or when Mollie mandate
        fields are not installed on this instance.
        """
        if getattr(so, "monta_ship_without_mollie", False):
            return True, None

        partner = so.partner_id
        mollie_installed = (
            ("mollie_customer_id" in partner._fields if partner else False)
            or "mollie_customer_id" in so._fields
        )
        if not mollie_installed:
            return True, None

        mollie_cust = (
            (getattr(partner, "mollie_customer_id", False) if partner else False)
            or getattr(so, "mollie_customer_id", False)
        )
        mollie_mandate = (
            (getattr(partner, "mollie_mandate_id", False) if partner else False)
            or getattr(so, "mollie_mandate_id", False)
        )
        mollie_status = (
            (getattr(partner, "mollie_mandate_status", "") if partner else "")
            or getattr(so, "mollie_mandate_status", "")
        )

        if not mollie_cust:
            _logger.info("[Monta Invoice Hook] SO %s: No Mollie Customer ID.", so.name)
            return False, "No valid Mollie mandate on order/customer (missing Mollie Customer ID)."
        if not mollie_mandate:
            _logger.info("[Monta Invoice Hook] SO %s: No Mollie Mandate ID.", so.name)
            return False, "No valid Mollie mandate on order/customer (missing Mollie Mandate ID)."
        if mollie_status != "valid":
            _logger.info(
                "[Monta Invoice Hook] SO %s: Mandate status '%s' != 'valid'.",
                so.name, mollie_status,
            )
            return (
                False,
                f"No valid Mollie mandate on order/customer (mandate status: {mollie_status or 'empty'}).",
            )

        return True, None

    @api.model
    def _monta_has_valid_mollie_mandate(self, so):
        """
        Return True if the customer has a valid Mollie mandate (or monta_ship_without_mollie is True,
        or Mollie mandate fields are not installed on this instance).
        """
        ok, _reason = self._monta_check_mollie_mandate_detail(so)
        return ok
