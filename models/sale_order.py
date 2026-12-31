# -*- coding: utf-8 -*-
import json
import logging
import re
from collections import defaultdict
from datetime import date, datetime

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

from ..services.monta_client import MontaClient
from ..utils.address import split_street, split_street_legacy, split_street_safe
from ..utils.html_markup import Markup
from ..utils.pack import expand_to_leaf_components
from ..utils.pickup_detection import get_checkout_text, partner_matches_pickup_keywords
from ..utils.sku import resolve_sku

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    monta_order_id = fields.Char(copy=False, index=True)
    monta_sync_state = fields.Selection(
        [
            ("draft", "Draft"),
            ("sent", "Sent"),
            ("updated", "Updated"),
            ("cancelled", "Cancelled"),
            ("error", "Error"),
        ],
        default="draft",
        copy=False,
    )
    monta_last_push = fields.Datetime(copy=False)
    monta_needs_sync = fields.Boolean(default=False, copy=False)
    monta_retry_count = fields.Integer(default=0, copy=False)
    monta_bun_import = fields.Boolean(
        string="Imported from Monta (BUN/Portal)",
        default=False,
        copy=False,
        index=True,
        help="True for orders imported from Monta after shipping (e.g. Bundles BUN). Must never be pushed back to Monta.",
    )
    monta_allow_reimport = fields.Boolean(
        string="Allow Re-Import from Monta",
        default=False,
        copy=False,
        help="Set temporarily by a Monta Admin via 'Import again' on a cancelled BUN/Portal order.",
    )
    monta_eorder_guid = fields.Char(
        string="Monta Eorder GUID",
        copy=False,
        index=True,
    )
    monta_ship_without_mollie = fields.Boolean(
        string="Ship Without Mollie",
        default=False,
        copy=False,
        tracking=True,
        help="Allow this subscription to send coffee without a Mollie mandate or Mollie payment check "
             "(for subscriptions paid in another way). Editable only by Sales Managers and Monta Admins.",
    )
    monta_can_edit_ship_without_mollie = fields.Boolean(
        string="Can Edit Ship Without Mollie",
        compute="_compute_monta_can_edit_ship_without_mollie",
    )
    monta_mollie_mandate_info = fields.Char(
        string="Mollie Mandate Status",
        compute="_compute_monta_mandate_summary",
    )
    monta_last_invoice_id = fields.Many2one(
        comodel_name="account.move",
        string="Last Invoice",
        compute="_compute_monta_mandate_summary",
    )
    monta_last_invoice_payment_state = fields.Selection(
        related="monta_last_invoice_id.payment_state",
        string="Last Invoice Payment",
        readonly=True,
    )

    def _monta_user_can_edit_ship_without_mollie(self):
        """Return True iff the current user may edit monta_ship_without_mollie."""
        if hasattr(self.env, "is_superuser") and self.env.is_superuser():
            return True
        user = getattr(self.env, "user", None)
        if not user or not hasattr(user, "has_group"):
            return True
        return bool(
            user.has_group("sales_team.group_sale_manager")
            or user.has_group("base.group_system")
        )

    def _compute_monta_can_edit_ship_without_mollie(self):
        can_edit = self._monta_user_can_edit_ship_without_mollie()
        for order in self:
            order.monta_can_edit_ship_without_mollie = can_edit

    def _compute_monta_mandate_summary(self):
        for order in self:
            # Mandate status detail (never references Mollie fields statically in XML)
            partner = order.partner_id
            mollie_installed = (
                ("mollie_customer_id" in partner._fields if partner else False)
                or "mollie_customer_id" in order._fields
            )
            if not mollie_installed:
                order.monta_mollie_mandate_info = "Mollie not installed"
            else:
                cust = (
                    (getattr(partner, "mollie_customer_id", False) if partner else False)
                    or getattr(order, "mollie_customer_id", False)
                )
                mandate = (
                    (getattr(partner, "mollie_mandate_id", False) if partner else False)
                    or getattr(order, "mollie_mandate_id", False)
                )
                status = (
                    (getattr(partner, "mollie_mandate_status", "") if partner else "")
                    or getattr(order, "mollie_mandate_status", "")
                )
                if not cust:
                    order.monta_mollie_mandate_info = "Missing Mollie Customer ID"
                elif not mandate:
                    order.monta_mollie_mandate_info = "Missing Mollie Mandate ID"
                elif status != "valid":
                    order.monta_mollie_mandate_info = f"Mandate status: {status or 'empty'}"
                else:
                    order.monta_mollie_mandate_info = "Valid"

            # Latest customer invoice (prefer posted; fall back to any out_invoice)
            invoices = order.invoice_ids.filtered(lambda inv: inv.move_type == "out_invoice")
            posted = invoices.filtered(lambda inv: inv.state == "posted")
            pool = posted or invoices
            if pool:
                latest = pool.sorted(
                    key=lambda inv: (
                        inv.invoice_date or date(1970, 1, 1),
                        inv.create_date or datetime(1970, 1, 1),
                        inv.id,
                    ),
                    reverse=True,
                )[0]
                order.monta_last_invoice_id = latest
            else:
                order.monta_last_invoice_id = False

    def _cron_recurring_create_invoice(self, *args, **kwargs):
        """
        Mark the automatic subscription renewal run in context so account.move._post()
        knows the invoice came from Odoo's recurring cron, regardless of whether Monta
        is loaded before or after the Mollie module.
        """
        return super(
            SaleOrder,
            self.with_context(
                monta_renewal_run=True,
                monta_renewal_run_started_utc=fields.Datetime.now(),
            ),
        )._cron_recurring_create_invoice(*args, **kwargs)

    @api.model
    def _monta_get_subscriptions_without_mandate(self):
        """
        Return (mollie_installed, recordset) of active in-progress subscriptions
        that do not have a valid Mollie mandate (ignoring monta_ship_without_mollie
        so staff can review and toggle the flag before going live).
        """
        orders = self._monta_find_active_subscriptions()
        if not orders:
            sample_partner = self.env["res.partner"]
            mollie_installed = (
                "mollie_customer_id" in sample_partner._fields
                or "mollie_customer_id" in self._fields
            )
            return mollie_installed, self.browse()

        mollie_installed = (
            "mollie_customer_id" in orders[0].partner_id._fields
            or "mollie_customer_id" in self._fields
        )
        if not mollie_installed:
            return False, self.browse()

        invalid_ids = []
        for so in orders:
            partner = so.partner_id
            cust = (
                (getattr(partner, "mollie_customer_id", False) if partner else False)
                or getattr(so, "mollie_customer_id", False)
            )
            mandate = (
                (getattr(partner, "mollie_mandate_id", False) if partner else False)
                or getattr(so, "mollie_mandate_id", False)
            )
            status = (
                (getattr(partner, "mollie_mandate_status", "") if partner else "")
                or getattr(so, "mollie_mandate_status", "")
            )
            if not cust or not mandate or status != "valid":
                invalid_ids.append(so.id)

        return True, self.sudo().browse(invalid_ids)

    @api.model
    def action_open_subscriptions_without_mandate(self):
        """Open exportable list of active subscriptions without a valid Mollie mandate."""
        _mollie_installed, invalid_orders = self._monta_get_subscriptions_without_mandate()
        view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_subscriptions_without_mandate_list",
            raise_if_not_found=False,
        )
        search_view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_subscriptions_without_mandate_search",
            raise_if_not_found=False,
        )
        action = {
            "type": "ir.actions.act_window",
            "name": _("Subscriptions Without Valid Mandate"),
            "res_model": "sale.order",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": [("id", "in", invalid_orders.ids)],
            "context": {"search_default_not_marked": 1},
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action

    # ---------------------------------------------------------
    # Step 8: Home Delivery Only (texts, cart cleanup, wizard & list)
    # ---------------------------------------------------------
    def _monta_home_delivery_text(self, key, lang=None):
        """
        Return translated checkout text for key ('en', 'nl', 'de', fallback 'en').
        Uses explicit lang, then request.env.lang, then self.env.context['lang'] / self.env.lang.
        Never raises an error in checkout.
        """
        try:
            page_lang = lang
            if not page_lang:
                try:
                    from odoo.http import request as http_request
                    if http_request and getattr(http_request, "env", None):
                        page_lang = (
                            getattr(http_request.env, "lang", None)
                            or http_request.env.context.get("lang")
                        )
                except Exception:
                    page_lang = None
            if not page_lang:
                page_lang = self.env.context.get("lang") or getattr(self.env, "lang", None)
            return get_checkout_text(key, page_lang)
        except Exception:
            return get_checkout_text(key, "en")

    def _monta_user_can_change_to_home_delivery(self):
        """Return True iff the current user is a Sales Manager or Monta Admin."""
        return self._monta_user_can_edit_ship_without_mollie()

    def _monta_is_public_partner(self, partner):
        """Return True if partner is empty or belongs to the website/public user."""
        if not partner:
            return True
        website = getattr(self, "website_id", False) if self else False
        if website:
            pub_user = getattr(website, "user_id", False)
            if pub_user and getattr(pub_user, "partner_id", False) and pub_user.partner_id.id == partner.id:
                return True
        try:
            pub_partner = self.env.ref("base.public_partner", raise_if_not_found=False)
            if pub_partner and pub_partner.id == partner.id:
                return True
            pub_user_ref = self.env.ref("base.public_user", raise_if_not_found=False)
            if pub_user_ref and getattr(pub_user_ref, "partner_id", False) and pub_user_ref.partner_id.id == partner.id:
                return True
        except Exception:
            pass
        user_ids = getattr(partner, "user_ids", False)
        if user_ids:
            try:
                if any(u._is_public() for u in user_ids if hasattr(u, "_is_public")):
                    return True
            except Exception:
                pass
        return False

    @api.model
    def _monta_partner_missing_address_fields(self, partner):
        """Return list of missing required delivery address fields (street, postcode, city, country)."""
        if not partner:
            return ["street", "postcode", "city", "country"]
        missing = []
        if not (getattr(partner, "street", "") or "").strip():
            missing.append("street")
        if not (getattr(partner, "zip", "") or "").strip():
            missing.append("postcode")
        if not (getattr(partner, "city", "") or "").strip():
            missing.append("city")
        if not getattr(partner, "country_id", False):
            missing.append("country")
        return missing

    def _monta_partner_is_complete_home_address(self, partner):
        """Return True if partner has complete street/postcode/city/country and no pickup keywords."""
        if not partner or self._monta_is_public_partner(partner):
            return False
        if self._monta_partner_missing_address_fields(partner):
            return False
        if partner_matches_pickup_keywords(
            name=getattr(partner, "name", "") or "",
            company_name=getattr(partner, "company_name", "") or "",
            street=getattr(partner, "street", "") or "",
            street2=getattr(partner, "street2", "") or "",
        ):
            return False
        return True

    def _monta_partner_looks_like_pickup(self, partner):
        """
        Return True if partner looks like a pickup point (by keyword, reused confirmed
        pickup contact, or cart-level cleared pickup marker). Never counts the customer's
        own main address for the reused-contact rule.
        """
        self.ensure_one()
        if not partner:
            return False
        if partner_matches_pickup_keywords(
            name=getattr(partner, "name", "") or "",
            company_name=getattr(partner, "company_name", "") or "",
            street=getattr(partner, "street", "") or "",
            street2=getattr(partner, "street2", "") or "",
        ):
            return True
        main_partner = self.partner_id
        if main_partner and partner.id == main_partner.id:
            return False
        if (
            main_partner
            and getattr(main_partner, "commercial_partner_id", False)
            and partner.id == main_partner.commercial_partner_id.id
        ):
            return False
        if self._monta_is_public_partner(partner):
            return False
        cleared_p = getattr(self, "monta_cleared_pickup_partner_id", False)
        if cleared_p and cleared_p.id == partner.id:
            return True
        domain = [
            ("state", "=", "sale"),
            ("partner_shipping_id", "=", partner.id),
            ("monta_shipper_code", "!=", False),
            ("monta_shipper_code", "!=", ""),
        ]
        if self.id:
            domain.append(("id", "!=", self.id))
        return bool(self.env["sale.order"].sudo().search(domain, limit=1))

    def _monta_has_active_payment_transaction(self):
        """Return True if this order has a payment transaction in pending, authorized, or done state."""
        self.ensure_one()
        txs = getattr(self, "transaction_ids", False)
        if txs:
            if any(getattr(tx, "state", False) in ("pending", "authorized", "done") for tx in txs):
                return True
        if "payment.transaction" in self.env and self.id:
            Tx = self.env["payment.transaction"].sudo()
            if "sale_order_ids" in Tx._fields:
                if Tx.search([
                    ("sale_order_ids", "in", [self.id]),
                    ("state", "in", ("pending", "authorized", "done")),
                ], limit=1):
                    return True
        return False

    def _monta_clean_draft_pickup_cart(self):
        """
        Step 8 (Point 6): On open draft/sent website carts when home_delivery_only is ON,
        clear monta_shipper_code and monta_shipper_options. If partner_shipping_id is a
        pickup contact (not main address) and the customer's own address is complete (and
        not the website's public user), switch partner_shipping_id to partner_id. Otherwise
        keep partner_shipping_id and mark monta_cleared_pickup_partner_id so the checkout
        warning displays.
        Never touches confirmed orders, carts with pending/authorized/done payments,
        res.partner records, prices, delivery lines, or carriers.
        """
        self.ensure_one()
        cfg = self._monta_config()
        if not cfg or not getattr(cfg, "home_delivery_only", False):
            return False
        if self.state not in ("draft", "sent"):
            return False
        if not getattr(self, "website_id", False):
            return False

        has_code = bool((self.monta_shipper_code or "").strip())
        has_opts = bool((self.monta_shipper_options or "").strip())
        if not has_code and not has_opts:
            return False

        if self._monta_has_active_payment_transaction():
            return False

        vals = {
            "monta_shipper_code": False,
            "monta_shipper_options": False,
        }

        main_partner = self.partner_id
        shipping_partner = self.partner_shipping_id

        # Guest carts: never use the public user's address as the customer's own address
        if main_partner and not self._monta_is_public_partner(main_partner):
            main_commercial_id = (
                main_partner.commercial_partner_id.id
                if getattr(main_partner, "commercial_partner_id", False)
                else main_partner.id
            )
            is_separate_shipping_contact = bool(
                shipping_partner
                and shipping_partner.id != main_partner.id
                and shipping_partner.id != main_commercial_id
            )
            if is_separate_shipping_contact:
                if self._monta_partner_is_complete_home_address(main_partner):
                    vals["partner_shipping_id"] = main_partner.id
                    vals["monta_cleared_pickup_partner_id"] = False
                else:
                    vals["monta_cleared_pickup_partner_id"] = shipping_partner.id

        self.with_context(
            skip_monta_write_hook=True,
            monta_skip_push=True,
            monta_cleaning_pickup_cart=True,
        ).write(vals)
        return True

    def action_open_change_to_home_delivery_wizard(self):
        """Open the 'Change to home delivery' wizard (Sales Managers & Monta Admins only)."""
        self.ensure_one()
        if not self._monta_user_can_change_to_home_delivery():
            raise AccessError(
                _("Only Sales Managers and Monta Admins can change an order to home delivery.")
            )
        cfg = self._monta_config()
        if not cfg or not getattr(cfg, "home_delivery_only", False):
            raise UserError(
                _("Home & Business Delivery Only is turned off in Monta Configuration.")
            )
        if self.state == "cancel":
            raise UserError(_("Cannot change a cancelled order to home delivery."))

        default_shipping = False
        if self.partner_id and self._monta_partner_is_complete_home_address(self.partner_id):
            old_country = (
                (self.partner_shipping_id.country_id if self.partner_shipping_id else False)
                or (self.partner_id.country_id if self.partner_id else False)
            )
            if not old_country or not self.partner_id.country_id or old_country.id == self.partner_id.country_id.id:
                default_shipping = self.partner_id.id

        return {
            "type": "ir.actions.act_window",
            "name": _("Change to home delivery"),
            "res_model": "monta.change.home.delivery.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_sale_order_id": self.id,
                "default_partner_shipping_id": default_shipping,
            },
        }

    def _monta_format_partner_address_summary(self, partner):
        if not partner:
            return "-"
        parts = [
            (getattr(partner, "name", "") or "").strip(),
            (getattr(partner, "company_name", "") or "").strip(),
            (getattr(partner, "street", "") or "").strip(),
            (getattr(partner, "street2", "") or "").strip(),
            " ".join(
                p for p in [
                    (getattr(partner, "zip", "") or "").strip(),
                    (getattr(partner, "city", "") or "").strip(),
                ] if p
            ),
            (partner.country_id.code if getattr(partner, "country_id", False) else ""),
        ]
        return ", ".join(p for p in parts if p) or f"Partner #{partner.id}"

    def _monta_change_to_home_delivery(self, new_shipping_partner):
        """
        Switch a pickup-point order/subscription to a customer home/business delivery address.
        - Sales Managers and Monta Admins only, when home_delivery_only is ON.
        - Requires street, postcode, city, and country on the new address.
        - Stops if the new address is in another country (VAT check).
        - Stops if any open delivery is pending push or has an open send/cancel retry.
        - Preserves price, taxes, fiscal position, pricelist, carrier, and next invoice date.
        - Updates ONLY unsent open outgoing deliveries; leaves sent/done/cancelled deliveries untouched.
        - Never edits res.partner, sends no email, and does not push to Monta.
        - Writes ONE internal log note on the sales order.
        """
        self.ensure_one()
        if not self._monta_user_can_change_to_home_delivery():
            raise AccessError(
                _("Only Sales Managers and Monta Admins can change an order to home delivery.")
            )
        cfg = self._monta_config()
        if not cfg or not getattr(cfg, "home_delivery_only", False):
            raise UserError(
                _("Home & Business Delivery Only is turned off in Monta Configuration.")
            )
        if self.state == "cancel":
            raise UserError(_("Cannot change a cancelled order to home delivery."))
        if not new_shipping_partner:
            raise UserError(_("Please choose a delivery address."))
        if self._monta_is_public_partner(new_shipping_partner):
            raise UserError(_("Cannot use the public website contact as a delivery address."))

        # Must belong to the same customer/company
        order_comm = (
            self.partner_id.commercial_partner_id
            if getattr(self.partner_id, "commercial_partner_id", False)
            else self.partner_id
        )
        new_comm = (
            new_shipping_partner.commercial_partner_id
            if getattr(new_shipping_partner, "commercial_partner_id", False)
            else new_shipping_partner
        )
        if order_comm and new_comm and order_comm.id != new_comm.id:
            raise UserError(_("The selected delivery address does not belong to this customer."))

        # Adjustment 6: require complete street, postcode, city, and country
        missing = self._monta_partner_missing_address_fields(new_shipping_partner)
        if missing:
            raise UserError(
                _("The selected delivery address is incomplete. Missing: %s.")
                % ", ".join(missing)
            )

        # Adjustment 4: stop on cross-country change (VAT)
        old_country = (
            (self.partner_shipping_id.country_id if self.partner_shipping_id else False)
            or (self.partner_id.country_id if self.partner_id else False)
        )
        new_country = new_shipping_partner.country_id
        if old_country and new_country and old_country.id != new_country.id:
            raise UserError(
                _("The new address is in another country. Please ask finance to check the VAT first.")
            )

        # Adjustment 5: stop if an open delivery is currently being sent or cancelled in Monta
        open_outgoing = self.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and p.state not in ("done", "cancel")
            and not getattr(p, "monta_bun_import", False)
        )
        has_pending_push = any(
            getattr(p, "monta_push_state", False) == "pending"
            for p in open_outgoing
        )
        has_open_retry = False
        if not has_pending_push and open_outgoing and "monta.confirmation.retry" in self.env:
            has_open_retry = bool(
                self.env["monta.confirmation.retry"].sudo().search([
                    ("picking_id", "in", open_outgoing.ids),
                    ("operation_type", "in", ("outbound_push", "outbound_cancel", "outbound_cancel_verify")),
                    ("state", "=", "pending"),
                ], limit=1)
            )
        if has_pending_push or has_open_retry:
            raise UserError(
                _("A delivery of this order is being sent to Monta. Try again in a few minutes.")
            )

        # Snapshot order financials so price, taxes, fiscal position, pricelist, carrier,
        # and next invoice date stay 100% unchanged after partner_shipping_id changes.
        old_shipping = self.partner_shipping_id
        old_code = (self.monta_shipper_code or "").strip()
        orig_fiscal_pos_id = self.fiscal_position_id.id if ("fiscal_position_id" in self._fields and self.fiscal_position_id) else False
        orig_pricelist_id = self.pricelist_id.id if ("pricelist_id" in self._fields and self.pricelist_id) else False
        orig_carrier_id = self.carrier_id.id if ("carrier_id" in self._fields and self.carrier_id) else False
        orig_next_inv_date = self.next_invoice_date if "next_invoice_date" in self._fields else False
        orig_lines = [
            (
                line,
                line.price_unit,
                list(line.tax_id.ids) if "tax_id" in line._fields else None,
            )
            for line in self.order_line
        ]

        # Classify pickings BEFORE writing partner_shipping_id so we can protect sent pickings
        # from Odoo's sale_stock write() propagation.
        unsent_pickings = open_outgoing.filtered(
            lambda p: not p.monta_pushed
            and getattr(p, "monta_push_state", False) not in ("sent", "pending")
        )
        protected_partner_map = {
            p: (p.partner_id.id if p.partner_id else False)
            for p in self.picking_ids
            if p not in unsent_pickings
        }

        safe_ctx = {
            "skip_monta_write_hook": True,
            "monta_skip_push": True,
            "monta_changing_to_home_delivery": True,
            "tracking_disable": True,
        }
        self.with_context(**safe_ctx).write({
            "partner_shipping_id": new_shipping_partner.id,
            "monta_shipper_code": False,
            "monta_shipper_options": False,
            "monta_cleared_pickup_partner_id": False,
        })

        # Restore any financial/subscription field if Odoo recomputed it on partner_shipping_id write
        restore_order_vals = {}
        if "fiscal_position_id" in self._fields:
            cur_fp = self.fiscal_position_id.id if self.fiscal_position_id else False
            if cur_fp != orig_fiscal_pos_id:
                restore_order_vals["fiscal_position_id"] = orig_fiscal_pos_id
        if "pricelist_id" in self._fields:
            cur_pl = self.pricelist_id.id if self.pricelist_id else False
            if cur_pl != orig_pricelist_id:
                restore_order_vals["pricelist_id"] = orig_pricelist_id
        if "carrier_id" in self._fields:
            cur_car = self.carrier_id.id if self.carrier_id else False
            if cur_car != orig_carrier_id:
                restore_order_vals["carrier_id"] = orig_carrier_id
        if "next_invoice_date" in self._fields:
            if self.next_invoice_date != orig_next_inv_date:
                restore_order_vals["next_invoice_date"] = orig_next_inv_date
        if restore_order_vals:
            self.with_context(**safe_ctx).write(restore_order_vals)

        for line, orig_price, orig_tax_ids in orig_lines:
            line_restore = {}
            if line.price_unit != orig_price:
                line_restore["price_unit"] = orig_price
            if orig_tax_ids is not None and list(line.tax_id.ids) != orig_tax_ids:
                line_restore["tax_id"] = [(6, 0, orig_tax_ids)]
            if line_restore:
                line.with_context(**safe_ctx).write(line_restore)

        # Restore any sent/done/cancelled picking if sale_stock modified it, and update unsent pickings
        for p, orig_pid in protected_partner_map.items():
            cur_pid = p.partner_id.id if p.partner_id else False
            if cur_pid != orig_pid:
                p.sudo().with_context(monta_skip_push=True, tracking_disable=True).write({"partner_id": orig_pid})

        updated_unsent_names = []
        for p in unsent_pickings:
            if (p.partner_id.id if p.partner_id else False) != new_shipping_partner.id:
                p.sudo().with_context(monta_skip_push=True, tracking_disable=True).write({
                    "partner_id": new_shipping_partner.id,
                })
            updated_unsent_names.append(p.name)

        old_summary = self._monta_format_partner_address_summary(old_shipping)
        new_summary = self._monta_format_partner_address_summary(new_shipping_partner)
        unsent_txt = (
            f"Updated unsent delivery(ies): {', '.join(updated_unsent_names)}."
            if updated_unsent_names
            else "No unsent open deliveries were updated."
        )
        self.message_post(
            body=Markup(
                "Monta Integration: Changed to home delivery.<br/>"
                "Previous delivery address: {}<br/>"
                "New delivery address: {}<br/>"
                "Cleared shipper code: {}<br/>"
                "{} Already-sent deliveries were left untouched."
            ).format(old_summary, new_summary, old_code or "-", unsent_txt),
            subtype_xmlid="mail.mt_note",
            partner_ids=[],
        )
        return True

    @api.model
    def _monta_get_pickup_subscriptions(self):
        """
        Return running (3_progress) and paused (4_paused) confirmed subscriptions
        in Monta-configured companies that still have a monta_shipper_code.
        Always viewable read-only even when home_delivery_only is OFF.
        """
        configs = self.env["monta.config"].sudo().search([])
        company_ids = set()
        for cfg in configs:
            if cfg.allowed_company_ids:
                company_ids.update(cfg.allowed_company_ids.ids)
            else:
                company_ids.update(self.env["res.company"].sudo().search([]).ids)
        if not company_ids:
            company_ids.update(self.env["res.company"].sudo().search([]).ids)

        domain = [
            ("state", "in", ["sale", "done"]),
            ("company_id", "in", list(company_ids)),
            ("monta_shipper_code", "!=", False),
            ("monta_shipper_code", "!=", ""),
        ]
        f = self._fields
        if "subscription_state" in f:
            domain.append(("subscription_state", "in", ["3_progress", "4_paused"]))
        elif "is_subscription" in f:
            domain.append(("is_subscription", "=", True))
        elif "plan_id" in f:
            domain.append(("plan_id", "!=", False))
        else:
            return self.browse()

        return self.sudo().search(domain).filtered(
            lambda o: not (o.name and o.name.startswith("BC"))
            and not getattr(o, "monta_bun_import", False)
        )

    @api.model
    def action_open_pickup_subscriptions(self):
        """Open read-only list of running and paused subscriptions with a pickup shipper code."""
        orders = self._monta_get_pickup_subscriptions()
        view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_pickup_subscriptions_list",
            raise_if_not_found=False,
        )
        search_view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_pickup_subscriptions_search",
            raise_if_not_found=False,
        )
        action = {
            "type": "ir.actions.act_window",
            "name": _("Pickup Subscriptions"),
            "res_model": "sale.order",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": [("id", "in", orders.ids)],
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action


    # ---------------------------------------------------------
    # Helpers
    # ---------------------------------------------------------
    def _split_street(self, street, street2=""):
        return split_street_legacy(street, street2)

    @api.model
    def _monta_pick_phone(self, partners):
        """Return first non-empty phone or mobile across partners (for each: phone, then mobile)."""
        for partner in partners:
            if not partner:
                continue
            phone = (getattr(partner, "phone", "") or "").strip()
            if phone:
                return phone
            mobile = (getattr(partner, "mobile", "") or "").strip()
            if mobile:
                return mobile
        return ""

    @api.model
    def _monta_pick_email(self, partners):
        """Return first non-empty email across partners in order."""
        for partner in partners:
            if not partner:
                continue
            email = (getattr(partner, "email", "") or "").strip()
            if email:
                return email
        return ""

    def _split_partner_street_improved(self, partner, log_ref=""):
        """Split a partner's street using Odoo structured fields + improved parser with safety fallback."""
        if not partner:
            return "", "", ""
        p_fields = getattr(partner, "_fields", {}) or {}
        street = (getattr(partner, "street", "") or "")
        street2 = (getattr(partner, "street2", "") or "")
        street_name = (getattr(partner, "street_name", "") or "") if ("street_name" in p_fields or hasattr(partner, "street_name")) else ""
        street_number = (getattr(partner, "street_number", "") or "") if ("street_number" in p_fields or hasattr(partner, "street_number")) else ""
        street_number2 = (getattr(partner, "street_number2", "") or "") if ("street_number2" in p_fields or hasattr(partner, "street_number2")) else ""
        return split_street_safe(
            street=street,
            street2=street2,
            street_name=street_name,
            street_number=street_number,
            street_number2=street_number2,
            log_ref=log_ref or self.name or "",
        )

    def _monta_build_improved_addresses(self, log_ref=""):
        """
        Build DeliveryAddress and InvoiceAddress for Step 7 (when use_improved_address_split
        is ON and this is not a pickup-point order).
        Never writes to res.partner. Never injects fake defaults (0000AA, TestCity,
        0000000000, test@example.com). Keeps '1' fallback for missing house number
        and 'NL' fallback for empty country, returning warning flags for the caller.
        """
        self.ensure_one()
        ref = log_ref or self.name or ""
        partner_invoice = self.partner_invoice_id or self.partner_id
        partner_shipping = self.partner_shipping_id or self.partner_id

        # ── Delivery Address ─────────────────────────────────────────────────
        ship_street, ship_hn, ship_hs = self._split_partner_street_improved(partner_shipping, log_ref=ref)
        ship_zip = (getattr(partner_shipping, "zip", "") or "").strip() if partner_shipping else ""
        ship_city = (getattr(partner_shipping, "city", "") or "").strip() if partner_shipping else ""

        missing_fields = []
        if not ship_street:
            missing_fields.append("street")
        if not ship_zip:
            missing_fields.append("postal code")
        if not ship_city:
            missing_fields.append("city")

        ship_country_obj = getattr(partner_shipping, "country_id", False) if partner_shipping else False
        ship_country = (getattr(ship_country_obj, "code", "") or "").strip() if ship_country_obj else ""

        warnings = []
        if not missing_fields:
            if not ship_hn:
                warnings.append("no_house_number")
            if not ship_country:
                warnings.append("empty_country")

        ship_full_name = (getattr(partner_shipping, "name", "") or "") if partner_shipping else ""
        ship_parts = ship_full_name.split(" ") if ship_full_name else []
        cust_first_name = ship_parts[0] if ship_parts else ""
        cust_last_name = " ".join(ship_parts[1:]) if len(ship_parts) > 1 else ""

        addr_delivery = {
            "Company": (getattr(partner_shipping, "company_name", "") or "") if partner_shipping else "",
            "FirstName": cust_first_name,
            "LastName": cust_last_name,
            "Street": ship_street,
            "HouseNumber": ship_hn or "1",
            "HouseNumberAddition": ship_hs or "",
            "PostalCode": ship_zip,
            "City": ship_city,
            "CountryCode": ship_country or "NL",
        }
        ship_phone = self._monta_pick_phone([partner_invoice, self.partner_id, partner_shipping])
        if ship_phone:
            addr_delivery["PhoneNumber"] = ship_phone
        ship_email = self._monta_pick_email([partner_invoice, self.partner_id, partner_shipping])
        if ship_email:
            addr_delivery["EmailAddress"] = ship_email

        # ── Invoice Address (fallback to complete delivery address in payload only) ──
        inv_street, inv_hn, inv_hs = self._split_partner_street_improved(partner_invoice, log_ref=ref)
        inv_zip = (getattr(partner_invoice, "zip", "") or "").strip() if partner_invoice else ""
        inv_city = (getattr(partner_invoice, "city", "") or "").strip() if partner_invoice else ""

        if not inv_street or not inv_zip or not inv_city:
            addr_invoice = dict(addr_delivery)
        else:
            inv_full_name = (
                (getattr(partner_invoice, "name", "") or "")
                or (getattr(self.partner_id, "name", "") or "")
            )
            inv_parts = inv_full_name.split(" ") if inv_full_name else []
            inv_first_name = inv_parts[0] if inv_parts else ""
            inv_last_name = " ".join(inv_parts[1:]) if len(inv_parts) > 1 else ""
            inv_country_obj = getattr(partner_invoice, "country_id", False) if partner_invoice else False
            inv_country = (getattr(inv_country_obj, "code", "") or "").strip() if inv_country_obj else ""

            addr_invoice = {
                "Company": (getattr(partner_invoice, "company_name", "") or "") if partner_invoice else "",
                "FirstName": inv_first_name,
                "LastName": inv_last_name,
                "Street": inv_street,
                "HouseNumber": inv_hn or "1",
                "HouseNumberAddition": inv_hs or "",
                "PostalCode": inv_zip,
                "City": inv_city,
                "CountryCode": inv_country or "NL",
            }
            inv_phone = self._monta_pick_phone([partner_invoice, self.partner_id])
            if inv_phone:
                addr_invoice["PhoneNumber"] = inv_phone
            inv_email = self._monta_pick_email([partner_invoice, self.partner_id])
            if inv_email:
                addr_invoice["EmailAddress"] = inv_email

        return {
            "addr_delivery": addr_delivery,
            "addr_invoice": addr_invoice,
            "missing_fields": missing_fields,
            "warnings": warnings,
        }

    def _monta_check_address_before_push(self, cfg=None, log_ref=""):
        """
        Pre-push address check (Step 7).
        Returns (missing_fields, warnings). When use_improved_address_split is OFF
        or this is a pickup-point order (monta_shipper_code set), returns ([], []).
        """
        self.ensure_one()
        if cfg is None:
            cfg = self._monta_config()
        if (
            not cfg
            or not getattr(cfg, "use_improved_address_split", False)
            or bool(getattr(self, "monta_shipper_code", False))
        ):
            return [], []
        info = self._monta_build_improved_addresses(log_ref=log_ref or self.name or "")
        return info["missing_fields"], info["warnings"]

    def _should_push_now(self, min_gap_seconds=2):
        if not self.monta_last_push:
            return True
        delta = fields.Datetime.now() - self.monta_last_push
        try:
            return delta.total_seconds() >= min_gap_seconds
        except Exception:
            return True

    def _monta_config(self):
        return self.env["monta.config"].sudo().get_for_company(self.company_id)

    def _is_company_allowed(self):
        cfg = self._monta_config()
        if not cfg:
            _logger.warning("[Monta Guard] Company not allowed or config missing for %s", self.company_id.display_name)
            return False
        return True

    def _is_allowed_instance(self):
        cfg = self._monta_config()
        if not cfg:
            return False

        ICP = self.env["ir.config_parameter"].sudo()
        web_url = (ICP.get_param("web.base.url") or "").strip().rstrip("/") + "/"
        allowed_conf = (cfg.allowed_base_urls or "").strip()
        if not allowed_conf:
            return True

        allowed_list = [u.strip().rstrip("/") + "/" for u in allowed_conf.split(",") if u.strip()]
        allowed_lower = {a.lower() for a in allowed_list}
        ok = web_url.lower() in allowed_lower

        if not ok:
            _logger.warning("[Monta Guard] Blocked. web.base.url=%s allowed_list=%s", web_url, allowed_list)
            self._create_monta_log(
                {"guard": {"web_base_url": web_url, "allowed_list": allowed_list, "blocked": True}},
                level="info",
                tag="Monta Guard",
                console_summary="[Monta Guard] blocked by instance URL",
            )
        return ok

    def _create_monta_log(self, payload, level="info", tag="Monta API", console_summary=None):
        self.ensure_one()
        valid_level = "info" if level == "warning" else level

        self.env["monta.sale.log"].sudo().create(
            {
                "sale_order_id": self.id,
                "log_data": json.dumps(payload, indent=2, default=str, ensure_ascii=False),
                "level": valid_level,
                "name": f"{tag} {self.name} - {valid_level}",
            }
        )
        (_logger.info if valid_level == "info" else _logger.error)(f"[{tag}] {console_summary or self.name}")

    # ---------------------------------------------------------
    # Payload prep
    # ---------------------------------------------------------
    def _update_monta_packaging_surcharge(self):
        self.ensure_one()
        sudo_self = self.sudo()
        surcharge_lines = sudo_self.order_line.filtered(lambda l: l.is_monta_surcharge)

        if sudo_self.monta_packaging_type == 'single_use':
            if not surcharge_lines:
                # Find or create the surcharge product
                Product = self.env['product.product'].sudo()
                product = Product.search([('default_code', '=', 'monta_single_use_surcharge')], limit=1)
                if not product:
                    # Find the standard UoM (Units)
                    uom = self.env['uom.uom'].sudo().search(
                        [('category_id.name', '=', 'Unit'), ('name', 'in', ('Unit(s)', 'Units', 'Unit'))],
                        limit=1
                    )
                    product = Product.create({
                        'name': 'Single-use packaging surcharge',
                        'type': 'service',
                        'default_code': 'monta_single_use_surcharge',
                        'list_price': 0.25,
                        'sale_ok': True,
                        'purchase_ok': False,
                        'uom_id': uom.id if uom else False,
                        'uom_po_id': uom.id if uom else False,
                    })

                # Create the surcharge order line (skip monta sync hooks for draft orders)
                line_vals = {
                    'order_id': self.id,
                    'product_id': product.id,
                    'name': 'Single-use packaging surcharge',
                    'product_uom_qty': 1.0,
                    'price_unit': 0.25,
                    'is_monta_surcharge': True,
                    'sequence': 999,
                }
                if product.uom_id:
                    line_vals['product_uom'] = product.uom_id.id
                self.with_context(skip_monta_write_hook=True).env['sale.order.line'].sudo().create(line_vals)
        else:
            # Deposit selected — remove any existing surcharge lines
            if surcharge_lines:
                surcharge_lines.sudo().unlink()

    def _update_monta_delivery_speed_surcharge(self):
        self.ensure_one()
        sudo_self = self.sudo()
        
        # Find the product first so we can reliably identify the surcharge line
        Product = self.env['product.product'].sudo()
        product = Product.search([('default_code', '=', 'next_day_delivery')], limit=1)
        if not product:
            product = Product.search([('name', 'ilike', 'Next-day Delivery Monta')], limit=1)
            
        if product:
            surcharge_lines = sudo_self.order_line.filtered(lambda l: l.product_id.id == product.id)
        else:
            surcharge_lines = sudo_self.order_line.filtered(lambda l: getattr(l, 'is_monta_delivery_surcharge', False))

        if getattr(sudo_self, 'monta_delivery_type', False) == 'next_day':
            if not surcharge_lines:
                if not product:
                    # Final fallback to create it
                    uom = self.env['uom.uom'].sudo().search(
                        [('category_id.name', '=', 'Unit'), ('name', 'in', ('Unit(s)', 'Units', 'Unit'))],
                        limit=1
                    )
                    product = Product.create({
                        'name': 'Next-day Delivery Monta',
                        'type': 'service',
                        'default_code': 'next_day_delivery',
                        'list_price': 1.00,
                        'sale_ok': True,
                        'purchase_ok': False,
                        'uom_id': uom.id if uom else False,
                        'uom_po_id': uom.id if uom else False,
                    })

                # Create the surcharge order line
                line_vals = {
                    'order_id': self.id,
                    'product_id': product.id,
                    'name': product.name,
                    'product_uom_qty': 1.0,
                    'price_unit': product.list_price,
                    'is_monta_delivery_surcharge': True,
                    'sequence': 998,
                }
                if product.uom_id:
                    line_vals['product_uom'] = product.uom_id.id
                self.with_context(skip_monta_write_hook=True).env['sale.order.line'].sudo().create(line_vals)
        else:
            # Not next_day — remove any existing surcharge lines
            if surcharge_lines:
                surcharge_lines.sudo().unlink()

    def _check_carrier_quotation(self, force_carrier_id=None, keep_old_carrier=False):
        """
        Ensure our delivery surcharge is reapplied when Odoo recalculates the cart.
        """
        res = super()._check_carrier_quotation(
            force_carrier_id=force_carrier_id,
            keep_old_carrier=keep_old_carrier,
        )
        for order in self:
            order._update_monta_delivery_speed_surcharge()
        return res

    @api.model
    def _monta_convert_qty_to_product_uom(self, product, qty, uom=None):
        """
        Convert qty from uom to product's own unit (product.uom_id) without rounding,
        so fractional results (e.g. 100 Sachet -> 0.1667 Box of 600) can be detected.
        When uom matches product.uom_id (normal orders), returns qty unchanged.
        """
        qty_f = float(qty or 0.0)
        prod_uom = getattr(product, "uom_id", False)
        if (
            uom
            and prod_uom
            and getattr(uom, "id", None)
            and getattr(prod_uom, "id", None)
            and uom.id != prod_uom.id
            and hasattr(uom, "_compute_quantity")
        ):
            return float(uom._compute_quantity(qty_f, prod_uom, round=False))
        return qty_f

    def _prepare_monta_lines(self):
        cfg = self._monta_config()
        use_uom = bool(cfg and getattr(cfg, "convert_uom_and_check_whole_qty", False))
        components = []
        for l in self.order_line:
            if (
                l.product_id
                and l.product_uom_qty > 0
                and not l.is_delivery
                and not getattr(l, "is_monta_surcharge", False)
                and not getattr(l, "is_monta_delivery_surcharge", False)
            ):
                if use_uom:
                    conv_qty = self._monta_convert_qty_to_product_uom(
                        l.product_id, l.product_uom_qty, getattr(l, "product_uom", False)
                    )
                    components.append((l.product_id, conv_qty))
                else:
                    components.append((l.product_id, l.product_uom_qty))
        return self._prepare_monta_lines_from_components(components)


    def _prepare_monta_lines_from_components(self, components):
        """
        Generic helper to build Monta lines from (product, qty) pairs.
        Used by both Sales Order and Stock Picking.
        """
        from math import isfinite
        cfg = self._monta_config()
        use_uom = bool(cfg and getattr(cfg, "convert_uom_and_check_whole_qty", False))
        sku_qty = defaultdict(float)
        sku_product = {}
        missing = []

        for p, qty in components:
            if not p:
                continue

            qty_f = float(qty or 0.0)
            if qty_f <= 0:
                continue

            leaves = expand_to_leaf_components(
                self.env, self.company_id.id, p, qty_f, convert_uom=use_uom
            )
            if not leaves:
                missing.append(f"'{p.display_name}' has no resolvable components.")
                continue

            for comp, q in leaves:
                sku, _src = resolve_sku(comp, env=self.env, allow_synthetic=False)
                if not sku:
                    missing.append(f"Component '{comp.display_name}' is missing a real SKU.")
                    continue

                try:
                    qv = float(q or 0.0)
                    if not isfinite(qv):
                        qv = 0.0
                except Exception:
                    qv = 0.0

                sku_qty[sku] += qv
                sku_product.setdefault(sku, comp)

        if missing:
            self._create_monta_log(
                {"missing_skus": missing},
                level="error",
                tag="Monta SKU check",
                console_summary=f"[Monta SKU check] {len(missing)} missing",
            )
            raise ValidationError("Cannot push to Monta:\n- " + "\n- ".join(missing))

        if use_uom:
            non_whole = []
            for sku, q in sku_qty.items():
                if q <= 0 or abs(q - round(q)) > 1e-6 or int(round(q)) <= 0:
                    comp = sku_product.get(sku)
                    comp_label = getattr(comp, "display_name", sku) if comp else sku
                    prod_uom = getattr(comp, "uom_id", False) if comp else False
                    uom_name = getattr(prod_uom, "name", "") if prod_uom else ""
                    qty_str = f"{q:.6g}"
                    unit_part = f" {uom_name}" if uom_name else ""
                    non_whole.append(
                        f"'{comp_label}' (SKU {sku}): quantity {qty_str}{unit_part} is not a whole number."
                    )
            if non_whole:
                self._create_monta_log(
                    {"non_whole_uom_quantities": non_whole},
                    level="error",
                    tag="Monta UoM check",
                    console_summary=f"[Monta UoM check] {len(non_whole)} non-whole quantity(ies)",
                )
                raise ValidationError(
                    "Cannot push to Monta (quantity is not a whole number in the product's unit of measure):\n- "
                    + "\n- ".join(non_whole)
                )

            lines = [
                {
                    "Sku": sku,
                    "OrderedQuantity": int(round(q)),
                    "Description": sku,
                }
                for sku, q in sku_qty.items()
                if int(round(q)) > 0
            ]
        else:
            # Monta v6 official documentation confirms 'OrderedQuantity' is required
            lines = [
                {
                    "Sku": sku, 
                    "OrderedQuantity": int(q),
                    "Description": sku
                } 
                for sku, q in sku_qty.items() if int(q) > 0
            ]
        
        if not lines:
            raise ValidationError("Order lines expanded to empty/zero quantities in Monta format.")
        return lines

    def _prepare_monta_order_payload(self):
        self.ensure_one()
        cfg = self._monta_config()
        if not cfg:
            raise ValidationError("Monta Configuration missing or company not allowed.")

        use_improved_addr = (
            bool(getattr(cfg, "use_improved_address_split", False))
            and not bool(getattr(self, "monta_shipper_code", False))
        )

        if use_improved_addr:
            log_ref = self.env.context.get("monta_address_log_ref") or self.name or ""
            addr_info = self._monta_build_improved_addresses(log_ref=log_ref)
            if addr_info["missing_fields"]:
                raise ValidationError(
                    "Missing delivery address field(s): " + ", ".join(addr_info["missing_fields"]) + "."
                )
            addr_delivery = addr_info["addr_delivery"]
            addr_invoice = addr_info["addr_invoice"]
        else:
            # Legacy path (switch OFF or pickup point order — kept identical to pre-Step-7)
            partner_invoice = self.partner_invoice_id or self.partner_id
            inv_street, inv_hn, inv_hs = self._split_street(partner_invoice.street or "", partner_invoice.street2 or "")
            inv_full_name = partner_invoice.name or self.partner_id.name or ""
            inv_first_name = inv_full_name.split(" ")[0] if inv_full_name else ""
            inv_last_name = " ".join(inv_full_name.split(" ")[1:]) if len(inv_full_name.split(" ")) > 1 else ""

            addr_invoice = {
                "Company": partner_invoice.company_name or "",
                "FirstName": inv_first_name,
                "LastName": inv_last_name,
                "Street": inv_street,
                "HouseNumber": inv_hn or "1",
                "HouseNumberAddition": inv_hs or "",
                "PostalCode": partner_invoice.zip or "0000AA",
                "City": partner_invoice.city or "TestCity",
                "CountryCode": partner_invoice.country_id.code if partner_invoice.country_id else "NL",
                "PhoneNumber": partner_invoice.phone or self.partner_id.phone or "0000000000",
                "EmailAddress": partner_invoice.email or self.partner_id.email or "test@example.com",
            }

            # Delivery Address
            # For pickup points: Company = Pickup Point Name, Address = Pickup Point Address,
            # but First & Last Name = Consumer's Name, Email & Phone = Consumer's Email & Phone.
            partner_shipping = self.partner_shipping_id or self.partner_id
            ship_street, ship_hn, ship_hs = self._split_street(partner_shipping.street or "", partner_shipping.street2 or "")

            if self.monta_shipper_code:
                # Pickup Point delivery — Name must be Consumer's name, Company = Pickup Point Name
                cust_first_name = inv_first_name
                cust_last_name = inv_last_name
                pickup_company = partner_shipping.company_name or partner_shipping.name or ""
            else:
                ship_full_name = partner_shipping.name or ""
                cust_first_name = ship_full_name.split(" ")[0] if ship_full_name else ""
                cust_last_name = " ".join(ship_full_name.split(" ")[1:]) if len(ship_full_name.split(" ")) > 1 else ""
                pickup_company = partner_shipping.company_name or ""

            addr_delivery = {
                "Company": pickup_company,
                "FirstName": cust_first_name,
                "LastName": cust_last_name,
                "Street": ship_street,
                "HouseNumber": ship_hn or "1",
                "HouseNumberAddition": ship_hs or "",
                "PostalCode": partner_shipping.zip or "0000AA",
                "City": partner_shipping.city or "TestCity",
                "CountryCode": partner_shipping.country_id.code if partner_shipping.country_id else "NL",
                "PhoneNumber": partner_invoice.phone or self.partner_id.phone or partner_shipping.phone or "0000000000",
                "EmailAddress": partner_invoice.email or self.partner_id.email or partner_shipping.email or "test@example.com",
            }

        lines = self._prepare_monta_lines()

        invoice_id_digits = re.sub(r"\D", "", self.name or "")
        webshop_factuur_id = int(invoice_id_digits) if invoice_id_digits else 9999

        prefix = "Test " if cfg.is_staging_mode else ""

        payload = {
            "WebshopOrderId": f"{prefix}{self.name}",
            "Reference": self.client_order_ref or "",
            "ConsumerDetails": {
                "DeliveryAddress": addr_delivery,
                "InvoiceAddress": addr_invoice,
            },
            "Lines": lines,
            "Invoice": {
                "PaymentMethodDescription": "Odoo Order",
                "AmountInclTax": float(self.amount_total or 0.0),
                "TotalTax": float(sum((line.price_tax or 0.0) for line in self.order_line)),
                "WebshopFactuurID": webshop_factuur_id,
                "Currency": self.currency_id.name or "EUR",
            },
        }

        if self.monta_shipper_code:
            payload["ShipperCodes"] = [self.monta_shipper_code]
            if self.monta_shipper_options:
                try:
                    parsed_opts = json.loads(self.monta_shipper_options)
                    if parsed_opts:
                        payload["ShipperOptions"] = parsed_opts
                except Exception:
                    pass
        else:
            # Next Day, 1-Day & 2-Day Delivery Options
            from datetime import timedelta
            if self.monta_delivery_type in ("next_day", "one_day"):
                req_dt = self.monta_requested_delivery_date or (fields.Datetime.now() + timedelta(days=1))
                payload["DeliveryDateRequested"] = fields.Datetime.to_string(req_dt)
                payload["DeliveryOptions"] = [{"Code": "nextday" if self.monta_delivery_type == "next_day" else "oneday", "Value": "true"}]
            elif self.monta_delivery_type == "two_day":
                req_dt = self.monta_requested_delivery_date or (fields.Datetime.now() + timedelta(days=2))
                payload["DeliveryDateRequested"] = fields.Datetime.to_string(req_dt)
                payload["DeliveryOptions"] = [{"Code": "twoday", "Value": "true"}]

        if (cfg.origin or "").strip():
            payload["Origin"] = cfg.origin.strip()

        return payload



    # ---------------------------------------------------------
    # API
    # ---------------------------------------------------------
    def _monta_request(self, method, path, payload=None, headers=None):
        if not self._is_company_allowed():
            return 0, {"note": "Blocked: company not allowed in Monta Configuration"}
        if not self._is_allowed_instance():
            return 0, {"note": "Blocked: instance URL guard"}
        client = MontaClient(self.env, company=self.company_id)
        return client.request(self, method, path, payload=payload, headers=headers)

    def _is_duplicate_exists_error(self, status, body):
        """
        Monta duplicate example:
        {
          "OrderInvalidReasons": [{"Code": 1, "Message": "An order with that Webshop Order ID already exists"}]
        }
        """
        if status != 400 or not isinstance(body, dict):
            return False
        reasons = body.get("OrderInvalidReasons") or []
        for r in reasons:
            msg = (r or {}).get("Message") or ""
            if "already exists" in msg.lower():
                return True
        return False

    def _monta_create(self):
        self.ensure_one()

        if self.monta_bun_import or (self.name and self.name.startswith("BC")):
            self.with_context(skip_monta_write_hook=True).write({"monta_needs_sync": False})
            return

        force = bool(self.env.context.get("force_send_to_monta"))
        if not force and self.monta_sync_state == "sent":
            return

        status, body = self._monta_request("POST", "/order", self._prepare_monta_order_payload())

        Status = self.env["monta.order.status"].sudo()
        account_key = Status._current_account_key() if hasattr(Status, "_current_account_key") else ""

        def upsert_snapshot(order_name, state, http_code, raw):
            now = fields.Datetime.now()
            vals = {
                "monta_account_key": account_key or False,
                "sale_order_id": self.id,
                "order_name": order_name,
                "monta_order_ref": (raw or {}).get("OrderRef")
                or (raw or {}).get("orderRef")
                or (raw or {}).get("id")
                or "",
                "status": state,
                "status_code": http_code if http_code is not None else 0,
                "source": "orders",
                "last_sync": now,
                "status_raw": json.dumps(raw or {}, ensure_ascii=False),
            }

            domain = [("order_name", "=", order_name)]
            try:
                if (
                    account_key
                    and hasattr(Status, "_has_monta_account_key_column")
                    and Status._has_monta_account_key_column()
                ):
                    domain = [
                        "&",
                        ("order_name", "=", order_name),
                        "|",
                        ("monta_account_key", "=", account_key),
                        ("monta_account_key", "=", False),
                    ]
            except Exception:
                domain = [("order_name", "=", order_name)]

            rec = Status.search(domain, limit=1)
            if rec:
                rec.write(vals)
            else:
                Status.create(vals)

        now = fields.Datetime.now()

        # ✅ Treat “already exists” as success (idempotent)
        if self._is_duplicate_exists_error(status, body):
            # This means Monta already has it; mark as sent so system stops retrying.
            self.with_context(skip_monta_write_hook=True).write(
                {
                    "monta_order_id": self.name,
                    "monta_sync_state": "sent",
                    "monta_last_push": now,
                    "monta_needs_sync": False,
                    "monta_retry_count": 0,
                }
            )
            upsert_snapshot(self.name, "sent", status, body)
            self.message_post(body="Monta: Order already existed. Marked as sent in Odoo to prevent duplicate retries.")
            return

        if 200 <= status < 300:
            self.with_context(skip_monta_write_hook=True).write(
                {
                    "monta_order_id": self.name,
                    "monta_sync_state": "sent",
                    "monta_last_push": now,
                    "monta_needs_sync": False,
                    "monta_retry_count": 0,
                }
            )
            speed_dict = dict(self._fields['monta_delivery_type'].selection)
            speed_str = speed_dict.get(self.monta_delivery_type, "Standard") if self.monta_delivery_type else "Standard"
            upsert_snapshot(self.name, "sent", status, body)
            self.message_post(body=f"Order sent to Monta successfully. (Delivery: {speed_str})")
        else:
            # normal error
            if self.monta_retry_count < 1:
                self.with_context(skip_monta_write_hook=True).write(
                    {
                        "monta_sync_state": "error",
                        "monta_needs_sync": True,
                        "monta_retry_count": self.monta_retry_count + 1,
                    }
                )
            else:
                self.with_context(skip_monta_write_hook=True).write(
                    {
                        "monta_sync_state": "error",
                        "monta_needs_sync": False,
                    }
                )
            upsert_snapshot(self.name, "error", status, body)
            self.message_post(body="Failed to send order to Monta.")

    def _monta_delete(self, note="Cancelled from Odoo"):
        self.ensure_one()
        webshop_id = self.monta_order_id or self.name
        headers = {"Content-Type": "application/json-patch+json", "Accept": "application/json"}
        return self._monta_request("DELETE", f"/order/{webshop_id}", {"Note": note}, headers=headers)

    # ---------------------------------------------------------
    # Hooks
    # ---------------------------------------------------------
    def action_confirm(self):
        res = super().action_confirm()
        return res

    @api.model_create_multi
    def create(self, vals_list):
        if any(vals.get("monta_ship_without_mollie") for vals in vals_list if isinstance(vals, dict)):
            if not self._monta_user_can_edit_ship_without_mollie():
                raise AccessError(
                    _("Only Sales Managers and Monta Admins can set 'Ship Without Mollie'.")
                )
        return super().create(vals_list)

    def write(self, vals):
        if "monta_ship_without_mollie" in vals and not self._monta_user_can_edit_ship_without_mollie():
            new_val = bool(vals["monta_ship_without_mollie"])
            if any(bool(order.monta_ship_without_mollie) != new_val for order in self):
                raise AccessError(
                    _("Only Sales Managers and Monta Admins can edit 'Ship Without Mollie'.")
                )

        # Step 8: Detect manual partner_shipping_id change while monta_shipper_code stays set
        manual_ship_warn_orders = []
        if (
            "partner_shipping_id" in vals
            and not self.env.context.get("monta_changing_to_home_delivery")
            and not self.env.context.get("monta_cleaning_pickup_cart")
            and not ("monta_shipper_code" in vals and not vals.get("monta_shipper_code"))
        ):
            new_ship_id = vals.get("partner_shipping_id") or False
            for order in self:
                if order.state == "cancel":
                    continue
                shipper_code = (order.monta_shipper_code or "").strip()
                if not shipper_code:
                    continue
                cur_ship_id = order.partner_shipping_id.id if order.partner_shipping_id else False
                if new_ship_id == cur_ship_id:
                    continue
                cfg = order._monta_config()
                if cfg and getattr(cfg, "home_delivery_only", False):
                    manual_ship_warn_orders.append((order, shipper_code))

        # ✅ prevent recursion: internal monta writes should not re-trigger
        if self.env.context.get("skip_monta_write_hook"):
            res = super().write(vals)
            for order, shipper_code in manual_ship_warn_orders:
                order.message_post(
                    body=(
                        f"⚠️ Monta Integration: Delivery address was changed by hand, but Monta Shipper Code "
                        f"({shipper_code}) is still set. Parcels will still be sent to the "
                        f"pickup point until 'Change to home delivery' is used."
                    ),
                    subtype_xmlid="mail.mt_note",
                    partner_ids=[],
                )
            return res

        tracked_fields = {"partner_id", "order_line", "client_order_ref", "validity_date", "commitment_date"}
        needs_sync = any(f in vals for f in tracked_fields)

        res = super().write(vals)

        for order, shipper_code in manual_ship_warn_orders:
            order.message_post(
                body=(
                    f"⚠️ Monta Integration: Delivery address was changed by hand, but Monta Shipper Code "
                    f"({shipper_code}) is still set. Parcels will still be sent to the "
                    f"pickup point until 'Change to home delivery' is used."
                ),
                subtype_xmlid="mail.mt_note",
                partner_ids=[],
            )

        if needs_sync:
            for order in self:
                if order.monta_bun_import or (order.name and order.name.startswith("BC")):
                    continue
                if order.monta_sync_state == "sent":
                    continue
                order.with_context(skip_monta_write_hook=True).write({"monta_needs_sync": True})

        # Only push when confirmed + needs_sync
        for order in self.filtered(lambda o: o.state in ("sale", "done") and o.monta_needs_sync):
            if not order._is_company_allowed():
                continue
            if order.name and order.name.startswith("BC"):
                continue
            if order.monta_sync_state == "sent":
                continue
            pass

        return res

    # ---------------------------------------------------------
    def action_cancel(self):
        res = super(SaleOrder, self.with_context(monta_cancelling_sale_order=True)).action_cancel()
        for order in self:
            if order.monta_bun_import or order.state != "cancel":
                continue
            # stock.picking.action_cancel() is the single source of truth for Monta cancellation.
            # Correction 5: if the order is now cancelled while a delivery stayed open (refused or waiting
            # for cancel in Monta), post ONE clear internal Log Note on the order.
            open_outgoing = order.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing"
                and not p.monta_bun_import
                and p.state not in ("done", "cancel")
            )
            for p in open_outgoing:
                try:
                    if p.monta_cancel_state == "refused":
                        order.message_post(
                            body=(
                                f"⚠️ Monta Integration: Order is cancelled, but delivery {p.name} still goes out "
                                f"(Monta refused cancel: {p.monta_cancel_error or 'already being handled'})."
                            ),
                            subtype_xmlid="mail.mt_note",
                        )
                    elif p.monta_cancel_state == "pending" or p._monta_has_open_cancel_retry():
                        order.message_post(
                            body=f"⏳ Monta Integration: Order is cancelled, but delivery {p.name} waits for cancel in Monta.",
                            subtype_xmlid="mail.mt_note",
                        )
                except Exception:
                    _logger.exception("[Monta Cancel] Failed posting order-cancelled note on %s for %s", order.name, p.name)

            # Legacy fallback ONLY when the SO had zero outgoing pickings and was pushed at SO level
            has_any_outgoing = bool(order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing"))
            if not has_any_outgoing and order.monta_sync_state == "sent" and order._is_company_allowed():
                try:
                    status, body = order._monta_delete(note="Cancelled")
                    if not (isinstance(status, int) and (200 <= status < 300 or status == 404)):
                        order.message_post(
                            body=f"⚠️ Monta Integration: Order cancel returned HTTP {status}: {body}",
                            subtype_xmlid="mail.mt_note",
                        )
                except Exception as exc:
                    _logger.warning("[Monta Cancel] Legacy SO-level delete failed for %s: %s", order.name, exc)
        return res

    # ---------------------------------------------------------------------
    # Wrapper method expected by monta.order.status button
    # ---------------------------------------------------------------------
    def _action_send_to_monta(self):
        """
        Called from monta.order.status button.
        Supports force send using context key: force_send_to_monta=True
        """
        sent_any = False
        queued_any = False
        for order in self:
            if order.monta_bun_import:
                continue
            if not order._is_company_allowed():
                continue

            force = bool(order.env.context.get("force_send_to_monta"))
            if not force and order.monta_order_id:
                continue

            if force:
                order.with_context(skip_monta_write_hook=True).write({"monta_needs_sync": False, "monta_retry_count": 0})

            # Instead of SO-based create, trigger the first eligible outgoing picking
            pickings = order.picking_ids.filtered(lambda p: p._is_monta_push_eligible())
            if pickings:
                # Trigger for all relevant pickings that haven't been pushed yet (or all if forced)
                to_push = pickings if force else pickings.filtered(lambda p: not p.monta_pushed)
                
                # Safety feature for Staging/Testing: 
                # If this is a subscription order, ONLY push the single absolute newest renewal delivery.
                # This prevents accidentally pushing older, historical unpushed deliveries (e.g. from previous periods).
                f = order._fields
                is_sub = (
                    ('is_subscription' in f and order.is_subscription)
                    or ('plan_id' in f and bool(order.plan_id))
                    or ('subscription_state' in f and getattr(order, 'subscription_state', '') in ('2_renewal', '3_progress', '4_paused'))
                    or any('Subscription Renewal' in (p.origin or '') for p in order.picking_ids)
                )
                if is_sub and to_push:
                    # Find all non-cancelled renewal pickings overall
                    all_renewals = order.picking_ids.filtered(
                        lambda p: p.picking_type_code == "outgoing"
                        and p.state not in ("cancel", "done")
                        and 'Subscription Renewal' in (p.origin or '')
                    )
                    if all_renewals:
                        latest_renewal = all_renewals.sorted(
                            key=lambda p: (p.create_date or fields.Datetime.now(), p.id),
                            reverse=True
                        )[0]
                        # Filter to_push to only include the absolute newest renewal picking
                        to_push = to_push.filtered(lambda p: p.id == latest_renewal.id)
                    
                for p in to_push:
                    res = p.with_context(monta_create_delivery=True).action_push_to_monta()
                    if res is True:
                        sent_any = True
                    elif res == "queued":
                        queued_any = True
            else:
                # Fallback to SO-based create if no picking exists? 
                # (User said "only Send order on that time when delivery is triggered", so maybe skip)
                pass

        if sent_any:
            return True
        if queued_any:
            return "queued"
        return False

    def action_manual_send_to_monta(self):
        return self.with_context(force_send_to_monta=True)._action_send_to_monta()

    def action_monta_bun_import_again(self):
        """Monta Admins only: re-import a cancelled BUN/Portal order when all its deliveries are also cancelled."""
        self.ensure_one()
        return self.env["monta.outbound.import.service"].reimport_cancelled_order(
            source_record=self,
        )

