# -*- coding: utf-8 -*-
import json
import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class MontaSaleLog(models.Model):
    _name = "monta.sale.log"
    _description = "Monta API logs"
    _order = "id desc"

    name = fields.Char(string="Log Name", index=True)
    sale_order_id = fields.Many2one(
        "sale.order", string="Sale Order", ondelete="cascade", index=True
    )
    picking_id = fields.Many2one(
        "stock.picking", string="Picking", ondelete="set null", index=True
    )
    sku = fields.Char(string="SKU", index=True)
    category = fields.Char(string="Category", index=True)
    log_data = fields.Text(string="Log JSON")
    level = fields.Selection(
        [("info", "Info"), ("error", "Error")],
        default="info",
        index=True,
    )

    @api.model
    def log_event(
        self,
        name,
        payload,
        level="info",
        sale_order=None,
        picking=None,
        sku=None,
        category=None,
    ):
        """Unified helper to write structured entries into the single Monta log."""
        valid_level = "error" if level == "error" else "info"
        if isinstance(payload, str):
            serialized = payload
        else:
            serialized = json.dumps(payload, indent=2, default=str, ensure_ascii=False)

        vals = {
            "name": name,
            "sale_order_id": sale_order.id if sale_order else False,
            "picking_id": picking.id if picking else False,
            "sku": sku or False,
            "category": category or False,
            "log_data": serialized,
            "level": valid_level,
        }
        rec = self.sudo().create(vals)
        log_fn = _logger.error if valid_level == "error" else _logger.info
        log_fn("[Monta Log] %s", name)
        return rec
