# -*- coding: utf-8 -*-
from odoo import fields, models


class MontaBunDryRunWizard(models.TransientModel):
    _name = "monta.bun.dry.run.wizard"
    _description = "Bundles (BUN) Import Dry Run Preview (Read-Only)"

    checked_count = fields.Integer(string="Orders Checked", readonly=True)
    would_create_count = fields.Integer(string="Would Create", readonly=True)
    already_imported_count = fields.Integer(string="Already Imported", readonly=True)
    unknown_sku_count = fields.Integer(string="Orders With Unknown SKUs", readonly=True)
    pages_scanned = fields.Integer(string="Pages Scanned", readonly=True)
    has_more = fields.Boolean(string="More Pages Available", readonly=True)
    note = fields.Char(string="Note", readonly=True)
    currency_id = fields.Many2one("res.currency", string="Currency", readonly=True)
    line_ids = fields.One2many("monta.bun.dry.run.line", "wizard_id", string="Preview Lines", readonly=True)


class MontaBunDryRunLine(models.TransientModel):
    _name = "monta.bun.dry.run.line"
    _description = "Bundles (BUN) Import Dry Run Line (No Customer PII)"
    _order = "shipped_at desc, id asc"

    wizard_id = fields.Many2one("monta.bun.dry.run.wizard", required=True, ondelete="cascade")
    webshop_order_id = fields.Char(string="Order Number", readonly=True)
    shipped_at = fields.Datetime(string="Shipped Date", readonly=True)
    products_summary = fields.Char(string="Products & Quantities", readonly=True)
    total_qty = fields.Float(string="Total Qty", readonly=True)
    unknown_skus = fields.Char(string="Unknown SKUs", readonly=True)
    already_imported = fields.Boolean(string="Already Imported", readonly=True)
    currency_id = fields.Many2one("res.currency", related="wizard_id.currency_id", readonly=True)
    estimated_total = fields.Monetary(string="Estimated Total Price", currency_field="currency_id", readonly=True)

