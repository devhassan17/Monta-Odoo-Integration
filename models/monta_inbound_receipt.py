# -*- coding: utf-8 -*-
import json
import logging
import threading
from collections import defaultdict
from datetime import timedelta

from odoo import Command, api, fields, models, tools, _
from odoo.exceptions import UserError

from ..services.monta_client import MontaClient
from ..utils.html_markup import Markup

_logger = logging.getLogger(__name__)

_INBOUNDS_PAGE_SIZE = 30
_MAX_INBOUND_PAGES = 200


class MontaInboundEvent(models.Model):
    _name = "monta.inbound.event"
    _description = "Monta Received Inbound Event (Idempotency & Audit)"
    _order = "monta_inbound_id desc"
    _rec_name = "monta_inbound_id"

    monta_inbound_id = fields.Integer(string="Monta Inbound ID", required=True, index=True)
    inbound_type = fields.Char(string="Type", index=True)
    sku = fields.Char(string="SKU", index=True)
    quantity = fields.Float(string="Quantity Received")
    received_at = fields.Datetime(string="Monta Receipt Timestamp")
    forecast_reference = fields.Char(string="Forecast Reference (PO)", index=True)
    inbound_reference = fields.Char(string="Inbound Reference")
    quarantaine = fields.Boolean(string="Quarantine")

    product_id = fields.Many2one("product.product", string="Primary Product", ondelete="set null")
    purchase_order_id = fields.Many2one("purchase.order", string="Purchase Order", ondelete="set null")
    picking_id = fields.Many2one("stock.picking", string="Receipt Picking", ondelete="set null")

    state = fields.Selection(
        selection=[
            ("to_book", "Waiting to be booked"),
            ("booked", "Booked & Validated"),
            ("draft_unforecasted", "Draft Receipt Created (No Forecast)"),
            ("needs_review", "Needs Human Review"),
            ("ignored_return", "Ignored (Customer Return)"),
            ("error", "Error"),
        ],
        string="Status",
        default="to_book",
        required=True,
        index=True,
    )
    note = fields.Text(string="Notes")
    raw_json = fields.Text(string="Raw Payload")

    _sql_constraints = [
        (
            "monta_inbound_id_uniq",
            "unique(monta_inbound_id)",
            "Each Monta Inbound ID can only be processed once.",
        ),
    ]


class MontaInboundReceiptService(models.AbstractModel):
    _name = "monta.inbound.receipt.service"
    _description = "Synchronize received Monta /inbounds into Odoo Monta/IN receipts"

    @api.model
    def _resolve_target_company(self, cfg):
        if cfg.bun_company_id:
            return cfg.bun_company_id
        if cfg.allowed_company_ids:
            return cfg.allowed_company_ids[0]
        return self.env.company

    @api.model
    def _resolve_monta_dest_location(self, cfg, company):
        if cfg.bun_location_id:
            return cfg.bun_location_id
        if cfg.inbound_picking_type_id and cfg.inbound_picking_type_id.default_location_dest_id:
            return cfg.inbound_picking_type_id.default_location_dest_id
        wh = self.env["stock.warehouse"].sudo().search([("company_id", "=", company.id)], limit=1)
        return wh.lot_stock_id if wh else self.env["stock.location"]

    @api.model
    def _resolve_incoming_picking_type(self, cfg, company, dest_loc):
        if cfg.inbound_picking_type_id:
            return cfg.inbound_picking_type_id
        PickingType = self.env["stock.picking.type"].sudo()
        if dest_loc:
            pt = PickingType.search([
                ("code", "=", "incoming"),
                ("company_id", "=", company.id),
                ("default_location_dest_id", "=", dest_loc.id),
            ], limit=1)
            if pt:
                return pt
        return PickingType.search([
            ("code", "=", "incoming"),
            ("company_id", "=", company.id),
        ], limit=1)

    @api.model
    def _find_open_po_receipt(self, cfg, company, forecast_ref, dest_loc):
        """Find the Purchase Order and its open Monta/IN receipt for forecast_ref (= PO name)."""
        ref_clean = (forecast_ref or "").strip()
        if not ref_clean:
            return self.env["purchase.order"], self.env["stock.picking"]

        PO = self.env["purchase.order"].sudo()
        Picking = self.env["stock.picking"].sudo()

        po = PO.search([
            ("name", "=", ref_clean),
            ("company_id", "=", company.id),
        ], limit=1)
        if not po:
            po = PO.search([
                ("name", "=ilike", ref_clean),
                ("company_id", "=", company.id),
            ], limit=1)

        candidates = Picking.browse()
        if po:
            candidates = po.picking_ids.filtered(
                lambda p: p.picking_type_code == "incoming" and p.state not in ("done", "cancel")
            )
        if not candidates:
            candidates = Picking.search([
                ("picking_type_code", "=", "incoming"),
                ("company_id", "=", company.id),
                ("state", "not in", ("done", "cancel")),
                ("origin", "ilike", ref_clean),
            ])

        if dest_loc and len(candidates) > 1:
            loc_matched = candidates.filtered(
                lambda p: p.location_dest_id.id == dest_loc.id
                or (cfg.inbound_picking_type_id and p.picking_type_id.id == cfg.inbound_picking_type_id.id)
            )
            if loc_matched:
                candidates = loc_matched

        picking = candidates.sorted(key=lambda p: p.id)[:1]
        return po, picking

    @api.model
    def _fetch_inbounds_since(self, client, since_id):
        """
        Page through GET /inbounds?sinceid=<id> (max 30 rows/page, up to 30 days back)
        until fewer than 30 rows are returned.
        """
        all_rows = []
        cursor = max(0, int(since_id or 0))
        pages = 0

        while pages < _MAX_INBOUND_PAGES:
            pages += 1
            st, body = client.request(None, "GET", f"inbounds?sinceid={cursor}")
            if st == 429:
                cfg = self.env["monta.config"].sudo().get_singleton()
                if cfg and callable(getattr(cfg, "set_rate_limit_until", None)):
                    retry_after = (getattr(client, "last_response_headers", None) or {}).get("Retry-After")
                    cfg.set_rate_limit_until(seconds=retry_after)
                _logger.warning("[Monta Inbound] HTTP 429 on GET /inbounds?sinceid=%s; stopping cleanly.", cursor)
                break
            if not (200 <= st < 300):
                raise RuntimeError(f"GET /inbounds?sinceid={cursor} failed with HTTP {st}: {body}")

            if isinstance(body, list):
                rows = body
            elif isinstance(body, dict):
                rows = body.get("Inbounds") or body.get("Items") or body.get("data") or []
            else:
                rows = []

            if not rows:
                break

            valid_batch = [r for r in rows if isinstance(r, dict) and r.get("Id") is not None]
            if not valid_batch:
                break

            valid_batch.sort(key=lambda r: int(r["Id"]))
            all_rows.extend(valid_batch)
            max_id = max(int(r["Id"]) for r in valid_batch)
            if max_id <= cursor:
                break
            cursor = max_id

            if len(rows) < _INBOUNDS_PAGE_SIZE:
                break

        all_rows.sort(key=lambda r: int(r["Id"]))
        return all_rows

    @api.model
    def _create_unforecasted_draft_receipt(self, cfg, company, dest_loc, row, product, qty, received_dt):
        """
        Goods received with no forecast (or no open PO receipt):
        Create a DRAFT receipt into Monta/Stock (never auto-validated) and notify humans.
        """
        Picking = self.env["stock.picking"].sudo()
        picking_type = self._resolve_incoming_picking_type(cfg, company, dest_loc)
        vendor_loc = (
            (picking_type.default_location_src_id if picking_type else False)
            or self.env.ref("stock.stock_location_suppliers", raise_if_not_found=False)
        )
        inb_id = int(row.get("Id") or 0)
        raw_ref = (row.get("InboundForecastReference") or row.get("InboundReference") or row.get("Reference") or "").strip()
        origin = f"Unforecasted Monta Inbound #{inb_id}" + (f" ({raw_ref})" if raw_ref else "")

        draft_picking = Picking.with_context(monta_automated_inbound=True).create({
            "picking_type_id": picking_type.id,
            "location_id": vendor_loc.id,
            "location_dest_id": dest_loc.id,
            "company_id": company.id,
            "scheduled_date": received_dt,
            "origin": origin,
            "monta_unforecasted_inbound": True,
            "move_ids": [
                Command.create({
                    "name": product.display_name,
                    "product_id": product.id,
                    "product_uom_qty": qty,
                    "product_uom": product.uom_id.id,
                    "location_id": vendor_loc.id,
                    "location_dest_id": dest_loc.id,
                    "company_id": company.id,
                    "date": received_dt,
                })
            ],
        })
        # Leave strictly in 'draft' state for human verification
        msg = (
            f"Goods received at Monta with no matching open PO forecast: Inbound #{inb_id}, "
            f"SKU {row.get('Sku')}, Qty {qty}, Ref '{raw_ref or 'None'}'. "
            f"Draft receipt {draft_picking.name} created for review."
        )
        self.env["monta.sale.log"].sudo().log_event(
            name=f"Unforecasted Monta Inbound #{inb_id} -> Draft {draft_picking.name}",
            payload={"inbound": row, "draft_picking": draft_picking.name},
            level="info",
            picking=draft_picking,
            sku=str(row.get("Sku") or ""),
            category="inbound_receipt",
        )
        cfg.notify_alert(
            subject=f"Unforecasted Monta Receipt: {draft_picking.name}",
            body_text=msg,
            target_record=draft_picking,
        )
        return draft_picking

    @api.model
    def _apply_grouped_picking_receipt(self, cfg, company, dest_loc, po, picking, items):
        """
        Validate an open Monta/IN receipt with Monta's received quantities & receipt date.
        - Deduplicates items by event ID so repeated runs never double-count.
        - Keeps received quantities and leaves receipt open (no invented lot, no rollback)
          if any received tracked product lacks a lot/serial number.
        - Short delivery -> creates a backorder for remaining lines/quantities.
        - Over-delivery -> books actual received quantity, flags monta_over_delivery=True,
          and notifies Purchasing.
        Returns True if validated to 'done', False if kept open waiting for lot/wizard.
        """
        Log = self.env["monta.sale.log"].sudo()
        vendor_loc = picking.location_id or self.env.ref("stock.stock_location_suppliers", raise_if_not_found=False)
        target_dest = dest_loc or picking.location_dest_id

        # Deduplicate by event.id so retries or overlapping runs never double-count
        dedup_items = []
        seen_ev_ids = set()
        for it in items:
            ev = it.get("event")
            ev_id = ev.id if ev and getattr(ev, "id", False) else None
            if ev_id is not None:
                if ev_id in seen_ev_ids:
                    continue
                seen_ev_ids.add(ev_id)
            dedup_items.append(it)
        items = dedup_items

        qty_by_product = defaultdict(float)
        latest_received_dt = None
        for it in items:
            qty_by_product[it["product"]] += float(it["qty"] or 0.0)
            if not latest_received_dt or (it["received_dt"] and it["received_dt"] > latest_received_dt):
                latest_received_dt = it["received_dt"]
        receipt_dt = latest_received_dt or fields.Datetime.now()

        active_moves = picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        over_deliveries = []
        is_short = False

        # Ensure every received product exists on the picking moves (add extra move if unexpected SKU on PO)
        existing_products = active_moves.mapped("product_id")
        for prod, rec_qty in qty_by_product.items():
            if prod not in existing_products:
                new_move = self.env["stock.move"].sudo().with_context(monta_automated_inbound=True).create({
                    "name": prod.display_name,
                    "picking_id": picking.id,
                    "product_id": prod.id,
                    "product_uom_qty": 0.0,
                    "product_uom": prod.uom_id.id,
                    "location_id": vendor_loc.id,
                    "location_dest_id": target_dest.id,
                    "company_id": company.id,
                    "date": receipt_dt,
                })
                new_move._action_confirm()
                active_moves |= new_move
                over_deliveries.append(
                    f"{prod.display_name}: received {rec_qty} (0 expected on {picking.name})"
                )

        # Allocate received quantities (in product's own unit) across open moves and convert to move.product_uom
        remaining_by_prod = dict(qty_by_product)
        move_target_qty = {}
        for move in active_moves:
            prod = move.product_id
            prod_uom = getattr(prod, "uom_id", False)
            move_uom = getattr(move, "product_uom", False)
            demand_prod = picking._monta_convert_qty_between_uoms(move.product_uom_qty, move_uom, prod_uom)
            prod_moves = active_moves.filtered(lambda m: m.product_id.id == prod.id)
            rec_avail = remaining_by_prod.get(prod, 0.0)
            if rec_avail <= 0:
                alloc_prod = 0.0
            elif len(prod_moves) == 1:
                alloc_prod = rec_avail
            else:
                if move.id == prod_moves[-1].id:
                    alloc_prod = rec_avail
                else:
                    alloc_prod = min(demand_prod, rec_avail)

            remaining_by_prod[prod] = max(0.0, rec_avail - alloc_prod)
            alloc = picking._monta_convert_qty_between_uoms(alloc_prod, prod_uom, move_uom)
            move_target_qty[move.id] = alloc
            if alloc > move.product_uom_qty + 1e-6 and move.product_uom_qty > 0:
                over_deliveries.append(
                    f"{prod.display_name}: received {alloc} vs {move.product_uom_qty} expected"
                )
            elif alloc + 1e-6 < move.product_uom_qty:
                is_short = True

            tracking = getattr(prod, "tracking", "none") or "none"
            if tracking == "none" or alloc <= 1e-6:
                move.sudo().with_context(monta_automated_inbound=True).write({
                    "location_dest_id": target_dest.id,
                    "quantity": alloc,
                    "date": receipt_dt,
                })
            else:
                move.sudo().with_context(monta_automated_inbound=True).write({
                    "location_dest_id": target_dest.id,
                    "date": receipt_dt,
                })
                lot_mls = [
                    ml for ml in move.move_line_ids
                    if float(getattr(ml, "quantity", 0.0) or 0.0) > 1e-6
                    and (getattr(ml, "lot_id", False) or (getattr(ml, "lot_name", "") or "").strip())
                ]
                if not lot_mls:
                    # Keep exact Monta received quantity recorded on the move with empty lot (never invent a lot)
                    move.sudo().with_context(monta_automated_inbound=True).write({
                        "quantity": alloc,
                    })
                else:
                    # Preserve user-entered lot lines; if a second Monta batch increased alloc, keep remainder un-lotted
                    lot_total = sum(float(getattr(ml, "quantity", 0.0) or 0.0) for ml in lot_mls)
                    unlot_mls = [
                        ml for ml in move.move_line_ids
                        if not getattr(ml, "lot_id", False) and not (getattr(ml, "lot_name", "") or "").strip()
                    ]
                    if alloc > lot_total + 1e-6:
                        rem = alloc - lot_total
                        if unlot_mls:
                            unlot_mls[0].sudo().with_context(monta_automated_inbound=True).write({
                                "quantity": rem,
                                "location_dest_id": target_dest.id,
                            })
                            for extra_ml in unlot_mls[1:]:
                                extra_ml.sudo().with_context(monta_automated_inbound=True).unlink()
                        else:
                            self.env["stock.move.line"].sudo().with_context(monta_automated_inbound=True).create({
                                "picking_id": picking.id,
                                "move_id": move.id,
                                "product_id": prod.id,
                                "product_uom_id": move.product_uom.id,
                                "location_id": move.location_id.id,
                                "location_dest_id": target_dest.id,
                                "quantity": rem,
                                "company_id": company.id,
                            })
                    elif abs(lot_total - alloc) <= 1e-6:
                        # Remove any leftover blank-lot lines now that person covered full qty
                        for uml in unlot_mls:
                            uml.sudo().with_context(monta_automated_inbound=True).unlink()

        expected_qty_map = {str(prod.id): float(q) for prod, q in qty_by_product.items()}
        retry_items_payload = [
            {
                "event_id": it["event"].id if it.get("event") and getattr(it["event"], "id", False) else 0,
                "product_id": it["product"].id,
                "qty": float(it["qty"] or 0.0),
                "received_dt": fields.Datetime.to_string(it["received_dt"]),
            }
            for it in items
        ]

        # Check tracked moves BEFORE validating: mixed receipt waits as a whole, received quantities kept
        missing_lots = picking._monta_find_missing_lot_moves(
            active_moves, move_target_qty, allow_lot_name=True
        )
        if missing_lots:
            picking.sudo().with_context(monta_automated_inbound=True).write({
                "monta_over_delivery": bool(over_deliveries),
                "monta_inbound_expected_qty_json": json.dumps(expected_qty_map, sort_keys=True),
                "monta_inbound_receipt_dt": receipt_dt,
            })
            msg = picking._monta_mark_waiting_for_lot(
                missing_lots,
                prefix="Received by Monta.",
                operation_type="receipt_confirm",
                monta_ref=po.name if po else picking.origin or picking.name,
                retry_payload={"items": retry_items_payload, "waiting_for_lot": True},
                target_qty_map=move_target_qty,
            )
            for it in items:
                ev = it.get("event")
                if ev and ev.exists():
                    ev.sudo().write({"state": "needs_review", "note": msg})
            return False

        picking._monta_apply_target_quantities_preserving_lots(
            active_moves, move_target_qty, allow_lot_name=True
        )
        res = picking.sudo().with_context(
            monta_automated_inbound=True,
            skip_backorder=not is_short,
            picking_label_report=False,
        ).button_validate()

        # Process backorder creation automatically on short delivery
        if isinstance(res, dict) and res.get("res_model") == "stock.backorder.confirmation":
            wiz_id = res.get("res_id")
            wiz_ctx = dict(res.get("context") or {})
            wiz_ctx["monta_automated_inbound"] = True
            wiz = (
                self.env["stock.backorder.confirmation"].sudo().with_context(monta_automated_inbound=True).browse(wiz_id)
                if wiz_id
                else self.env["stock.backorder.confirmation"].sudo().with_context(**wiz_ctx).create({"pick_ids": [(4, picking.id)]})
            )
            wiz.with_context(monta_automated_inbound=True).process()

        # Adjustment 8: Never auto-confirm expired lots or unexpected wizards
        if picking.state != "done":
            picking.sudo().with_context(monta_automated_inbound=True).write({
                "monta_inbound_expected_qty_json": json.dumps(expected_qty_map, sort_keys=True),
                "monta_inbound_receipt_dt": receipt_dt,
            })
            picking._monta_handle_validation_not_done(
                res,
                operation_type="receipt_confirm",
                monta_ref=po.name if po else picking.origin or picking.name,
                retry_payload={"items": retry_items_payload, "waiting_for_lot": True},
            )
            for it in items:
                ev = it.get("event")
                if ev and ev.exists():
                    ev.sudo().write({"state": "needs_review", "note": picking.monta_waiting_lot_message})
            return False

        # Stamp exact Monta receipt date & clear waiting state
        picking._monta_backdate_done_picking(receipt_dt)
        picking.sudo().with_context(monta_automated_inbound=True).write({
            "monta_over_delivery": bool(over_deliveries),
            "monta_confirm_error": False,
        })
        picking._monta_record_lot_source_on_done()
        picking._monta_clear_waiting_for_lot()
        for it in items:
            ev = it.get("event")
            if ev and ev.exists() and ev.state != "booked":
                ev.sudo().write({"state": "booked", "note": False})

        # Flag over-delivery for Purchasing
        if over_deliveries:
            over_msg = (
                f"Over-delivery booked from Monta on receipt {picking.name}"
                + (f" (PO {po.name})" if po else "")
                + ": "
                + "; ".join(over_deliveries)
            )
            Log.log_event(
                name=f"Monta Over-Delivery [{picking.name}]",
                payload={"picking": picking.name, "po": po.name if po else None, "over_deliveries": over_deliveries},
                level="info",
                picking=picking,
                category="inbound_receipt",
            )
            over_html = Markup("⚠️ <b>Monta Over-Delivery Flagged for Purchasing:</b><br/>{}").format(over_msg)
            picking.sudo().message_post(body=over_html, subtype_xmlid="mail.mt_note")
            if po:
                po.sudo().message_post(body=over_html, subtype_xmlid="mail.mt_note")
                if po.user_id and hasattr(po, "activity_schedule"):
                    try:
                        with self.env.cr.savepoint():
                            po.sudo().activity_schedule(
                                "mail.mail_activity_data_todo",
                                user_id=po.user_id.id,
                                summary=f"Monta Over-Delivery on {picking.name}",
                                note=over_msg,
                            )
                    except Exception:
                        pass
            cfg.notify_alert(f"Monta Over-Delivery: {picking.name}", over_msg, target_record=po or picking)

        return True

    @api.model
    def _monta_in_test_mode(self):
        return (
            bool(getattr(threading.current_thread(), "testing", False))
            or bool(self.env.registry.in_test_mode())
            or bool(tools.config.get("test_enable"))
            or bool(self.env.context.get("monta_no_commit"))
        )

    @api.model
    def _monta_commit_cursor(self):
        self.env.cr.commit()

    @api.model
    def _queue_locked_receipt_retry(self, open_picking, po, combined_items):
        """
        Queue a receipt_confirm retry 5 minutes later when a receipt was locked by
        another job, without alerting and without incrementing attempt_count.
        """
        if "monta.confirmation.retry" not in self.env or not open_picking:
            return False
        Retry = self.env["monta.confirmation.retry"].sudo()
        next_dt = fields.Datetime.now() + timedelta(minutes=5)
        payload = {
            "items": [
                {
                    "event_id": it["event"].id if it.get("event") and getattr(it["event"], "id", False) else 0,
                    "product_id": it["product"].id,
                    "qty": float(it["qty"] or 0.0),
                    "received_dt": fields.Datetime.to_string(it["received_dt"]),
                }
                for it in combined_items
            ]
        }
        serialized = json.dumps(payload, default=str, ensure_ascii=False)
        existing = Retry.search([
            ("picking_id", "=", open_picking.id),
            ("operation_type", "=", "receipt_confirm"),
            ("state", "in", ("pending", "failed_permanent")),
        ], limit=1)
        if existing:
            new_next = min(existing.next_retry_at, next_dt) if existing.next_retry_at else next_dt
            existing.sudo().write({
                "state": "pending",
                "next_retry_at": new_next,
                "payload_json": serialized,
                "last_error": "Deferred: receipt was locked by another Monta job.",
            })
            return existing
        return Retry.create({
            "picking_id": open_picking.id,
            "operation_type": "receipt_confirm",
            "monta_ref": po.name if po else open_picking.origin or open_picking.name,
            "state": "pending",
            "attempt_count": 0,
            "first_failed_at": fields.Datetime.now(),
            "last_attempt_at": fields.Datetime.now(),
            "next_retry_at": next_dt,
            "last_error": "Deferred: receipt was locked by another Monta job.",
            "payload_json": serialized,
            "waiting_for_lot": False,
        })

    @api.model
    def run_inbound_receipt_sync(self, allow_commit=False):
        """
        Pull received inbounds from Monta GET /inbounds?sinceid=<last_id> and
        validate matching open Monta/IN receipts (or create draft receipts if unforecasted).
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        Log = self.env["monta.sale.log"].sudo()
        Event = self.env["monta.inbound.event"].sudo()
        OutboundSvc = self.env["monta.outbound.import.service"].sudo()
        Product = self.env["product.product"].sudo()

        summary = {"fetched": 0, "booked": 0, "draft_unforecasted": 0, "ignored": 0, "before_start_date": 0, "errors": 0}
        if not cfg or not cfg.enabled or not cfg.inbound_receipt_sync_enable:
            return summary

        can_commit = bool(allow_commit) and not self._monta_in_test_mode()

        company = self._resolve_target_company(cfg)
        dest_loc = self._resolve_monta_dest_location(cfg, company)
        if not dest_loc:
            Log.log_event(
                name="Monta Inbound Receipt Sync Skipped — Missing Monta Stock Location",
                payload={"company": company.display_name},
                level="error",
                category="inbound_receipt",
            )
            return summary

        client = MontaClient(self.env, company=company)
        try:
            rows = self._fetch_inbounds_since(client, cfg.inbound_last_id)
        except Exception as exc:
            summary["errors"] += 1
            Log.log_event(
                name="Monta Inbound Receipt Fetch Failed",
                payload={"since_id": cfg.inbound_last_id, "error": str(exc)},
                level="error",
                category="inbound_receipt",
            )
            return summary

        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        start_dt = getattr(cfg, "inbound_start_date", False) or False
        if isinstance(start_dt, str):
            start_dt = fields.Datetime.from_string(start_dt)
        grouped_for_picking = defaultdict(list)  # picking.id -> list of item dicts
        picking_po_map = {}
        highest_seen_id = cfg.inbound_last_id

        # 0. Resume any existing 'to_book' events from an earlier interrupted run
        pending_to_book = Event.search([
            ("state", "=", "to_book"),
        ], order="monta_inbound_id asc")
        for pev in pending_to_book:
            pick = pev.picking_id
            if not pick:
                continue
            if pick.state == "done":
                with self.env.cr.savepoint():
                    pev.sudo().write({
                        "state": "needs_review",
                        "note": (
                            f"Event was waiting to be booked, but receipt {pick.name} is already done. "
                            f"Stock was not changed; please review manually."
                        ),
                    })
                if can_commit:
                    self._monta_commit_cursor()
                continue
            if pick.state == "cancel" or not pev.product_id:
                continue
            po_rec = pev.purchase_order_id or pick.purchase_id
            grouped_for_picking[pick.id].append({
                "event": pev,
                "row": {},
                "product": pev.product_id,
                "qty": float(pev.quantity or 0.0),
                "received_dt": pev.received_at or fields.Datetime.now(),
            })
            picking_po_map[pick.id] = (pick, po_rec)

        for row in rows:
            inb_id = int(row.get("Id") or 0)
            if inb_id <= 0:
                continue
            highest_seen_id = max(highest_seen_id, inb_id)

            # Strict idempotency check
            if Event.search([("monta_inbound_id", "=", inb_id)], limit=1):
                continue

            parsed_created_dt = OutboundSvc._parse_monta_dt_to_utc_naive(row.get("Created"), tz_name)
            if start_dt and parsed_created_dt and parsed_created_dt < start_dt:
                summary["before_start_date"] += 1
                continue

            summary["fetched"] += 1
            inb_type = str(row.get("Type") or "Inbound").strip()
            sku = str(row.get("Sku") or "").strip()
            try:
                qty = float(row.get("Quantity") or 0.0)
            except (TypeError, ValueError):
                qty = 0.0
            received_dt = parsed_created_dt or fields.Datetime.now()
            forecast_ref = str(row.get("InboundForecastReference") or "").strip()
            inb_ref = str(row.get("InboundReference") or row.get("Reference") or "").strip()
            quarantaine = bool(row.get("Quarantaine"))

            # 1. Ignore customer order returns here
            if inb_type == "Return":
                summary["ignored"] += 1
                Event.create({
                    "monta_inbound_id": inb_id,
                    "inbound_type": inb_type,
                    "sku": sku,
                    "quantity": qty,
                    "received_at": received_dt,
                    "forecast_reference": forecast_ref,
                    "inbound_reference": inb_ref,
                    "quarantaine": quarantaine,
                    "state": "ignored_return",
                    "note": "Customer order return — ignored by PO receipt sync.",
                    "raw_json": json.dumps(row, ensure_ascii=False),
                })
                continue

            # 2. Negative revert / quarantine / wholesale -> never auto-adjust stock; flag human
            if inb_type != "Inbound" or qty <= 0 or quarantaine:
                summary["errors"] += 1
                reason = (
                    f"Monta Inbound #{inb_id} requires human review (Type={inb_type}, Qty={qty}, "
                    f"Quarantaine={quarantaine}, SKU={sku}, Ref={forecast_ref or inb_ref}). "
                    f"No automatic stock adjustment made."
                )
                ev = Event.create({
                    "monta_inbound_id": inb_id,
                    "inbound_type": inb_type,
                    "sku": sku,
                    "quantity": qty,
                    "received_at": received_dt,
                    "forecast_reference": forecast_ref,
                    "inbound_reference": inb_ref,
                    "quarantaine": quarantaine,
                    "state": "needs_review",
                    "note": reason,
                    "raw_json": json.dumps(row, ensure_ascii=False),
                })
                Log.log_event(
                    name=f"Monta Inbound Needs Review #{inb_id} [{sku}]",
                    payload={"inbound": row, "reason": reason},
                    level="error",
                    sku=sku,
                    category="inbound_receipt",
                )
                cfg.notify_alert(f"Monta Inbound #{inb_id} Needs Review ({inb_type})", reason)
                continue

            # 3. Resolve primary product for SKU
            prod, sku_err = Product.resolve_monta_primary_product(
                sku=sku,
                company=company,
                log_errors=True,
                notify=True,
                context_ref=f"Monta Inbound #{inb_id} ({forecast_ref or inb_ref or 'No Ref'})",
            )
            if not prod:
                summary["errors"] += 1
                Event.create({
                    "monta_inbound_id": inb_id,
                    "inbound_type": inb_type,
                    "sku": sku,
                    "quantity": qty,
                    "received_at": received_dt,
                    "forecast_reference": forecast_ref,
                    "inbound_reference": inb_ref,
                    "quarantaine": quarantaine,
                    "state": "error",
                    "note": sku_err,
                    "raw_json": json.dumps(row, ensure_ascii=False),
                })
                continue

            # 4. Match forecast reference (= PO number) to open Monta/IN receipt
            lookup_ref = forecast_ref or inb_ref
            po, open_picking = self._find_open_po_receipt(cfg, company, lookup_ref, dest_loc)

            if open_picking:
                ev = Event.create({
                    "monta_inbound_id": inb_id,
                    "inbound_type": inb_type,
                    "sku": sku,
                    "quantity": qty,
                    "received_at": received_dt,
                    "forecast_reference": forecast_ref,
                    "inbound_reference": inb_ref,
                    "quarantaine": quarantaine,
                    "product_id": prod.id,
                    "purchase_order_id": po.id if po else False,
                    "picking_id": open_picking.id,
                    "state": "to_book",
                    "raw_json": json.dumps(row, ensure_ascii=False),
                })
                grouped_for_picking[open_picking.id].append({
                    "event": ev,
                    "row": row,
                    "product": prod,
                    "qty": qty,
                    "received_dt": received_dt,
                })
                picking_po_map[open_picking.id] = (open_picking, po)
            else:
                # Goods received with no forecast (or PO has no open receipt) -> create draft receipt & notify
                try:
                    with self.env.cr.savepoint():
                        draft_pick = self._create_unforecasted_draft_receipt(
                            cfg, company, dest_loc, row, prod, qty, received_dt
                        )
                        Event.create({
                            "monta_inbound_id": inb_id,
                            "inbound_type": inb_type,
                            "sku": sku,
                            "quantity": qty,
                            "received_at": received_dt,
                            "forecast_reference": forecast_ref,
                            "inbound_reference": inb_ref,
                            "quarantaine": quarantaine,
                            "product_id": prod.id,
                            "purchase_order_id": po.id if po else False,
                            "picking_id": draft_pick.id,
                            "state": "draft_unforecasted",
                            "note": f"Created draft receipt {draft_pick.name}",
                            "raw_json": json.dumps(row, ensure_ascii=False),
                        })
                        summary["draft_unforecasted"] += 1
                    if can_commit:
                        self._monta_commit_cursor()
                except Exception as exc:
                    summary["errors"] += 1
                    err_txt = f"Draft receipt creation failed: {exc}"
                    try:
                        with self.env.cr.savepoint():
                            if not Event.search([("monta_inbound_id", "=", inb_id)], limit=1):
                                Event.create({
                                    "monta_inbound_id": inb_id,
                                    "inbound_type": inb_type,
                                    "sku": sku,
                                    "quantity": qty,
                                    "received_at": received_dt,
                                    "forecast_reference": forecast_ref,
                                    "inbound_reference": inb_ref,
                                    "quarantaine": quarantaine,
                                    "product_id": prod.id,
                                    "purchase_order_id": po.id if po else False,
                                    "state": "error",
                                    "note": err_txt,
                                    "raw_json": json.dumps(row, ensure_ascii=False),
                                })
                        if can_commit:
                            self._monta_commit_cursor()
                    except Exception:
                        _logger.exception("[Monta Inbound] Failed recording draft-error event #%s", inb_id)
                    Log.log_event(
                        name=f"Unforecasted Draft Receipt Creation Failed #{inb_id}",
                        payload={"inbound": row, "error": str(exc)},
                        level="error",
                        sku=sku,
                        category="inbound_receipt",
                    )

        # 5. Apply grouped receipts per open Monta/IN picking (savepoint per picking)
        for pick_id, items in grouped_for_picking.items():
            open_picking, po = picking_po_map[pick_id]
            # Adjustment 6: Merge any prior unbooked (needs_review / to_book) inbound events on this same
            # waiting receipt so a second batch adds to the first without ever double-counting.
            new_ev_ids = {it["event"].id for it in items if it.get("event")}
            prior_events = Event.search([
                ("picking_id", "=", open_picking.id),
                ("state", "in", ("needs_review", "to_book")),
                ("product_id", "!=", False),
                ("id", "not in", list(new_ev_ids)),
            ], order="monta_inbound_id asc")
            combined_items = [
                {
                    "event": pev,
                    "row": {},
                    "product": pev.product_id,
                    "qty": float(pev.quantity or 0.0),
                    "received_dt": pev.received_at or fields.Datetime.now(),
                }
                for pev in prior_events
            ] + list(items)

            # Row lock (FOR NO KEY UPDATE SKIP LOCKED): if another job is working on this receipt,
            # mark events needs_review AND queue a receipt_confirm retry (+5 min, no alert, no attempt bump)
            # so the receipt is still booked even if no new inbound event ever arrives.
            if callable(getattr(open_picking, "_monta_try_lock_picking_skip_locked", None)) and not open_picking._monta_try_lock_picking_skip_locked():
                _logger.info("[Monta Inbound] Receipt %s skipped: locked by another job (queued +5m retry).", open_picking.name)
                with self.env.cr.savepoint():
                    for it in items:
                        if it.get("event") and it["event"].exists():
                            it["event"].sudo().write({
                                "state": "needs_review",
                                "note": "Deferred: receipt was locked by another Monta job; queued retry in 5 minutes.",
                            })
                    self._queue_locked_receipt_retry(open_picking, po, combined_items)
                if can_commit:
                    self._monta_commit_cursor()
                continue

            try:
                with self.env.cr.savepoint():
                    booked_ok = self._apply_grouped_picking_receipt(
                        cfg, company, dest_loc, po, open_picking, combined_items
                    )
                    if booked_ok:
                        summary["booked"] += len(items)
                if can_commit:
                    self._monta_commit_cursor()
            except Exception as exc:
                summary["errors"] += 1
                err_txt = f"Failed validating Monta/IN receipt {open_picking.name}: {exc}"
                _logger.exception("[Monta Inbound] %s", err_txt)
                open_picking.sudo().with_context(monta_automated_inbound=True).write({
                    "monta_confirm_error": err_txt,
                })
                for it in items:
                    it["event"].sudo().write({"state": "error", "note": err_txt})
                Log.log_event(
                    name=f"Monta Receipt Validation Failed [{open_picking.name}]",
                    payload={"picking": open_picking.name, "error": str(exc)},
                    level="error",
                    picking=open_picking,
                    category="inbound_receipt",
                )
                if "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().record_failure(
                        picking=open_picking,
                        operation_type="receipt_confirm",
                        monta_ref=po.name if po else open_picking.origin or open_picking.name,
                        error_message=err_txt,
                        payload={
                            "items": [
                                {
                                    "event_id": it["event"].id,
                                    "product_id": it["product"].id,
                                    "qty": it["qty"],
                                    "received_dt": fields.Datetime.to_string(it["received_dt"]),
                                }
                                for it in combined_items
                            ]
                        },
                    )
                if can_commit:
                    self._monta_commit_cursor()

        if highest_seen_id > cfg.inbound_last_id:
            cfg._monta_write_config_safe({"inbound_last_id": highest_seen_id}, allow_commit=can_commit)

        if summary["fetched"] or summary["booked"] or summary["before_start_date"] or summary["errors"]:
            Log.log_event(
                name=(
                    f"Monta Inbound Receipt Sync Summary — "
                    f"fetched={summary['fetched']} booked={summary['booked']} "
                    f"draft={summary['draft_unforecasted']} ignored={summary['ignored']} "
                    f"before start date={summary['before_start_date']} errors={summary['errors']}"
                ),
                payload={**summary, "last_id": highest_seen_id},
                level="error" if summary["errors"] > 0 else "info",
                category="inbound_receipt",
            )
            if can_commit:
                self._monta_commit_cursor()
        return summary

    @api.model
    def _cron_run_inbound_receipt_sync(self):
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled or not cfg.inbound_receipt_sync_enable:
            return {"fetched": 0, "booked": 0, "draft_unforecasted": 0, "ignored": 0, "before_start_date": 0, "errors": 0}
        if callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta Inbound Cron] Skipping run: shared HTTP 429 cooldown is active.")
            return {"fetched": 0, "booked": 0, "draft_unforecasted": 0, "ignored": 0, "before_start_date": 0, "errors": 0}
        try:
            return self.run_inbound_receipt_sync(allow_commit=True)
        except Exception:
            _logger.exception("[Monta Inbound Cron] Inbound receipt sync failed")
            return {"fetched": 0, "booked": 0, "draft_unforecasted": 0, "ignored": 0, "before_start_date": 0, "errors": 1}


class StockMoveMontaInboundGuard(models.Model):
    _inherit = "stock.move"

    def write(self, vals):
        if (
            not self.env.context.get("monta_automated_inbound")
            and not self.env.is_superuser()
            and {"quantity", "product_uom_qty", "product_id"}.intersection(vals)
        ):
            cfg = self.env["monta.config"].sudo().get_singleton()
            if cfg and cfg.inbound_receipt_sync_enable and cfg.inbound_restrict_manual_edit:
                restricted = self.mapped("picking_id").filtered(
                    lambda p: p.is_monta_managed_receipt and p.state not in ("done", "cancel")
                )
                if restricted:
                    has_override = self.env.user.has_group(
                        "Monta-Odoo-Integration.group_monta_manual_receipt_override"
                    )
                    if not has_override:
                        # Adjustment 5: Demand (product_uom_qty) or product_id edits ALWAYS need override.
                        # Quantity edits are only exempt on waiting-for-lot receipts when the product's
                        # total received quantity still equals what Monta reported.
                        if {"product_uom_qty", "product_id"}.intersection(vals):
                            raise UserError(
                                _(
                                    "Monta/IN receipt '%s' is managed automatically from Monta warehouse receipts. "
                                    "Changing demand or products requires the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                                )
                                % ", ".join(restricted.mapped("name"))
                            )
                        new_qty = float(vals.get("quantity") or 0.0)
                        for p in restricted:
                            if not p.monta_waiting_for_lot or not (p.monta_inbound_expected_qty_json or "").strip():
                                raise UserError(
                                    _(
                                        "Monta/IN receipt '%s' is managed automatically from Monta warehouse receipts. "
                                        "Manual edits require the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                                    )
                                    % p.name
                                )
                            try:
                                exp_map = {
                                    int(k): float(v or 0.0)
                                    for k, v in (json.loads(p.monta_inbound_expected_qty_json) or {}).items()
                                }
                            except Exception:
                                exp_map = {}
                            p_moves = p.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
                            affected_pids = set(self.filtered(lambda m: m.picking_id.id == p.id).mapped("product_id").ids)
                            for pid in affected_pids:
                                proj_total = sum(
                                    (new_qty if m.id in self.ids else float(m.quantity or 0.0))
                                    for m in p_moves
                                    if m.product_id.id == pid
                                )
                                exp_total = float(exp_map.get(pid, 0.0))
                                if abs(proj_total - exp_total) > 1e-6:
                                    raise UserError(
                                        _(
                                            "Cannot change received quantity on Monta/IN receipt '%(name)s': "
                                            "total must stay %(exp)s as reported by Monta. "
                                            "Manual quantity changes require the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group.",
                                            name=p.name,
                                            exp=p._monta_format_qty(exp_total),
                                        )
                                    )
                    else:
                        self.env["monta.sale.log"].sudo().log_event(
                            name=f"Manual Override Edit on Monta/IN Receipt ({', '.join(restricted.mapped('name'))})",
                            payload={"user": self.env.user.login, "vals": vals, "pickings": restricted.mapped("name")},
                            level="info",
                            picking=restricted[:1],
                            category="manual_receipt_override",
                        )
        return super().write(vals)

