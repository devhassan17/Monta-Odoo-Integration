# -*- coding: utf-8 -*-
from odoo import fields, models, tools


class MontaProductLotCheck(models.Model):
    """
    Read-only SQL view listing active storable products that currently have
    tracking = 'none' while having one or more stock.lot records in Odoo.
    Never modifies any product. Restricted to Sales Managers and Monta Admins.
    """
    _name = "monta.product.lot.check"
    _description = "Products: Check Lot Tracking (Read-Only)"
    _auto = False
    _rec_name = "product_id"
    _order = "last_lot_use desc nulls last, lot_count desc, id asc"

    product_id = fields.Many2one(
        "product.product",
        string="Product",
        readonly=True,
    )
    sku = fields.Char(
        string="SKU",
        readonly=True,
    )
    lot_count = fields.Integer(
        string="Number of Lots",
        readonly=True,
    )
    last_lot_use = fields.Datetime(
        string="Last Use of a Lot",
        readonly=True,
    )
    qty_available = fields.Float(
        string="Stock Now",
        readonly=True,
    )
    company_id = fields.Many2one(
        "res.company",
        string="Company",
        readonly=True,
    )

    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        # Odoo 18 uses product_template.type = 'consu' AND is_storable = TRUE;
        # fallback to type = 'product' if is_storable column is absent.
        self.env.cr.execute(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_name = 'product_template'
              AND column_name = 'is_storable'
            LIMIT 1
            """
        )
        has_is_storable = bool(self.env.cr.fetchone())
        if has_is_storable:
            storable_clause = "(pt.type = 'consu' AND pt.is_storable IS TRUE)"
        else:
            storable_clause = "(pt.type = 'product')"

        self.env.cr.execute(
            f"""
            CREATE OR REPLACE VIEW {self._table} AS (
                SELECT
                    pp.id AS id,
                    pp.id AS product_id,
                    COALESCE(NULLIF(pp.monta_sku, ''), NULLIF(pp.default_code, '')) AS sku,
                    lot_stats.lot_count AS lot_count,
                    ml_stats.last_lot_use AS last_lot_use,
                    COALESCE(q_stats.qty_available, 0.0) AS qty_available,
                    pt.company_id AS company_id
                FROM product_product pp
                JOIN product_template pt ON pt.id = pp.product_tmpl_id
                JOIN (
                    SELECT
                        sl.product_id,
                        COUNT(DISTINCT sl.id)::int AS lot_count
                    FROM stock_lot sl
                    GROUP BY sl.product_id
                    HAVING COUNT(DISTINCT sl.id) >= 1
                ) lot_stats ON lot_stats.product_id = pp.id
                LEFT JOIN (
                    SELECT
                        sml.product_id,
                        MAX(sml.date) AS last_lot_use
                    FROM stock_move_line sml
                    WHERE sml.lot_id IS NOT NULL
                      AND sml.state = 'done'
                    GROUP BY sml.product_id
                ) ml_stats ON ml_stats.product_id = pp.id
                LEFT JOIN (
                    SELECT
                        sq.product_id,
                        SUM(sq.quantity) AS qty_available
                    FROM stock_quant sq
                    JOIN stock_location sloc ON sloc.id = sq.location_id
                    WHERE sloc.usage = 'internal'
                    GROUP BY sq.product_id
                ) q_stats ON q_stats.product_id = pp.id
                WHERE pp.active IS TRUE
                  AND pt.active IS TRUE
                  AND pt.tracking = 'none'
                  AND {storable_clause}
            )
            """
        )
