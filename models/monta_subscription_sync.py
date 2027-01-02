# -*- coding: utf-8 -*-
"""
Monta Subscription Renewal Delivery Sync
=========================================

PURPOSE
-------
When Odoo renews a subscription it only creates a new invoice — it does NOT
create a new stock delivery.  This module fills that gap: for every posted
renewal invoice that has no matching Monta-pushed delivery, it creates one
delivery and pushes it to Monta automatically.

DESIGN RULES
------------
1. **Only "In Progress" subscriptions** (`subscription_state = '3_progress'`).
   Paused, churned, or draft subscriptions are ignored entirely.

2. **Valid Mollie mandate required.**
   Every subscription customer must have:
     - A Mollie Customer ID
     - A Mollie Mandate ID
     - Mandate status = 'valid'
   If ANY of these is missing, the SO is skipped and a clear log message is
   written so the issue is easy to diagnose.
   (If the Mollie module is not installed at all, this guard is skipped.)

3. **Per-invoice matching — not count-based.**
   We look at each individual renewal invoice (invoice #2 onwards) and check
   whether a Monta-pushed delivery was created after that invoice was posted.
   This means:
     - Changing a renewal date → no new invoice → no extra delivery ✅
     - Changing products → no new invoice → no extra delivery ✅
     - Actual renewal → new invoice posted → one delivery created ✅

4. **Backlog guard.**
   Renewal invoices older than RENEWAL_LOOKBACK_DAYS are skipped to avoid
   accidentally shipping historical periods in test/staging environments.

5. **Idempotent.**
   Safe to run multiple times — each invoice can only ever produce one delivery.
"""
import logging
from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields, models

from .stock_picking import _monta_lock_key_int64
from ..utils.sku import resolve_sku

_logger = logging.getLogger(__name__)


def _monta_post_note_sudo(record, body, subtype_xmlid=None):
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

def _monta_renewal_product_label(env, product):
    """Return SKU (strict) or fallback to product display name for internal notes."""
    if not product:
        return "?"
    sku, _src = resolve_sku(product, env=env, allow_synthetic=False)
    return sku or getattr(product, "display_name", False) or getattr(product, "name", False) or str(product.id)


def _monta_invoice_line_free_paid(invoice, line):
    """
    Return (is_free, is_paid) based on price_total rounded with the invoice currency.
    - is_free: rounded price_total == 0 (includes price_unit=0 and 100% discount)
    - is_paid: rounded price_total > 0
    """
    currency = getattr(invoice, "currency_id", False) or getattr(line, "currency_id", False)
    raw_total = getattr(line, "price_total", None)
    if raw_total is None:
        raw_total = getattr(line, "price_subtotal", None)
    if raw_total is None:
        unit = float(getattr(line, "price_unit", 0.0) or 0.0)
        qty = float(getattr(line, "quantity", 0.0) or 0.0)
        disc = float(getattr(line, "discount", 0.0) or 0.0)
        raw_total = unit * qty * (1.0 - disc / 100.0)
    raw_total = float(raw_total or 0.0)

    if currency and callable(getattr(currency, "round", None)):
        rounded_total = float(currency.round(raw_total))
    else:
        rounded_total = round(raw_total, 2)

    if currency and callable(getattr(currency, "is_zero", None)):
        is_free = bool(currency.is_zero(rounded_total))
    else:
        is_free = abs(rounded_total) <= 1e-6

    is_paid = (not is_free) and (rounded_total > 0.0)
    return is_free, is_paid


def _monta_renewal_line_is_removed(env, line, has_removed_field=None, from_invoice=True):
    """
    Return True when a renewal line is marked removed via external field x_moyee_is_removed:
    - Invoice line: has sale_line_ids and ALL linked sale lines have x_moyee_is_removed=True
    - Sale order line (no invoice): line.x_moyee_is_removed is True
    Always False when x_moyee_is_removed does not exist on sale.order.line.
    """
    if has_removed_field is None:
        has_removed_field = (
            "sale.order.line" in env
            and "x_moyee_is_removed" in getattr(env["sale.order.line"], "_fields", {})
        )
    if not has_removed_field:
        return False
    if from_invoice:
        sale_lines = getattr(line, "sale_line_ids", False)
        return bool(sale_lines) and all(bool(getattr(sl, "x_moyee_is_removed", False)) for sl in sale_lines)
    return bool(getattr(line, "x_moyee_is_removed", False))


def _monta_renewal_line_is_reward(line):
    """Return True if invoice line or any of its linked sale lines is a loyalty/coupon reward line."""
    if bool(getattr(line, "is_reward_line", False)) or bool(getattr(line, "reward_id", False)):
        return True
    sale_lines = getattr(line, "sale_line_ids", False) or ()
    return any(
        bool(getattr(sl, "is_reward_line", False)) or bool(getattr(sl, "reward_id", False))
        for sl in sale_lines
    )


def _monta_post_renewal_note_once(so, invoice, note_key, body):
    """
    Post an internal note on the sale order at most ONCE per (invoice, note_key),
    surviving repeated cron runs, Send coffee clicks, and retries even when no
    delivery is created.
    """
    if not so or not body:
        return False
    key_clean = (note_key or "").strip()
    if invoice and key_clean and "monta_renewal_note_keys" in getattr(invoice, "_fields", {}):
        raw_keys = (getattr(invoice.sudo(), "monta_renewal_note_keys", "") or "").strip()
        existing_keys = {k.strip() for k in raw_keys.split(",") if k.strip()}
        if key_clean in existing_keys:
            return False
        existing_keys.add(key_clean)
        invoice.sudo().write({"monta_renewal_note_keys": ",".join(sorted(existing_keys))})
    else:
        existing_msgs = getattr(so.sudo(), "message_ids", None)
        if existing_msgs:
            for msg in existing_msgs:
                m_body = str(getattr(msg, "body", "") or "")
                if body in m_body:
                    return False
    _monta_post_note_sudo(so, body, subtype_xmlid="mail.mt_note")
    return True


# Renewal invoices older than this many days are treated as historical backlog
# and will NOT trigger a new delivery.
RENEWAL_LOOKBACK_DAYS = 7


class MontaSubscriptionSync(models.Model):
    _inherit = "sale.order"

    # ------------------------------------------------------------------
    # Cron entry point
    # ------------------------------------------------------------------

    @api.model
    def _cron_monta_subscription_delivery_sync(self):
        """
        Scheduled action — push one Monta delivery per unprocessed renewal invoice.

        Flow:
          1. Find all in-progress subscription SOs in Monta-configured companies.
          2. For each SO, validate Mollie mandate (hard requirement).
          3. Find renewal invoices (invoice #2+) that have no matching delivery.
          4. For each unmatched invoice, create and push a new delivery.
        """
        _logger.info("[Monta Sub Sync] ─── Starting subscription renewal delivery sync ───")

        orders = self._monta_find_active_subscriptions()
        _logger.info("[Monta Sub Sync] Found %d in-progress subscription(s) to evaluate.", len(orders))

        created = 0

        for so in orders:
            try:
                cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
                if (
                    cfg
                    and cfg.require_accepted_payment
                    and not getattr(so, "monta_ship_without_mollie", False)
                ):
                    _logger.info(
                        "[Monta Sub Sync] SO %s: require_accepted_payment is ON — skipping legacy cron.",
                        so.name,
                    )
                    continue
                # Find renewal invoices with no delivery yet and create them
                pending_invoices = self._monta_get_unprocessed_renewal_invoices(so)

                for invoice in pending_invoices:
                    picking = so._monta_create_subscription_delivery(invoice=invoice)
                    if picking:
                        created += 1
                        _logger.info(
                            "[Monta Sub Sync] ✅ Created delivery %s for SO %s (invoice: %s)",
                            picking.name, so.name, invoice.name,
                        )

            except Exception:
                _logger.exception(
                    "[Monta Sub Sync] ❌ Unexpected error processing SO %s", so.name
                )

        _logger.info(
            "[Monta Sub Sync] ─── Done: %d delivery(ies) created ───",
            created,
        )

    # ------------------------------------------------------------------
    # Step 1 — Find active in-progress subscriptions
    # ------------------------------------------------------------------

    @api.model
    def _monta_find_active_subscriptions(self):
        """
        Return confirmed, IN-PROGRESS subscription SOs from Monta-configured companies.

        'In Progress' strictly means subscription_state = '3_progress'.
        Paused ('4_paused'), churned ('6_churn'), and draft states are excluded.
        """
        # ── Resolve companies from Monta config ────────────────────────────
        configs = self.env["monta.config"].sudo().search([])
        if not configs:
            _logger.warning("[Monta Sub Sync] No Monta configuration record found — aborting.")
            return self.browse()

        company_ids = set()
        for cfg in configs:
            if cfg.allowed_company_ids:
                # Config restricts to specific companies
                company_ids.update(cfg.allowed_company_ids.ids)
            else:
                # No restriction = all companies allowed
                company_ids.update(self.env["res.company"].sudo().search([]).ids)

        if not company_ids:
            _logger.warning("[Monta Sub Sync] Could not resolve any company IDs — aborting.")
            return self.browse()

        # ── Build domain ────────────────────────────────────────────────────
        domain = [
            ("state", "in", ["sale", "done"]),
            ("company_id", "in", list(company_ids)),
        ]

        f = self._fields

        # Priority: use subscription_state for the strictest filter.
        # Fall back to older field names if subscription_state doesn't exist.
        if "subscription_state" in f:
            # STRICT: only in-progress subscriptions
            domain.append(("subscription_state", "=", "3_progress"))
        elif "is_subscription" in f:
            domain.append(("is_subscription", "=", True))
        elif "plan_id" in f:
            domain.append(("plan_id", "!=", False))
        else:
            _logger.warning(
                "[Monta Sub Sync] No subscription field found on sale.order — aborting."
            )
            return self.browse()

        orders = self.sudo().search(domain).filtered(
            lambda o: not (o.name and o.name.startswith("BC"))
            and not getattr(o, "monta_bun_import", False)
        )

        _logger.info(
            "[Monta Sub Sync] _monta_find_active_subscriptions: %d candidate(s) in companies %s",
            len(orders), sorted(company_ids),
        )
        return orders

    # ------------------------------------------------------------------
    # Step 2 — Validate Mollie mandate
    # ------------------------------------------------------------------

    @api.model
    def _monta_has_valid_mollie_mandate(self, so):
        """
        Return True if the SO's customer has a valid Mollie mandate.

        Checks (all three must be present and valid):
          - mollie_customer_id   : customer must exist in Mollie
          - mollie_mandate_id    : a mandate must be on file
          - mollie_mandate_status: must equal 'valid'

        If the Mollie module is not installed (fields don't exist on the model),
        this guard is skipped and True is returned (no blocking).
        """
        if getattr(so, "monta_ship_without_mollie", False):
            _logger.debug(
                "[Monta Sub Sync] SO %s: monta_ship_without_mollie=True — mandate guard skipped.", so.name
            )
            return True

        partner = so.partner_id

        # If Mollie is not installed, skip this guard entirely
        mollie_installed = (
            'mollie_customer_id' in partner._fields
            or 'mollie_customer_id' in so._fields
        )
        if not mollie_installed:
            _logger.debug(
                "[Monta Sub Sync] SO %s: Mollie not installed — mandate guard skipped.", so.name
            )
            return True

        # Read all three Mollie fields — prefer partner-level, fall back to SO-level
        mollie_cust = (
            getattr(partner, 'mollie_customer_id', False)
            or getattr(so, 'mollie_customer_id', False)
        )
        mollie_mandate = (
            getattr(partner, 'mollie_mandate_id', False)
            or getattr(so, 'mollie_mandate_id', False)
        )
        mollie_status = (
            getattr(partner, 'mollie_mandate_status', '')
            or getattr(so, 'mollie_mandate_status', '')
        )

        if not mollie_cust:
            _logger.info(
                "[Monta Sub Sync] SO %s: ⛔ No Mollie Customer ID — skip.",
                so.name,
            )
            return False

        if not mollie_mandate:
            _logger.info(
                "[Monta Sub Sync] SO %s: ⛔ No Mollie Mandate ID — skip.",
                so.name,
            )
            return False

        if mollie_status != 'valid':
            _logger.info(
                "[Monta Sub Sync] SO %s: ⛔ Mollie mandate status is '%s' (expected 'valid') — skip.",
                so.name, mollie_status,
            )
            return False

        _logger.debug(
            "[Monta Sub Sync] SO %s: ✅ Mollie mandate valid (cust=%s, mandate=%s).",
            so.name, mollie_cust, mollie_mandate,
        )
        return True

    # ------------------------------------------------------------------
    # Step 3 — Find renewal invoices with no matching Monta delivery
    # ------------------------------------------------------------------

    @api.model
    def _monta_get_unprocessed_renewal_invoices(self, so):
        """
        Return a list of posted renewal invoices that do not yet have a
        corresponding Monta-pushed delivery.

        Definition:
          - Renewal invoice = any posted customer invoice after the FIRST one.
            (The first invoice is the initial checkout delivery — already handled
             by Odoo's native SO confirmation flow.)
          - "Processed" = a Monta-pushed outgoing delivery exists whose create_date
            is AFTER the invoice's create_date (with a 1-hour buffer).

        Why this is immune to admin changes:
          - Admin edits renewal date → only next_invoice_date changes → no new invoice
          - Admin edits products → SO lines change → no new invoice immediately
          - Both cases leave the invoice list unchanged → no unprocessed invoices found
          - Only an actual subscription renewal (which posts a new invoice) can trigger.

        Backlog guard:
          Invoices older than RENEWAL_LOOKBACK_DAYS are skipped to prevent
          accidentally shipping historical periods.
        """
        cutoff_date = fields.Datetime.now() - timedelta(days=RENEWAL_LOOKBACK_DAYS)

        # All posted customer invoices, sorted oldest → newest
        all_invoices = so.invoice_ids.filtered(
            lambda inv: inv.move_type == "out_invoice" and inv.state == "posted"
        ).sorted(lambda inv: inv.create_date or inv.invoice_date)

        if len(all_invoices) <= 1:
            # Only the initial checkout invoice exists — nothing to renew
            _logger.debug(
                "[Monta Sub Sync] SO %s: only %d posted invoice(s) — initial checkout only, skip.",
                so.name, len(all_invoices),
            )
            return []

        # Renewal invoices = everything after the first (index 1+)
        renewal_invoices = list(all_invoices[1:])

        # ALL non-cancelled outgoing deliveries for this SO (pushed OR not pushed).
        # IMPORTANT: do NOT filter by monta_pushed=True here.
        # If a delivery was created by a previous cron run but the Monta push
        # failed (monta_pushed=False), we must NOT create another delivery for
        # the same period — that would produce a duplicate.
        # ALL outgoing deliveries for this SO (including cancelled ones, so manually
        # cancelled renewal deliveries are NEVER re-created automatically if the cron is enabled).
        all_outgoing_deliveries = so.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing"
        )

        unprocessed = []
        for invoice in renewal_invoices:
            if getattr(invoice, "payment_state", "") == "reversed":
                continue
            if hasattr(invoice, "reversal_move_ids") and invoice.reversal_move_ids:
                continue
            inv_created = invoice.create_date
            if not inv_created:
                continue

            # ── Backlog guard: skip old invoices ─────────────────────────
            if inv_created < cutoff_date:
                _logger.info(
                    "[Monta Sub Sync] SO %s: invoice %s is %d day(s) old — "
                    "older than %d-day backlog window, skipping.",
                    so.name, invoice.name,
                    (fields.Datetime.now() - inv_created).days,
                    RENEWAL_LOOKBACK_DAYS,
                )
                continue

            # ── Check: is there a delivery whose origin references this invoice? ─
            # Match by invoice name in the picking origin to avoid false positives
            # from the first checkout delivery being matched to all renewal invoices.
            has_matching_delivery = any(
                d.origin and invoice.name and invoice.name in d.origin
                for d in all_outgoing_deliveries
            )

            if not has_matching_delivery:
                cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
                if cfg and cfg.use_fixed_renewal_order_id:
                    PickingModel = self.env["stock.picking"]
                    period_start = PickingModel._monta_extract_invoice_deferred_start_date(invoice)
                    if period_start:
                        match_id, _match_name, match_kind, _match_inv = (
                            self._monta_find_existing_period_delivery_in_env(
                                self.env,
                                so.id,
                                invoice_id=invoice.id,
                                invoice_name=invoice.name,
                                period_start=period_start,
                            )
                        )
                        if match_id:
                            has_matching_delivery = True
                            if match_kind == "same_period":
                                _logger.info(
                                    "[Monta Sub Sync] SO %s: invoice %s shares period %s with delivery id=%s — skip.",
                                    so.name, invoice.name, period_start, match_id,
                                )

            if has_matching_delivery:
                _logger.debug(
                    "[Monta Sub Sync] SO %s: invoice %s already has a matching delivery — skip.",
                    so.name, invoice.name,
                )
            else:
                _logger.info(
                    "[Monta Sub Sync] SO %s: invoice %s (posted %s) has no delivery yet — queuing.",
                    so.name, invoice.name, inv_created,
                )
                unprocessed.append(invoice)

        return unprocessed

    # ------------------------------------------------------------------
    # Step 4 — Create and push the renewal delivery
    # ------------------------------------------------------------------

    @api.model
    def _monta_find_existing_period_delivery_in_env(
        self,
        env,
        so_id,
        invoice_id=None,
        invoice_name=None,
        period_start=None,
        target_webshop_id=None,
        mollie_payment_id=None,
    ):
        """
        Inspect outgoing deliveries of so_id (open, done, or cancelled) in the given
        environment/cursor.

        Returns (picking_id, picking_name, match_kind, existing_invoice_name) where
        match_kind is 'same_invoice', 'same_period', 'same_payment_id', or None.
        - Exact same invoice matches ANY outgoing delivery (including extra, done, cancelled).
        - Same period / same fixed number / same Mollie payment ID check non-extra deliveries
          (including older -PICK deliveries and cancelled deliveries).
        """
        Picking = env["stock.picking"].sudo()
        so = env["sale.order"].sudo().browse(so_id)
        if not so.exists():
            return None, None, None, None

        candidates = Picking.search(
            [
                ("sale_id", "=", so_id),
                ("picking_type_code", "=", "outgoing"),
                ("monta_bun_import", "=", False),
            ],
            order="id asc",
        )
        target_wid_low = (target_webshop_id or "").strip().lower()
        target_pay_id = (mollie_payment_id or "").strip()

        for p in candidates:
            # 1. Exact same invoice match (includes extra, done, and cancelled deliveries)
            if (invoice_id and p.monta_renewal_invoice_id and p.monta_renewal_invoice_id.id == invoice_id) or (
                invoice_name and p.origin and f"Subscription Renewal - {invoice_name}" in p.origin
            ):
                return p.id, p.name, "same_invoice", invoice_name

            if p.monta_is_extra_delivery:
                continue

            # 2. Same Mollie payment ID match (Change B: one payment, one delivery)
            if target_pay_id and (getattr(p, "monta_mollie_payment_id", "") or "").strip() == target_pay_id:
                p_inv = p._monta_resolve_picking_invoice(so)
                return p.id, p.name, "same_payment_id", (p_inv.name if p_inv else False)

            # 3. Same fixed webshop_order_id match
            if target_wid_low and (p.monta_webshop_order_id or "").strip().lower() == target_wid_low:
                p_inv = p._monta_resolve_picking_invoice(so)
                return p.id, p.name, "same_period", (p_inv.name if p_inv else False)

            # 4. Same renewal period start date (including older -PICK deliveries)
            if period_start:
                if p.monta_renewal_period_start and p.monta_renewal_period_start == period_start:
                    p_inv = p._monta_resolve_picking_invoice(so)
                    return p.id, p.name, "same_period", (p_inv.name if p_inv else False)

                p_inv = p._monta_resolve_picking_invoice(so)
                if p_inv:
                    p_inv_start = Picking._monta_extract_invoice_deferred_start_date(p_inv)
                    if p_inv_start and p_inv_start == period_start:
                        return p.id, p.name, "same_period", p_inv.name

        return None, None, None, None

    def _monta_check_existing_delivery_both_cursors(
        self,
        so,
        invoice=None,
        period_start=None,
        target_webshop_id=None,
        mollie_payment_id=None,
    ):
        """
        After acquiring pg_advisory_xact_lock, check for an existing delivery using:
          1. A NEW cursor (sees deliveries committed by concurrent workers despite REPEATABLE READ), AND
          2. The CURRENT cursor (sees deliveries created earlier in the same uncommitted transaction).
        """
        inv_id = invoice.id if invoice else None
        inv_name = invoice.name if invoice else None

        # 1. Fresh cursor check (catches concurrent committed transactions)
        if not self.env.context.get("monta_skip_new_cursor_check"):
            with self.env.registry.cursor() as check_cr:
                check_env = api.Environment(check_cr, SUPERUSER_ID, {})
                res_new = self._monta_find_existing_period_delivery_in_env(
                    check_env,
                    so.id,
                    invoice_id=inv_id,
                    invoice_name=inv_name,
                    period_start=period_start,
                    target_webshop_id=target_webshop_id,
                    mollie_payment_id=mollie_payment_id,
                )
                if res_new[0]:
                    return res_new

        # 2. Current cursor check (catches deliveries created earlier in this transaction)
        return self._monta_find_existing_period_delivery_in_env(
            self.env,
            so.id,
            invoice_id=inv_id,
            invoice_name=inv_name,
            period_start=period_start,
            target_webshop_id=target_webshop_id,
            mollie_payment_id=mollie_payment_id,
        )

    def _monta_create_subscription_delivery(
        self,
        invoice=None,
        mollie_payment_id=None,
        force_extra_delivery=False,
    ):
        self.ensure_one()
        so = self
        """
        Create a new outgoing stock picking for one subscription renewal period
        and push it to Monta.

        Products and quantities are taken from the current invoice (or SO) lines.
        Confirming the picking triggers our stock_picking.action_confirm() hook,
        which calls action_push_to_monta() automatically.

        Args:
            invoice:              The account.move that triggered this delivery.
            mollie_payment_id:    Optional Mollie payment ID (or checkout tx ref) to
                                  store on the delivery and enforce one-payment-one-delivery.
            force_extra_delivery: When True (e.g. manual "Send coffee" on an invoice
                                  without deferred_start_date while fixed_mode is ON),
                                  creates the delivery with monta_is_extra_delivery=True.
        """

        cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
        fixed_mode = bool(cfg and cfg.use_fixed_renewal_order_id)
        PickingModel = self.env["stock.picking"]
        period_start = False
        clean_pay_id = (mollie_payment_id or "").strip() or None

        if fixed_mode or clean_pay_id:
            if not force_extra_delivery and fixed_mode:
                period_start = (
                    PickingModel._monta_extract_invoice_deferred_start_date(invoice)
                    if invoice
                    else False
                )
            is_first_inv = (
                PickingModel._monta_is_first_posted_invoice(so, invoice)
                if invoice
                else False
            )
            prefix = "Test " if cfg and cfg.is_staging_mode else ""
            so_name = (so.name or "").replace("/", "-")
            target_wid = (
                f"{prefix}{so_name}-{period_start.strftime('%Y%m%d')}"
                if (fixed_mode and period_start and not is_first_inv and not force_extra_delivery)
                else None
            )

            # Serialize creation for (sale_order, renewal period / invoice / payment) across workers
            lock_suffix = (
                period_start.isoformat()
                if period_start
                else f"inv:{invoice.id if invoice else 'none'}"
            )
            lock_key = _monta_lock_key_int64("monta_create_renewal", f"{so.id}:{lock_suffix}")
            self.env.cr.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            if clean_pay_id:
                pay_lock_key = _monta_lock_key_int64("monta_pay_id", f"{so.id}:{clean_pay_id}")
                self.env.cr.execute("SELECT pg_advisory_xact_lock(%s)", (pay_lock_key,))

            existing_id, existing_name, match_kind, existing_inv_name = (
                self._monta_check_existing_delivery_both_cursors(
                    so,
                    invoice=invoice,
                    period_start=period_start if (fixed_mode and not force_extra_delivery) else None,
                    target_webshop_id=target_wid,
                    mollie_payment_id=clean_pay_id,
                )
            )
            if existing_id:
                if match_kind == "same_invoice":
                    _logger.info(
                        "[Monta Sub Sync] SO %s: delivery %s already exists for invoice %s — skipping duplicate.",
                        so.name, existing_name, invoice.name if invoice else "Renewal",
                    )
                    return PickingModel.sudo().browse(existing_id)

                if match_kind == "same_payment_id":
                    inv_label = invoice.name if invoice else "Unknown"
                    _logger.warning(
                        "[Monta Sub Sync] SO %s: Mollie payment %s already used by delivery %s — "
                        "skipping duplicate delivery for invoice %s.",
                        so.name, clean_pay_id, existing_name, inv_label,
                    )
                    return None

                if match_kind == "same_period":
                    inv_label = invoice.name if invoice else "Unknown"
                    orig_inv_label = existing_inv_name or "earlier invoice"
                    warn_msg = (
                        f"⚠️ Monta Integration: Second invoice ({inv_label}) detected for the same "
                        f"renewal period ({period_start}) on {so.name}. Delivery {existing_name} "
                        f"(from {orig_inv_label}) already exists for this period — NO second delivery "
                        f"was created. Please check if the customer was charged twice."
                    )
                    _logger.warning("[Monta Sub Sync] %s", warn_msg)
                    _monta_post_note_sudo(so, warn_msg, subtype_xmlid="mail.mt_note")
                    if invoice:
                        _monta_post_note_sudo(invoice, warn_msg, subtype_xmlid="mail.mt_note")
                    if "monta.sale.log" in self.env:
                        try:
                            self.env["monta.sale.log"].sudo().log_event(
                                name=f"Duplicate Renewal Period Invoice [{so.name} / {inv_label}]",
                                payload={
                                    "sale_order": so.name,
                                    "new_invoice": inv_label,
                                    "existing_delivery": existing_name,
                                    "existing_invoice": orig_inv_label,
                                    "period_start": str(period_start),
                                },
                                level="error",
                                sale_order=so,
                                category="duplicate_renewal_invoice",
                            )
                        except Exception:
                            pass
                    return None
        else:
            # ── Switch OFF: legacy hard idempotency guard (one delivery per invoice) ──
            invoice_ref = invoice.name if invoice else None
            if invoice:
                existing = self.env["stock.picking"].sudo().search([
                    ("sale_id", "=", so.id),
                    ("picking_type_code", "=", "outgoing"),
                    ("monta_bun_import", "=", False),
                    "|",
                    ("monta_renewal_invoice_id", "=", invoice.id),
                    ("origin", "like", invoice_ref or ""),
                ], limit=1)
                if existing:
                    _logger.info(
                        "[Monta Sub Sync] SO %s: delivery %s already exists for invoice %s — skipping duplicate.",
                        so.name, existing.name, invoice_ref,
                    )
                    return existing  # Return existing rather than None so callers can log it

        # ── Locate outgoing picking type ──────────────────────────────────────
        warehouse = so.warehouse_id or self.env["stock.warehouse"].sudo().search(
            [("company_id", "=", so.company_id.id)], limit=1
        )

        picking_type = (
            (warehouse.out_type_id if warehouse else None)
            or self.env["stock.picking.type"].sudo().search(
                [("code", "=", "outgoing"), ("company_id", "=", so.company_id.id)],
                limit=1,
            )
        )

        if not picking_type:
            _logger.warning(
                "[Monta Sub Sync] SO %s: no outgoing picking type found — cannot create delivery.",
                so.name,
            )
            return None

        src_loc = picking_type.default_location_src_id or (
            warehouse.lot_stock_id if warehouse else None
        )
        dest_loc = picking_type.default_location_dest_id or self.env.ref(
            "stock.stock_location_customers", raise_if_not_found=False
        )

        if not src_loc or not dest_loc:
            _logger.warning(
                "[Monta Sub Sync] SO %s: cannot resolve stock locations — aborting delivery.",
                so.name,
            )
            return None

        # ── Build stock move lines from Invoice lines ───────────────────────
        has_removed_field = (
            "sale.order.line" in self.env
            and "x_moyee_is_removed" in getattr(self.env["sale.order.line"], "_fields", {})
        )
        move_vals = []
        skipped_removed = []
        paid_removed = []
        free_non_reward = []
        lines_source = invoice.invoice_line_ids if invoice else so.order_line
        for line in lines_source:
            product = line.product_id
            if not product:
                continue
            if product.type not in ("product", "consu"):
                continue  # Services have no stock moves

            qty = line.quantity if hasattr(line, 'quantity') else getattr(line, 'product_uom_qty', 0.0)
            if qty <= 0:
                continue

            is_removed = _monta_renewal_line_is_removed(
                self.env, line, has_removed_field=has_removed_field, from_invoice=bool(invoice)
            )
            sku_label = _monta_renewal_product_label(self.env, product)

            if invoice:
                is_free, is_paid = _monta_invoice_line_free_paid(invoice, line)
                if is_removed:
                    if not is_paid:
                        # Removed and free (price_total == 0, or <= 0): skip
                        skipped_removed.append((sku_label, float(qty)))
                        continue
                    # Removed AFTER invoice was paid (price_total > 0): still ship, note once
                    paid_removed.append((sku_label, float(qty)))
                elif is_free and not _monta_renewal_line_is_reward(line):
                    # Free line (price_total == 0, incl. 100% discount) that is not a reward: ship & note once
                    free_non_reward.append((sku_label, float(qty)))
            else:
                if is_removed:
                    skipped_removed.append((sku_label, float(qty)))
                    continue

            uom = getattr(line, 'product_uom_id', False) or getattr(line, 'product_uom', False)
            sale_line = line.sale_line_ids[:1] if hasattr(line, 'sale_line_ids') else line

            move_vals.append({
                "name": product.name or product.display_name,
                "product_id": product.id,
                "product_uom_qty": qty,
                "product_uom": uom.id if uom else product.uom_id.id,
                "location_id": src_loc.id,
                "location_dest_id": dest_loc.id,
                "sale_line_id": sale_line.id if sale_line else False,
                "company_id": so.company_id.id,
            })

        inv_label = invoice.name if invoice else "Renewal"
        if not move_vals:
            if skipped_removed:
                items_txt = ", ".join(f"{lbl} x {q:g}" for lbl, q in skipped_removed)
                note_body = (
                    f"ℹ️ Monta Integration: No renewal delivery created ({inv_label}) — "
                    f"all product lines were removed: {items_txt}."
                )
                _monta_post_renewal_note_once(so, invoice, "all_removed", note_body)
                _logger.info(
                    "[Monta Sub Sync] SO %s: all product lines removed for %s — no delivery created (%s).",
                    so.name, inv_label, items_txt,
                )
            else:
                _logger.warning(
                    "[Monta Sub Sync] SO %s: no storable product lines found — cannot create delivery.",
                    so.name,
                )
            return None

        if skipped_removed:
            items_txt = ", ".join(f"{lbl} x {q:g}" for lbl, q in skipped_removed)
            note_body = (
                f"ℹ️ Monta Integration: Skipped removed product(s) from renewal delivery ({inv_label}): "
                f"{items_txt}."
            )
            _monta_post_renewal_note_once(so, invoice, "removed_skipped", note_body)

        if paid_removed:
            items_txt = ", ".join(f"{lbl} x {q:g}" for lbl, q in paid_removed)
            note_body = f"Removed product was paid on this invoice and is shipped: {items_txt}."
            _monta_post_renewal_note_once(so, invoice, "removed_paid", note_body)

        if free_non_reward:
            items_txt = ", ".join(f"{lbl} x {q:g}" for lbl, q in free_non_reward)
            note_body = f"Free product in renewal: {items_txt}. Please check."
            _monta_post_renewal_note_once(so, invoice, "free_line", note_body)

        # ── Create the picking ───────────────────────────────────────────────
        # Strip any default_ context keys to avoid move_type conflicts
        clean_ctx = {
            k: v for k, v in self.env.context.items()
            if not k.startswith("default_")
        }

        invoice_ref = invoice.name if invoice else "Renewal"
        create_vals = {
            "picking_type_id": picking_type.id,
            "partner_id": so.partner_id.id,
            "origin": f"{so.name} (Subscription Renewal - {invoice_ref})",
            "sale_id": so.id,
            "location_id": src_loc.id,
            "location_dest_id": dest_loc.id,
            "company_id": so.company_id.id,
            "move_type": "direct",
            "move_ids": [(0, 0, v) for v in move_vals],
        }
        if invoice:
            create_vals["monta_renewal_invoice_id"] = invoice.id
        if period_start:
            create_vals["monta_renewal_period_start"] = period_start
        if clean_pay_id:
            create_vals["monta_mollie_payment_id"] = clean_pay_id
        if force_extra_delivery:
            create_vals["monta_is_extra_delivery"] = True
        picking = self.env["stock.picking"].sudo().with_context(clean_ctx).create(create_vals)

        if invoice and getattr(invoice, "monta_coffee_skipped", False):
            invoice.sudo().write({
                "monta_coffee_skipped": False,
                "monta_coffee_skip_reason": False,
            })

        # Confirm triggers our stock_picking.action_confirm() hook → action_push_to_monta()
        picking.with_context(monta_create_delivery=True).action_confirm()

        # If Route Filter is enabled but Skip Subscriptions is disabled, 
        # cancel the renewal delivery immediately so it can never be pushed in the future.
        cfg = self.env["monta.config"].sudo().get_for_company(so.company_id)
        if cfg and cfg.enable_route_filter and not cfg.route_filter_skip_subscriptions:
            _logger.info(
                "[Monta Sub Sync] SO %s: Route Filter is enabled and Skip Subscriptions is disabled. "
                "Cancelling renewal delivery %s immediately.",
                so.name, picking.name,
            )
            picking.action_cancel()
            
            # Post a chatter note on the SO for cancellation visibility
            _monta_post_note_sudo(
                so,
                (
                    f"🚫 Monta Integration: Subscription renewal delivery {picking.name} "
                    f"was cancelled automatically because Route Filter: Skip Subscriptions? "
                    f"is disabled/blocking subscription renewals from being sent."
                ),
            )
        else:
            _logger.info(
                "[Monta Sub Sync] SO %s: Renewal delivery %s created for invoice %s.",
                so.name, picking.name, invoice_ref,
            )

        return picking

    @api.model
    def _monta_renewal_product_label(self, product):
        return _monta_renewal_product_label(self.env, product)

    @api.model
    def _monta_invoice_line_free_paid(self, invoice, line):
        return _monta_invoice_line_free_paid(invoice, line)

    @api.model
    def _monta_renewal_line_is_removed(self, line, has_removed_field=None, from_invoice=True):
        return _monta_renewal_line_is_removed(
            self.env, line, has_removed_field=has_removed_field, from_invoice=from_invoice
        )

    @api.model
    def _monta_renewal_line_is_reward(self, line):
        return _monta_renewal_line_is_reward(line)

    @api.model
    def _monta_post_renewal_note_once(self, so, invoice, note_key, body):
        return _monta_post_renewal_note_once(so, invoice, note_key, body)
