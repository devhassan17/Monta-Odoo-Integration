# -*- coding: utf-8 -*-
import json
from collections import defaultdict

from odoo import Command, api, fields, models, _
from odoo.exceptions import AccessError, UserError

from ..utils.sku import resolve_sku


class MontaUseMontaProductsWizard(models.TransientModel):
    _name = "monta.use.monta.products.wizard"
    _description = "Use Monta's Shipped Products on Delivery"

    picking_id = fields.Many2one(
        comodel_name="stock.picking",
        string="Delivery",
        required=True,
        readonly=True,
    )
    sale_order_name = fields.Char(
        string="Sales Order",
        compute="_compute_header_info",
        compute_sudo=True,
        readonly=True,
    )
    monta_webshop_order_id = fields.Char(
        related="picking_id.monta_webshop_order_id",
        string="Monta Order ID",
        readonly=True,
    )
    monta_weight_diff_display = fields.Char(
        related="picking_id.monta_weight_diff_display",
        string="Weight Diff",
        readonly=True,
    )
    line_ids = fields.One2many(
        comodel_name="monta.use.monta.products.wizard.line",
        inverse_name="wizard_id",
        string="Product Changes",
    )
    resolution_warning = fields.Text(
        string="Product Selection Needed",
        compute="_compute_resolution_warning",
    )

    @api.depends("picking_id")
    def _compute_header_info(self):
        for wiz in self:
            so = wiz.picking_id.sudo().sale_id if wiz.picking_id else False
            wiz.sale_order_name = so.name if so else ""

    @api.depends("line_ids.product_id", "line_ids.needs_choice", "line_ids.sku", "line_ids.qty_monta", "line_ids.is_unknown_sku")
    def _compute_resolution_warning(self):
        for wiz in self:
            msgs = []
            for ln in wiz.line_ids:
                if (ln.qty_monta or 0.0) <= 1e-6:
                    continue
                if ln.is_unknown_sku and not ln.product_id:
                    msgs.append(
                        f"SKU '{ln.sku}' is unknown in Odoo. Choose the product to deduct from stock."
                    )
                elif ln.needs_choice and not ln.product_id:
                    msgs.append(
                        f"Multiple products share SKU '{ln.sku}'. Choose the exact product Monta shipped."
                    )
                elif ln.needs_choice and ln.product_id:
                    msgs.append(
                        f"Multiple products share SKU '{ln.sku}' — verify the selected product ({ln.product_id.display_name})."
                    )
            wiz.resolution_warning = "\n".join(msgs) if msgs else False

    @api.model_create_multi
    def create(self, vals_list):
        wizards = super().create(vals_list)
        for wiz in wizards:
            if wiz.picking_id and not wiz.line_ids:
                wiz._populate_lines_from_picking()
        return wizards

    def _populate_lines_from_picking(self):
        self.ensure_one()
        picking = self.picking_id
        if not picking:
            return

        # 1. Read Monta's actual lines (from monta_actual_lines_json, fallback to status_raw)
        monta_map = {}
        raw_actual = (getattr(picking, "monta_actual_lines_json", "") or "").strip()
        if raw_actual:
            try:
                monta_map = picking._monta_normalize_sku_qty_map(json.loads(raw_actual))
            except Exception:
                monta_map = {}

        if not monta_map and "monta.order.status" in self.env and picking.monta_webshop_order_id:
            snap = self.env["monta.order.status"].sudo().search(
                [("order_name", "=", picking.monta_webshop_order_id)], limit=1
            )
            if snap and snap.status_raw:
                try:
                    parsed = json.loads(snap.status_raw)
                    ord_p = parsed.get("order") if isinstance(parsed, dict) else None
                    ord_lines, _fly = picking._monta_extract_order_lines_from_payload(ord_p)
                    if ord_lines:
                        monta_map = ord_lines
                except Exception:
                    pass

        # 2. Index current open moves on the picking (and ordered products on SO)
        active_moves = picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        odoo_qty_by_pid = defaultdict(float)
        odoo_prod_by_pid = {}
        odoo_sku_by_pid = {}
        ordered_prods_by_sku_up = defaultdict(list)

        for m in active_moves:
            if not m.product_id:
                continue
            pid = m.product_id.id
            odoo_qty_by_pid[pid] += float(m.product_uom_qty or 0.0)
            odoo_prod_by_pid[pid] = m.product_id
            msku, _src = resolve_sku(m.product_id, env=self.env, allow_synthetic=False)
            odoo_sku_by_pid[pid] = msku or ""
            if msku:
                if m.product_id not in ordered_prods_by_sku_up[msku.upper()]:
                    ordered_prods_by_sku_up[msku.upper()].append(m.product_id)

        so = picking.sudo().sale_id
        if so:
            for sol in so.order_line:
                if sol.product_id and sol.product_uom_qty > 0:
                    ssku, _src = resolve_sku(sol.product_id, env=self.env, allow_synthetic=False)
                    if ssku and sol.product_id not in ordered_prods_by_sku_up[ssku.upper()]:
                        ordered_prods_by_sku_up[ssku.upper()].append(sol.product_id)

        line_cmds = []
        covered_pids = set()

        # 3. Create one wizard line per Monta-shipped SKU
        for sku in sorted(monta_map.keys(), key=lambda s: s.upper()):
            qty_monta = float(monta_map[sku] or 0.0)
            candidates = picking._monta_find_products_for_sku(sku)
            ordered_matches = ordered_prods_by_sku_up.get(sku.upper()) or []
            suggested_prod = False
            needs_choice = False
            is_unknown = False
            status_note = ""

            if len(candidates) == 0:
                is_unknown = True
                needs_choice = True
                status_note = _("Unknown SKU in Odoo — choose product")
            elif len(candidates) == 1:
                suggested_prod = candidates[0]
                needs_choice = False
                status_note = _("Matched")
            else:
                # Multiple products share this SKU (e.g. ML250W / ML1000W)
                needs_choice = True
                if len(ordered_matches) == 1 and ordered_matches[0].id in candidates.ids:
                    suggested_prod = ordered_matches[0]
                    status_note = _("Multiple products share this SKU (suggested from order — verify or choose)")
                else:
                    suggested_prod = False
                    status_note = _("Multiple products share this SKU — choose product")

            qty_odoo = 0.0
            if suggested_prod and suggested_prod.id in odoo_qty_by_pid:
                qty_odoo = odoo_qty_by_pid[suggested_prod.id]
                covered_pids.add(suggested_prod.id)

            line_cmds.append(
                Command.create({
                    "sku": sku,
                    "product_id": suggested_prod.id if suggested_prod else False,
                    "candidate_product_ids": [Command.set(candidates.ids)] if candidates else [],
                    "qty_odoo": qty_odoo,
                    "qty_monta": qty_monta,
                    "needs_choice": needs_choice,
                    "is_unknown_sku": is_unknown,
                    "status_note": status_note,
                })
            )

        # 4. Add lines for storable products currently on the picking that were NOT shipped by Monta
        #    (DISC and other non-storable products keep their ordered quantity and are not shown here)
        for pid, qty_odoo in odoo_qty_by_pid.items():
            if pid in covered_pids:
                continue
            prod = odoo_prod_by_pid[pid]
            if not picking._monta_is_storable_product(prod):
                continue
            sku = odoo_sku_by_pid.get(pid, "")
            line_cmds.append(
                Command.create({
                    "sku": sku,
                    "product_id": prod.id,
                    "qty_odoo": qty_odoo,
                    "qty_monta": 0.0,
                    "needs_choice": False,
                    "is_unknown_sku": False,
                    "status_note": _("Not shipped by Monta (will be set to 0)"),
                })
            )

        if line_cmds:
            self.write({"line_ids": line_cmds})

    def action_confirm(self):
        self.ensure_one()
        picking = self.picking_id
        if not picking._monta_user_can_use_monta_products():
            raise AccessError(
                _("Only Inventory Managers and Monta Admins can use 'Use Monta's products'.")
            )

        missing_skus = []
        specs = []
        for ln in self.line_ids:
            q_monta = float(ln.qty_monta or 0.0)
            if q_monta > 1e-6 and not ln.product_id:
                if ln.is_unknown_sku:
                    missing_skus.append(f"{ln.sku} (unknown SKU)")
                else:
                    missing_skus.append(f"{ln.sku} (multiple products share this SKU)")
            specs.append({
                "sku": ln.sku,
                "product": ln.product_id,
                "qty_monta": q_monta,
            })

        if missing_skus:
            raise UserError(
                _("Choose a product in the window first for: %s.") % ", ".join(missing_skus)
            )

        result = picking._monta_apply_monta_products_and_close(specs)
        if not result.get("closed"):
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Delivery Left Open"),
                    "message": result.get("message") or _("Delivery could not be closed yet."),
                    "type": "warning",
                    "sticky": True,
                    "next": {"type": "ir.actions.act_window_close"},
                },
            }
        return {"type": "ir.actions.act_window_close"}


class MontaUseMontaProductsWizardLine(models.TransientModel):
    _name = "monta.use.monta.products.wizard.line"
    _description = "Use Monta's Shipped Products Line"

    wizard_id = fields.Many2one(
        comodel_name="monta.use.monta.products.wizard",
        required=True,
        ondelete="cascade",
    )
    sku = fields.Char(string="Monta SKU", readonly=True)
    candidate_product_ids = fields.Many2many(
        comodel_name="product.product",
        string="Matching Products",
    )
    has_candidates = fields.Boolean(compute="_compute_has_candidates")
    product_id = fields.Many2one(
        comodel_name="product.product",
        string="Product",
    )
    qty_odoo = fields.Float(string="Quantity in Odoo", readonly=True)
    qty_monta = fields.Float(string="Quantity Shipped by Monta", readonly=True)
    needs_choice = fields.Boolean(string="Choose Product", readonly=True)
    is_unknown_sku = fields.Boolean(string="Unknown SKU", readonly=True)
    status_note = fields.Char(string="Status", readonly=True)

    @api.depends("candidate_product_ids")
    def _compute_has_candidates(self):
        for ln in self:
            ln.has_candidates = bool(ln.candidate_product_ids)
