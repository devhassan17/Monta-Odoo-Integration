# -*- coding: utf-8 -*-
from odoo import api, fields, models, _


class MontaChangeHomeDeliveryWizard(models.TransientModel):
    _name = "monta.change.home.delivery.wizard"
    _description = "Change Pickup Point Order to Home Delivery"

    sale_order_id = fields.Many2one(
        comodel_name="sale.order",
        string="Sales Order",
        required=True,
        readonly=True,
    )
    customer_id = fields.Many2one(
        comodel_name="res.partner",
        related="sale_order_id.partner_id",
        string="Customer",
        readonly=True,
    )
    commercial_partner_id = fields.Many2one(
        comodel_name="res.partner",
        related="sale_order_id.partner_id.commercial_partner_id",
        string="Commercial Partner",
        readonly=True,
    )
    current_shipping_id = fields.Many2one(
        comodel_name="res.partner",
        related="sale_order_id.partner_shipping_id",
        string="Current Delivery Address",
        readonly=True,
    )
    current_shipper_code = fields.Char(
        related="sale_order_id.monta_shipper_code",
        string="Current Shipper Code",
        readonly=True,
    )
    partner_shipping_id = fields.Many2one(
        comodel_name="res.partner",
        string="New Delivery Address",
        required=True,
        domain="[('commercial_partner_id', '=', commercial_partner_id)]",
    )
    pickup_address_warning = fields.Char(
        string="Pickup Address Warning",
        compute="_compute_address_warnings",
    )
    incomplete_address_warning = fields.Char(
        string="Incomplete Address Warning",
        compute="_compute_address_warnings",
    )

    @api.depends("partner_shipping_id", "sale_order_id")
    def _compute_address_warnings(self):
        for wiz in self:
            wiz.pickup_address_warning = False
            wiz.incomplete_address_warning = False
            partner = wiz.partner_shipping_id
            so = wiz.sale_order_id
            if not partner or not so:
                continue
            missing = so._monta_partner_missing_address_fields(partner)
            if missing:
                wiz.incomplete_address_warning = _(
                    "This address is incomplete (missing: %s). Choose an address with street, postcode, city, and country."
                ) % ", ".join(missing)
            if so._monta_partner_looks_like_pickup(partner):
                wiz.pickup_address_warning = _(
                    "This looks like a pickup point. Please double-check that you selected a home or business address."
                )

    def action_confirm(self):
        self.ensure_one()
        self.sale_order_id._monta_change_to_home_delivery(self.partner_shipping_id)
        return {"type": "ir.actions.act_window_close"}

