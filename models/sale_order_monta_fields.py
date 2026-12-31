# -*- coding: utf-8 -*-
import logging

from odoo import fields, models

from ..utils.pickup_detection import partner_matches_pickup_keywords

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # Existing Monta mirrors
    monta_order_ref = fields.Char(
        string="Monta Order Ref",
        copy=False,
        index=True,
        help="Reference of the order in Monta.",
    )
    monta_delivery_message = fields.Char(
        string="Monta Delivery Message",
        copy=False,
    )
    monta_delivery_date = fields.Date(
        string="Monta Delivery Date",
        copy=False,
    )
    monta_status_raw = fields.Text(
        string="Monta Status Raw (JSON)",
        copy=False,
    )

    # Mirror of 'Available on Monta'
    monta_on_monta = fields.Boolean(
        string="Available on Monta",
        copy=False,
        index=True,
        help="Checked if this order is known in Monta (monta_order_ref exists).",
    )

    monta_shipper_code = fields.Char(
        string="Monta Shipper Code",
        copy=False,
        help="The shipper code selected for pickup point delivery.",
    )
    monta_shipper_options = fields.Text(
        string="Monta Shipper Options (JSON)",
        copy=False,
        help="JSON string representing the shipper options for pickup point delivery.",
    )
    monta_delivery_type = fields.Selection(
        selection=[
            ("standard", "Standard Delivery"),
            ("next_day", "Next Day Delivery"),
            ("one_day", "1-Day Delivery"),
            ("two_day", "2-Day Delivery"),
            ("pickup", "Delivery Point (Pickup)"),
        ],
        string="Monta Delivery Type",
        default="standard",
        copy=False,
        help="The delivery speed/type selected for Monta fulfillment.",
    )
    monta_packaging_type = fields.Selection(
        selection=[
            ("deposit", "Deposit packaging"),
            ("single_use", "Single-use packaging"),
        ],
        string="Monta Packaging Type",
        default="deposit",
        copy=False,
        help="The shipping packaging option chosen by the user.",
    )
    monta_requested_delivery_date = fields.Datetime(
        string="Monta Requested Delivery Date",
        copy=False,
        help="Target delivery date sent to Monta (DeliveryDateRequested).",
    )

    monta_delivery_status = fields.Char(
        string="Monta Delivery Status",
        compute="_compute_monta_delivery_status",
        store=False,
        help="The current Monta delivery status — shows the latest renewal picking "
             "status if available, otherwise the SO-level Monta status.",
    )

    is_monta_delivery_allowed = fields.Boolean(
        string="Monta Delivery Allowed",
        compute="_compute_is_monta_delivery_allowed",
        store=False,
    )
    is_monta_next_day_allowed = fields.Boolean(
        string="Monta Next Day Allowed",
        compute="_compute_is_monta_delivery_allowed",
        store=False,
    )
    is_monta_pickup_allowed = fields.Boolean(
        string="Monta Pickup Allowed",
        compute="_compute_is_monta_delivery_allowed",
        store=False,
    )
    monta_cleared_pickup_partner_id = fields.Many2one(
        comodel_name="res.partner",
        string="Monta Cleared Pickup Partner",
        copy=False,
        help="Draft/sent website cart marker when pickup shipper fields were cleared "
             "but the pickup delivery contact had to be kept because the customer's "
             "main address was incomplete.",
    )
    monta_home_delivery_only_enabled = fields.Boolean(
        string="Monta Home Delivery Only Enabled",
        compute="_compute_monta_home_delivery_flags",
        store=False,
    )
    monta_can_change_to_home_delivery = fields.Boolean(
        string="Can Change to Home Delivery",
        compute="_compute_monta_home_delivery_flags",
        store=False,
    )
    monta_pickup_shipper_warning = fields.Boolean(
        string="Monta Pickup Shipper Warning",
        compute="_compute_monta_home_delivery_flags",
        store=False,
    )
    monta_checkout_pickup_warning = fields.Boolean(
        string="Monta Checkout Pickup Warning",
        compute="_compute_monta_checkout_pickup_warning",
        store=False,
    )

    def _compute_is_monta_delivery_allowed(self):
        cfg = self.env["monta.config"].sudo().get_singleton()
        for so in self:
            so.is_monta_delivery_allowed = True if cfg and cfg.enabled else False

            next_day_allowed = False
            if cfg and cfg.enable_next_day_delivery:
                next_day_allowed = cfg.is_partner_allowed(so.partner_id, cfg.next_day_allowed_partner_ids)
            so.is_monta_next_day_allowed = next_day_allowed

            # Step 8: pickup points are permanently disabled at checkout
            so.is_monta_pickup_allowed = False

    def _compute_monta_home_delivery_flags(self):
        """
        Compute lightweight home-delivery-only flags with ZERO per-row DB searches.
        Safe in list views and form views.
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        global_on = bool(cfg and cfg.enabled and getattr(cfg, "home_delivery_only", False))
        allowed_company_ids = set(cfg.allowed_company_ids.ids) if (cfg and cfg.allowed_company_ids) else set()
        can_change_role = (
            self._monta_user_can_change_to_home_delivery()
            if hasattr(self, "_monta_user_can_change_to_home_delivery")
            else False
        )
        for so in self:
            comp_ok = True
            if allowed_company_ids and so.company_id:
                comp_ok = so.company_id.id in allowed_company_ids
            enabled = global_on and comp_ok
            has_shipper = bool((so.monta_shipper_code or "").strip())
            so.monta_home_delivery_only_enabled = enabled
            so.monta_can_change_to_home_delivery = enabled and can_change_role
            so.monta_pickup_shipper_warning = enabled and has_shipper and so.state != "cancel"

    def _compute_monta_checkout_pickup_warning(self):
        """
        Compute non-blocking checkout pickup-address warning.
        Performance & safety guarantees (Step 8):
          - Zero DB queries when home_delivery_only is OFF.
          - At most ONE small batched query for reused pickup contacts across self.
          - Only confirmed orders (state = 'sale') count for the reused-contact rule,
            plus monta_cleared_pickup_partner_id on the current cart.
          - Never counts the customer's own main address (partner_id / commercial_partner_id).
          - Never raises an exception that could break checkout (logs only order name).
        """
        try:
            cfg = self.env["monta.config"].sudo().get_singleton()
        except Exception:
            for so in self:
                so.monta_checkout_pickup_warning = False
            return

        if not cfg or not cfg.enabled or not getattr(cfg, "home_delivery_only", False):
            for so in self:
                so.monta_checkout_pickup_warning = False
            return

        allowed_company_ids = set(cfg.allowed_company_ids.ids) if cfg.allowed_company_ids else set()
        needs_db_check = []
        candidate_partner_ids = set()

        for so in self:
            so.monta_checkout_pickup_warning = False
            try:
                if allowed_company_ids and so.company_id and so.company_id.id not in allowed_company_ids:
                    continue
                shipping = so.partner_shipping_id or so.partner_id
                if not shipping:
                    continue
                # 1. Keyword match on name, company_name, street, street2 (in-memory, zero DB queries)
                if partner_matches_pickup_keywords(
                    name=getattr(shipping, "name", "") or "",
                    company_name=getattr(shipping, "company_name", "") or "",
                    street=getattr(shipping, "street", "") or "",
                    street2=getattr(shipping, "street2", "") or "",
                ):
                    so.monta_checkout_pickup_warning = True
                    continue

                # Never count the customer's own main address (or public partner) for the reused-contact rule
                main_partner = so.partner_id
                if main_partner and shipping.id == main_partner.id:
                    continue
                if (
                    main_partner
                    and getattr(main_partner, "commercial_partner_id", False)
                    and shipping.id == main_partner.commercial_partner_id.id
                ):
                    continue
                if hasattr(so, "_monta_is_public_partner") and so._monta_is_public_partner(shipping):
                    continue

                # 2. Cart-level marker from Point 6 when pickup contact had to be kept
                cleared_p = getattr(so, "monta_cleared_pickup_partner_id", False)
                if cleared_p and cleared_p.id == shipping.id:
                    so.monta_checkout_pickup_warning = True
                    continue

                needs_db_check.append((so, shipping.id))
                candidate_partner_ids.add(shipping.id)
            except Exception:
                _logger.warning(
                    "[Monta Home Delivery] Pickup warning check failed for order %s",
                    getattr(so, "name", "") or getattr(so, "id", "unknown"),
                )

        if not needs_db_check or not candidate_partner_ids:
            return

        # 3. Single small query across all candidate delivery contacts (confirmed state='sale' only)
        reused_map = {}
        try:
            SaleOrder = self.env["sale.order"].sudo()
            if len(needs_db_check) == 1:
                so_single, pid = needs_db_check[0]
                domain = [
                    ("state", "=", "sale"),
                    ("partner_shipping_id", "=", pid),
                    ("monta_shipper_code", "!=", False),
                    ("monta_shipper_code", "!=", ""),
                ]
                if so_single.id:
                    domain.append(("id", "!=", so_single.id))
                if SaleOrder.search(domain, limit=1):
                    so_single.monta_checkout_pickup_warning = True
            else:
                hits = SaleOrder.search([
                    ("state", "=", "sale"),
                    ("partner_shipping_id", "in", list(candidate_partner_ids)),
                    ("monta_shipper_code", "!=", False),
                    ("monta_shipper_code", "!=", ""),
                ])
                for hit in hits:
                    pid = hit.partner_shipping_id.id if hit.partner_shipping_id else False
                    if pid:
                        reused_map.setdefault(pid, set()).add(hit.id)
                for so, pid in needs_db_check:
                    hit_ids = reused_map.get(pid)
                    if hit_ids and (not so.id or any(hid != so.id for hid in hit_ids)):
                        so.monta_checkout_pickup_warning = True
        except Exception:
            for so, _pid in needs_db_check:
                _logger.warning(
                    "[Monta Home Delivery] Reused pickup contact search failed for order %s",
                    getattr(so, "name", "") or getattr(so, "id", "unknown"),
                )

    def _compute_monta_delivery_status(self):
        for so in self:
            # Prefer the most recent Monta-pushed outgoing picking's status
            pushed_pickings = so.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing"
                and p.monta_pushed
                and p.monta_status
            )
            if pushed_pickings:
                latest = pushed_pickings.sorted(
                    key=lambda p: (p.create_date or fields.Datetime.now(), p.id),
                    reverse=True,
                )[0]
                so.monta_delivery_status = latest.monta_status
            elif so.monta_status:
                so.monta_delivery_status = so.monta_status
            else:
                so.monta_delivery_status = False

