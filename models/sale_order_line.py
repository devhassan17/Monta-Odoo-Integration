# -*- coding: utf-8 -*-
import logging

from odoo import fields, models

_logger = logging.getLogger(__name__)


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    is_monta_surcharge = fields.Boolean(
        string="Is Monta Packaging Surcharge",
        default=False,
        copy=False,
        help="Flag indicating this line represents a Monta packaging surcharge.",
    )
    is_monta_delivery_surcharge = fields.Boolean(
        string="Is Monta Delivery Speed Surcharge",
        default=False,
        copy=False,
        help="Flag indicating this line represents a Monta delivery speed surcharge.",
    )

    def _touch_parent_for_monta(self, orders=None):
        orders = orders if orders is not None else self.mapped("order_id")
        orders = orders.filtered(
            lambda o: o.state in ("sale", "done") and not getattr(o, "monta_bun_import", False)
        )
        if not orders:
            return

        # Mark orders for sync; actual push handled elsewhere (cron/manual/order hooks)
        orders.write({"monta_needs_sync": True})

    def _monta_collect_reduced_sent_lines(self, is_unlink=False, new_qty_val=None):
        """
        Fix 4b: Before a confirmed SO line is reduced or removed, check if
        validate_only_on_monta_shipped is ON and the order has an open outgoing delivery
        already sent or pending at Monta. Returns per-order snapshot list.
        """
        if self.env.context.get("skip_monta_write_hook") or self.env.context.get("monta_automated_close"):
            return []
        Config = self.env["monta.config"].sudo()
        by_order = {}
        for line in self:
            order = line.order_id
            if not order or order.state not in ("sale", "done") or getattr(order, "monta_bun_import", False):
                continue
            prod = line.product_id
            if not prod or getattr(prod, "type", False) == "service":
                continue
            if getattr(line, "is_monta_surcharge", False) or getattr(line, "is_monta_delivery_surcharge", False):
                continue
            old_qty = float(line.product_uom_qty or 0.0)
            new_qty = 0.0 if is_unlink else float(new_qty_val if new_qty_val is not None else old_qty)
            if new_qty >= old_qty - 1e-6:
                continue
            cfg = Config.get_for_company(order.company_id)
            if not cfg or not cfg.validate_only_on_monta_shipped:
                continue
            open_sent = order.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing"
                and not getattr(p, "monta_bun_import", False)
                and p.state not in ("done", "cancel")
                and (p.monta_pushed or p.monta_push_state == "pending")
                and getattr(p, "monta_cancel_state", "none") != "cancelled"
            )
            if not open_sent:
                continue
            entry = by_order.setdefault(
                order.id,
                {"order": order, "cfg": cfg, "pickings": open_sent, "changes": []},
            )
            entry["changes"].append({
                "product": prod,
                "uom": line.product_uom or prod.uom_id,
                "old_qty": old_qty,
                "new_qty": new_qty,
                "removed": bool(is_unlink or new_qty <= 1e-6),
            })
        return list(by_order.values())

    def _monta_notify_reduced_sent_lines(self, entries):
        """
        Fix 4b: After SO line reduction/removal on an open sent/pending delivery:
          - If Odoo cancelled all active moves on a sent delivery (making it 'cancel'
            even though Monta was never cancelled), keep the delivery open with detached
            move(s) so stock goes down when Monta ships.
          - Post ONE internal note and ONE alert to alert users: 'Monta still has the old quantity'.
        """
        if not entries:
            return
        Move = self.env["stock.move"].sudo()
        for entry in entries:
            order = entry["order"]
            cfg = entry["cfg"]
            pickings = entry["pickings"].filtered(lambda p: p.exists())
            changes = entry["changes"]
            if not order.exists() or not pickings or not changes:
                continue

            # If removing the last line caused Odoo to mark a sent/pending picking 'cancel'
            # (without Monta cancel), attach detached move(s) so it stays open for shipment close.
            for p in pickings:
                if (
                    p.state == "cancel"
                    and (p.monta_pushed or p.monta_push_state == "pending")
                    and getattr(p, "monta_cancel_state", "none") != "cancelled"
                ):
                    for ch in changes:
                        if not ch["removed"] or ch["old_qty"] <= 1e-6:
                            continue
                        prod = ch["product"]
                        uom = ch["uom"] or prod.uom_id
                        mvals = {
                            "name": prod.display_name,
                            "picking_id": p.id,
                            "product_id": prod.id,
                            "product_uom_qty": ch["old_qty"],
                            "product_uom": uom.id,
                            "location_id": p.location_id.id,
                            "location_dest_id": p.location_dest_id.id,
                            "company_id": p.company_id.id,
                        }
                        if "sale_line_id" in Move._fields:
                            mvals["sale_line_id"] = False
                        dm = Move.with_context(monta_skip_push=True).create(mvals)
                        if hasattr(dm, "_action_confirm"):
                            dm.with_context(monta_skip_push=True)._action_confirm(merge=False)

            parts = []
            for ch in changes:
                pname = ch["product"].display_name
                if ch["removed"]:
                    parts.append(f"{pname} (removed, old qty {ch['old_qty']:g})")
                else:
                    parts.append(f"{pname} ({ch['old_qty']:g} -> {ch['new_qty']:g})")
            detail_txt = "; ".join(parts)
            pick_names = ", ".join(pickings.mapped("name"))
            note_msg = (
                f"⚠️ Monta Integration: Order {order.name} was changed after sending "
                f"({pick_names}) — Monta still has the old quantity. Changes: {detail_txt}."
            )
            try:
                order.sudo().message_post(
                    body=note_msg,
                    subtype_xmlid="mail.mt_note",
                    partner_ids=[],
                )
            except Exception:
                _logger.exception("[Monta] Failed posting reduced-qty note on %s", order.name)
            try:
                cfg.notify_alert(
                    subject=f"Monta still has the old quantity: {order.name}",
                    body_text=note_msg,
                    target_record=pickings[:1] or order,
                )
            except Exception:
                _logger.exception("[Monta] Failed sending reduced-qty alert for %s", order.name)

    def create(self, vals_list):
        if self.env.context.get("monta_no_extra_so_line"):
            return self.browse()
        recs = super().create(vals_list)
        try:
            recs._touch_parent_for_monta()
        except Exception as e:
            _logger.error("[Monta Sync] touch after create failed: %s", e, exc_info=True)
        return recs

    def write(self, vals):
        reduced_entries = (
            self._monta_collect_reduced_sent_lines(is_unlink=False, new_qty_val=vals.get("product_uom_qty"))
            if "product_uom_qty" in vals
            else []
        )
        res = super().write(vals)
        if reduced_entries:
            self._monta_notify_reduced_sent_lines(reduced_entries)
        try:
            watched = {"product_id", "product_uom_qty", "name", "price_unit", "tax_id"}
            if watched.intersection(vals):
                self._touch_parent_for_monta()
        except Exception as e:
            _logger.error("[Monta Sync] touch after write failed: %s", e, exc_info=True)
        return res

    def unlink(self):
        orders = self.mapped("order_id")
        reduced_entries = self._monta_collect_reduced_sent_lines(is_unlink=True)
        res = super().unlink()
        if reduced_entries:
            self._monta_notify_reduced_sent_lines(reduced_entries)
        try:
            # Keep same behavior: mark orders after removing lines
            self._touch_parent_for_monta(orders=orders)
        except Exception as e:
            _logger.error("[Monta Sync] touch after unlink failed: %s", e, exc_info=True)
        return res

    def _action_launch_stock_rule(self, *args, **kwargs):
        """Bypass stock rules (prevent picking generation) for subscription orders ONLY in Monta-enabled companies, or when linking pre-shipped BUN deliveries."""
        if self.env.context.get("monta_skip_stock_rule"):
            return True
        sub_lines = self.env['sale.order.line']
        normal_lines = self.env['sale.order.line']
        Config = self.env['monta.config'].sudo()

        for line in self:
            order = line.order_id
            # Only apply subscription bypass if Monta is enabled for this specific company
            monta_cfg = Config.get_for_company(order.company_id)
            if not monta_cfg:
                normal_lines |= line
                continue

            f = order._fields
            is_sub = (
                ('is_subscription' in f and order.is_subscription)
                or ('plan_id' in f and bool(order.plan_id))
                or ('subscription_state' in f and getattr(order, 'subscription_state', '') in ('2_renewal', '3_progress', '4_paused'))
            )
            if is_sub:
                sub_lines |= line
            else:
                normal_lines |= line

        if sub_lines:
            _logger.info(
                "[Monta SO Hook] Bypassing stock rule generation for subscription SO lines in Monta company: %s",
                sub_lines.ids
            )

        if normal_lines:
            tracked_orders = normal_lines.mapped("order_id").filtered(
                lambda o: o.state in ("sale", "done") and not getattr(o, "monta_bun_import", False)
            )
            before_pick_ids = set(tracked_orders.mapped("picking_ids").ids) if tracked_orders else set()
            res = super(SaleOrderLine, normal_lines)._action_launch_stock_rule(*args, **kwargs)
            if tracked_orders and not self.env.context.get("monta_skip_push"):
                new_picks = tracked_orders.mapped("picking_ids").filtered(
                    lambda p: p.id not in before_pick_ids
                    and p.picking_type_code == "outgoing"
                    and p.state not in ("done", "cancel")
                    and not p.monta_pushed
                    and p.monta_push_state not in ("pending", "sent", "error")
                )
                for p in new_picks:
                    p_ctx = p.with_context(monta_from_action_confirm=True)
                    if p_ctx._is_monta_push_eligible():
                        p_ctx.action_push_to_monta()
            return res

        return True

