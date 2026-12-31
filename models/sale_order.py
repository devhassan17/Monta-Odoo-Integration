# -*- coding: utf-8 -*-
import json
import logging
import re
from collections import defaultdict
from datetime import date, datetime

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from ..services.monta_client import MontaClient
from ..utils.address import split_street, split_street_legacy, split_street_safe
from ..utils.pack import expand_to_leaf_components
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

    def _prepare_monta_lines(self):
        components = [
            (l.product_id, l.product_uom_qty) 
            for l in self.order_line 
            if l.product_id and l.product_uom_qty > 0 
            and not l.is_delivery 
            and not getattr(l, 'is_monta_surcharge', False)
            and not getattr(l, 'is_monta_delivery_surcharge', False)
        ]
        return self._prepare_monta_lines_from_components(components)


    def _prepare_monta_lines_from_components(self, components):
        """
        Generic helper to build Monta lines from (product, qty) pairs.
        Used by both Sales Order and Stock Picking.
        """
        from math import isfinite
        sku_qty = defaultdict(float)
        missing = []

        for p, qty in components:
            if not p:
                continue

            qty_f = float(qty or 0.0)
            if qty_f <= 0:
                continue

            leaves = expand_to_leaf_components(self.env, self.company_id.id, p, qty_f)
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

        if missing:
            self._create_monta_log(
                {"missing_skus": missing},
                level="error",
                tag="Monta SKU check",
                console_summary=f"[Monta SKU check] {len(missing)} missing",
            )
            raise ValidationError("Cannot push to Monta:\n- " + "\n- ".join(missing))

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

        # ✅ prevent recursion: internal monta writes should not re-trigger
        if self.env.context.get("skip_monta_write_hook"):
            return super().write(vals)

        tracked_fields = {"partner_id", "order_line", "client_order_ref", "validity_date", "commitment_date"}
        needs_sync = any(f in vals for f in tracked_fields)

        res = super().write(vals)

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

