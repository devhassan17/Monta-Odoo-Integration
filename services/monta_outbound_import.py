# -*- coding: utf-8 -*-
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytz

from odoo import Command, api, fields, models, _

from .monta_client import MontaClient

_logger = logging.getLogger(__name__)

_DEFAULT_BUN_START = "2026-12-01 00:00:00"
_ORDER_PAGE_SIZE = 30
_MAX_ORDER_PAGES = 200


class MontaOutboundImportService(models.AbstractModel):
    _name = "monta.outbound.import.service"
    _description = "Import Monta-originated shipped outbound orders (BUN & Portal) into Odoo"

    # ------------------------------------------------------------------
    # Datetime helpers
    # ------------------------------------------------------------------
    @api.model
    def _parse_monta_dt_to_utc_naive(self, raw_val, warehouse_tz_name="Europe/Amsterdam"):
        """
        Parse an ISO-8601 datetime string returned by Monta into a naive UTC
        datetime suitable for Odoo Datetime fields.
        Monta timestamps without an offset are interpreted in warehouse_tz.
        """
        if not raw_val:
            return None
        s = str(raw_val).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except Exception:
            # Fallback for space-separated or fractional formats
            s_clean = s.split(".")[0].replace("T", " ")
            try:
                dt = datetime.strptime(s_clean[:19], "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None

        if dt.tzinfo is None:
            try:
                wh_tz = pytz.timezone(warehouse_tz_name or "Europe/Amsterdam")
                dt = wh_tz.localize(dt)
            except Exception:
                dt = dt.replace(tzinfo=timezone.utc)

        return dt.astimezone(timezone.utc).replace(tzinfo=None)

    @api.model
    def _to_monta_iso_param(self, utc_naive_dt, warehouse_tz_name="Europe/Amsterdam"):
        """Format an Odoo naive UTC datetime as ISO-8601 in Monta's warehouse timezone."""
        if not utc_naive_dt:
            utc_naive_dt = datetime(2026, 12, 1, 0, 0, 0)
        aware_utc = utc_naive_dt.replace(tzinfo=timezone.utc)
        try:
            wh_tz = pytz.timezone(warehouse_tz_name or "Europe/Amsterdam")
            local_dt = aware_utc.astimezone(wh_tz)
        except Exception:
            local_dt = aware_utc
        return local_dt.strftime("%Y-%m-%dT%H:%M:%S")

    # ------------------------------------------------------------------
    # Validation of required settings
    # ------------------------------------------------------------------
    @api.model
    def _validate_settings(self, cfg):
        """
        Verify required settings are populated on monta.config.
        Returns (is_valid, missing_field_labels).
        """
        missing = []
        if not cfg.bun_company_id:
            missing.append("BUN Target Company")
        if not cfg.bun_location_id:
            missing.append("BUN / Monta Source Stock Location (e.g. Monta/Stock)")

        if cfg.bun_import_enable:
            if not cfg.bun_partner_id:
                missing.append("Bundles Partner")
            if cfg.bun_booking_mode == "sale_order_per_bun":
                if not cfg.bun_pricelist_id:
                    missing.append("Bundles Pricelist")
                if not cfg.bun_payment_term_id:
                    missing.append("Bundles Payment Term")
                if not cfg.bun_transport_product_id:
                    missing.append("Bundles Transport Product (VERVOER)")
                if not cfg.bun_coffee_tax_id:
                    missing.append("Bundles Coffee Tax")
                if not cfg.bun_transport_tax_id:
                    missing.append("Bundles Transport Tax")

        return (len(missing) == 0), missing

    # ------------------------------------------------------------------
    # Monta API fetching (reuses MontaClient)
    # ------------------------------------------------------------------
    @api.model
    def _unwrap_order_list(self, body):
        """Normalize /order/updated_since OrdersDto or /order array into list of Order dicts."""
        orders = []
        if isinstance(body, dict):
            raw_list = body.get("Orders") or body.get("orders") or body.get("Items") or []
            if not raw_list and body.get("Order"):
                raw_list = [body]
        elif isinstance(body, list):
            raw_list = body
        else:
            raw_list = []

        for item in raw_list:
            if not isinstance(item, dict):
                continue
            ord_dict = item.get("Order") if isinstance(item.get("Order"), dict) else item
            if isinstance(ord_dict, dict) and ord_dict.get("WebshopOrderId"):
                orders.append(ord_dict)
        return orders

    @api.model
    def _fetch_shipped_orders_since(self, cfg, client, since_dt, start_dt):
        """
        Fetch shipped orders from Monta API v6 since ``since_dt`` using:
          1. GET /order/updated_since/{updatedSince}?status=NonDeleted&shippedStatusOnly=true
          2. Paginated GET /order?created_since={lookback}&page={0..N}&page_size=30
        Deduplicates by WebshopOrderId and logs the raw payload on the first run.
        """
        Log = self.env["monta.sale.log"].sudo()
        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()

        # Overlap 2 hours when incrementally syncing to guard against clock drift
        query_since = max(start_dt, since_dt - timedelta(hours=2)) if cfg.bun_last_sync else start_dt
        since_iso = self._to_monta_iso_param(query_since, tz_name)

        by_webshop_id = {}
        first_raw_logged = bool(cfg.bun_first_raw_logged)

        # 1. /order/updated_since/{updatedSince}
        upd_path = f"order/updated_since/{quote(since_iso)}?status=NonDeleted&shippedStatusOnly=true"
        st_upd, body_upd = client.request(None, "GET", upd_path)
        if not first_raw_logged:
            Log.log_event(
                name="Monta Outbound Import - First Raw API Response (/order/updated_since)",
                payload={"status": st_upd, "path": upd_path, "body_preview": body_upd},
                level="info" if 200 <= st_upd < 300 else "error",
                category="bun_import",
            )
            cfg.sudo().write({"bun_first_raw_logged": True})
            first_raw_logged = True

        if 200 <= st_upd < 300:
            for ord_obj in self._unwrap_order_list(body_upd):
                wid = str(ord_obj.get("WebshopOrderId") or "").strip()
                if wid:
                    by_webshop_id[wid] = ord_obj
        elif st_upd not in (404,):
            raise RuntimeError(f"GET /{upd_path} failed with HTTP {st_upd}: {body_upd}")

        # 2. Paginated GET /order?created_since=...&page=...&page_size=30
        # Monta docs note /order/updated_since may omit some status transitions,
        # so we also page through /order created within a safe lookback window.
        created_lookback = min(query_since, since_dt - timedelta(days=14))
        # Do not scan months before start_dt - 14 days
        min_created = start_dt - timedelta(days=14)
        if created_lookback < min_created:
            created_lookback = min_created
        created_iso = self._to_monta_iso_param(created_lookback, tz_name)

        page = 0
        while page < _MAX_ORDER_PAGES:
            list_path = (
                f"order?created_since={quote(created_iso)}"
                f"&page={page}&page_size={_ORDER_PAGE_SIZE}"
            )
            st_page, body_page = client.request(None, "GET", list_path)
            if not (200 <= st_page < 300):
                if page == 0 and not by_webshop_id:
                    raise RuntimeError(f"GET /{list_path} failed with HTTP {st_page}: {body_page}")
                break

            rows = self._unwrap_order_list(body_page)
            if not rows:
                break

            for ord_obj in rows:
                wid = str(ord_obj.get("WebshopOrderId") or "").strip()
                if wid and wid not in by_webshop_id:
                    by_webshop_id[wid] = ord_obj

            if len(rows) < _ORDER_PAGE_SIZE:
                break
            page += 1

        return list(by_webshop_id.values())

    @api.model
    def extract_shipped_sku_quantities(self, client, order_dict):
        """
        Determine exact shipped quantities per SKU for a shipped Monta Order:
          1. Query GET /order/{webshoporderid}/colli (ShippedOrder schema) and sum
             ShippedProduct[].{Sku, Quantity} from ShippedBoxesOnPallets + ShippedBoxesNotOnPallets
             (or ShippedPallets[*].ShippedBoxes fallback).
          2. Fallback to Order.Lines[].{Sku, OrderedQuantity} excluding IsFlyer/Backorder,
             subtracting any deleted lines from GET /order/{webshoporderid}/linesdeleted.
        Returns dict ``{sku: float_qty}``.
        """
        wid = str(order_dict.get("WebshopOrderId") or "").strip()
        sku_qty = defaultdict(float)

        if wid:
            st_colli, body_colli = client.request(None, "GET", f"order/{quote(wid, safe='')}/colli")
            if 200 <= st_colli < 300 and isinstance(body_colli, dict):
                boxes = []
                on_pallets = body_colli.get("ShippedBoxesOnPallets") or []
                not_on_pallets = body_colli.get("ShippedBoxesNotOnPallets") or []
                if on_pallets or not_on_pallets:
                    boxes.extend(on_pallets)
                    boxes.extend(not_on_pallets)
                elif isinstance(body_colli.get("ShippedPallets"), dict):
                    for pal in body_colli["ShippedPallets"].values():
                        if isinstance(pal, dict):
                            boxes.extend(pal.get("ShippedBoxes") or [])

                for box in boxes:
                    if not isinstance(box, dict):
                        continue
                    for prod in (box.get("ShippedProduct") or []):
                        if not isinstance(prod, dict):
                            continue
                        sku = str(prod.get("Sku") or prod.get("sku") or "").strip()
                        try:
                            q = float(prod.get("Quantity") or 0.0)
                        except (TypeError, ValueError):
                            q = 0.0
                        if sku and q > 0:
                            sku_qty[sku] += q

        if sku_qty:
            return dict(sku_qty)

        # Fallback: Order.Lines minus /linesdeleted
        lines = order_dict.get("Lines")
        if lines is None and wid:
            st_full, body_full = client.request(None, "GET", f"order/{quote(wid, safe='')}")
            if 200 <= st_full < 300 and isinstance(body_full, dict):
                full_ord = body_full.get("Order") if isinstance(body_full.get("Order"), dict) else body_full
                lines = full_ord.get("Lines") or []

        for line in (lines or []):
            if not isinstance(line, dict):
                continue
            if line.get("IsFlyer") or line.get("Backorder"):
                continue
            sku = str(line.get("Sku") or line.get("sku") or "").strip()
            try:
                q = float(line.get("OrderedQuantity") or line.get("Quantity") or 0.0)
            except (TypeError, ValueError):
                q = 0.0
            if sku and q > 0:
                sku_qty[sku] += q

        return dict(sku_qty)

    # ------------------------------------------------------------------
    # Odoo origin / duplicate detection
    # ------------------------------------------------------------------
    @api.model
    def _is_odoo_originated_order(self, webshop_id, company):
        """
        Return True if ``webshop_id`` originated from an Odoo Sale Order or Odoo-pushed
        Stock Picking (excluding Monta-imported records).
        """
        clean_id = re.sub(r"^Test\s+", "", webshop_id or "", flags=re.IGNORECASE).strip()
        base_id = re.sub(r"-(?:PICK\d+|\d{8}|EXTRA\d+)$", "", clean_id, flags=re.IGNORECASE).strip()

        SaleOrder = self.env["sale.order"].sudo()
        Picking = self.env["stock.picking"].sudo()

        so_match = SaleOrder.search([
            ("monta_bun_import", "=", False),
            "|",
            ("name", "in", [webshop_id, clean_id, base_id]),
            ("monta_order_id", "in", [webshop_id, clean_id]),
        ], limit=1)
        if so_match:
            return True

        pick_match = Picking.search([
            ("monta_bun_import", "=", False),
            "|",
            ("monta_webshop_order_id", "in", [webshop_id, clean_id]),
            ("name", "in", [webshop_id, clean_id]),
        ], limit=1)
        return bool(pick_match)

    @api.model
    def _is_already_imported(self, cfg, webshop_id, eorder_guid, is_bun=True):
        """Strict idempotency guard across both SaleOrder and StockPicking."""
        SaleOrder = self.env["sale.order"].sudo()
        Picking = self.env["stock.picking"].sudo()
        company = cfg.bun_company_id

        if is_bun and cfg.bun_partner_id:
            so_domain = [
                ("company_id", "=", company.id),
                ("client_order_ref", "=", webshop_id),
                ("partner_id", "=", cfg.bun_partner_id.id),
                ("state", "!=", "cancel"),
            ]
            if SaleOrder.search(so_domain, limit=1):
                return True

        if eorder_guid:
            if SaleOrder.search([("monta_eorder_guid", "=", eorder_guid), ("state", "!=", "cancel")], limit=1):
                return True
            if Picking.search([("monta_eorder_guid", "=", eorder_guid), ("state", "!=", "cancel")], limit=1):
                return True

        if Picking.search([
            ("monta_bun_import", "=", True),
            ("monta_webshop_order_id", "=", webshop_id),
            ("state", "!=", "cancel"),
        ], limit=1):
            return True

        return False

    # ------------------------------------------------------------------
    # Stock check, validation & backdating on Location 224
    # ------------------------------------------------------------------
    @api.model
    def _get_on_hand_at_location(self, product, location):
        quants = self.env["stock.quant"].sudo().search([
            ("product_id", "=", product.id),
            ("location_id", "child_of", location.id),
        ])
        return sum(q.quantity for q in quants)

    @api.model
    def _resolve_outgoing_picking_type(self, cfg, company):
        if cfg.bun_picking_type_id:
            return cfg.bun_picking_type_id
        if cfg.bun_warehouse_id and cfg.bun_warehouse_id.out_type_id:
            return cfg.bun_warehouse_id.out_type_id
        wh = self.env["stock.warehouse"].sudo().search([("company_id", "=", company.id)], limit=1)
        if wh and wh.out_type_id:
            return wh.out_type_id
        return self.env["stock.picking.type"].sudo().search([
            ("code", "=", "outgoing"),
            ("company_id", "=", company.id),
        ], limit=1)

    @api.model
    def _validate_and_backdate_picking(
        self,
        cfg,
        picking,
        src_location,
        shipped_dt,
        webshop_id,
        has_unknown_sku=False,
        auto_validate=True,
        sale_order=None,
    ):
        """
        Force source location (Monta/Stock 224), check stock availability without
        allowing negative auto-adjustments, validate if eligible, and stamp date_done
        & move dates to Monta's shipped_dt.
        Returns ``(validated_bool, error_or_None)``.
        """
        Log = self.env["monta.sale.log"].sudo()
        dest_loc = picking.location_dest_id or self.env.ref(
            "stock.stock_location_customers", raise_if_not_found=False
        )

        # Ensure picking and all moves pull strictly from src_location (location 224)
        picking.sudo().write({
            "location_id": src_location.id,
            "scheduled_date": shipped_dt,
            "monta_bun_import": True,
            "monta_webshop_order_id": webshop_id,
            "monta_status": "Shipped",
            "monta_shipped_at": shipped_dt,
            "monta_delivery_date": shipped_dt.date(),
        })
        active_moves = picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if active_moves:
            active_moves.sudo().write({
                "location_id": src_location.id,
                "date": shipped_dt,
            })
        if picking.move_line_ids:
            picking.move_line_ids.sudo().write({"location_id": src_location.id})

        if picking.state == "draft":
            picking.sudo().action_confirm()

        if has_unknown_sku:
            reason = f"Order {webshop_id}: delivery {picking.name} left open due to unmapped/ambiguous SKU(s)."
            return False, reason

        if not auto_validate:
            picking.sudo().action_assign()
            return False, None

        # Explicit stock check on location 224 (never drive stock negative silently)
        shortages = []
        required_by_product = defaultdict(float)
        for move in active_moves:
            required_by_product[move.product_id] += move.product_uom_qty

        for prod, req_qty in required_by_product.items():
            on_hand = self._get_on_hand_at_location(prod, src_location)
            if on_hand + 1e-6 < req_qty:
                shortages.append(
                    f"{prod.display_name} (SKU {prod.default_code or prod.monta_sku or prod.id}): "
                    f"need {req_qty}, on-hand in {src_location.display_name} is {on_hand}"
                )

        if shortages:
            err_msg = (
                f"Insufficient stock in {src_location.display_name} for {webshop_id} "
                f"(picking {picking.name} left open): " + "; ".join(shortages)
            )
            Log.log_event(
                name=f"Insufficient Stock [{webshop_id}] - {picking.name}",
                payload={
                    "webshop_order_id": webshop_id,
                    "picking": picking.name,
                    "location": src_location.display_name,
                    "shortages": shortages,
                },
                level="error",
                sale_order=sale_order,
                picking=picking,
                category="bun_import",
            )
            cfg.notify_alert(f"Insufficient Stock for {webshop_id}", err_msg, target_record=picking)
            return False, err_msg

        # Never turn off product tracking: check if tracked moves have lots (or Odoo auto-reserves them).
        move_target_qty = {m.id: float(m.product_uom_qty or 0.0) for m in active_moves}
        missing_lots = picking._monta_find_missing_lot_moves(active_moves, move_target_qty)
        if missing_lots:
            try:
                picking.sudo().action_assign()
            except Exception:
                pass
            missing_lots = picking._monta_find_missing_lot_moves(active_moves, move_target_qty)

        if missing_lots:
            picking._monta_mark_waiting_for_lot(
                missing_lots,
                prefix="Shipped by Monta.",
                operation_type="shipment_confirm",
                monta_ref=webshop_id,
                retry_payload={
                    "bun_import": True,
                    "shipped_dt": fields.Datetime.to_string(shipped_dt),
                    "waiting_for_lot": True,
                },
                target_qty_map=move_target_qty,
            )
            return False, None

        picking._monta_apply_target_quantities_preserving_lots(active_moves, move_target_qty)

        res = picking.sudo().with_context(
            skip_backorder=True,
            picking_label_report=False,
            monta_skip_push=True,
            monta_automated_close=True,
        ).button_validate()

        # Adjustment 8: Never auto-confirm expired lots or unexpected wizards
        if picking.state != "done":
            picking._monta_handle_validation_not_done(
                res,
                operation_type="shipment_confirm",
                monta_ref=webshop_id,
                retry_payload={
                    "bun_import": True,
                    "shipped_dt": fields.Datetime.to_string(shipped_dt),
                    "waiting_for_lot": True,
                },
            )
            return False, None

        # Odoo 18 _action_done() stamps fields.Datetime.now(); backdate to Monta's shipped_dt
        picking._monta_backdate_done_picking(shipped_dt)
        picking._monta_record_lot_source_on_done()
        picking._monta_clear_waiting_for_lot()

        return True, None

    # ------------------------------------------------------------------
    # Booking Mode A: One Sale Order per BUN order (Ticket #7414)
    # ------------------------------------------------------------------
    @api.model
    def _import_bun_as_sale_order(self, cfg, order_dict, sku_qty_map, shipped_dt):
        """
        Create and confirm one Sale Order for a shipped BUN order, force coffee &
        transport taxes, keep invoice pending ('to invoice'), and validate the
        delivery from Monta/Stock (224) dated to shipped_dt.
        """
        Product = self.env["product.product"].sudo()
        SaleOrder = self.env["sale.order"].sudo().with_company(cfg.bun_company_id)
        SaleLine = self.env["sale.order.line"].sudo().with_company(cfg.bun_company_id)

        wid = str(order_dict.get("WebshopOrderId") or "").strip()
        guid = str(order_dict.get("MontaEorderGuid") or "").strip() or False
        eorder_id = int(order_dict.get("MontaEorderId") or 0)
        company = cfg.bun_company_id

        so_vals = {
            "company_id": company.id,
            "partner_id": cfg.bun_partner_id.id,
            "pricelist_id": cfg.bun_pricelist_id.id,
            "payment_term_id": cfg.bun_payment_term_id.id,
            "client_order_ref": wid,
            "date_order": shipped_dt,
            "origin": f"Monta {wid}",
            "monta_bun_import": True,
            "monta_eorder_guid": guid,
            "monta_order_id": wid,
            "monta_sync_state": "sent",
            "monta_status": "Shipped",
        }
        if cfg.bun_warehouse_id:
            so_vals["warehouse_id"] = cfg.bun_warehouse_id.id

        so = SaleOrder.with_context(skip_monta_write_hook=True).create(so_vals)

        has_unknown_sku = False
        for sku, shipped_qty in sku_qty_map.items():
            prod, err = Product.resolve_monta_primary_product(
                sku=sku,
                company=company,
                pricelist=cfg.bun_pricelist_id,
                allow_pricelist_fallback=True,
                log_errors=True,
                notify=True,
                context_ref=f"BUN Order {wid}",
                sale_order=so,
            )
            if not prod:
                has_unknown_sku = True
                continue

            # Let Odoo's pricelist compute price_unit (do NOT hard-code price_unit)
            line_vals = {
                "order_id": so.id,
                "product_id": prod.id,
                "product_uom_qty": shipped_qty,
                "tax_id": [Command.set([cfg.bun_coffee_tax_id.id])],
            }
            if prod.uom_id:
                line_vals["product_uom"] = prod.uom_id.id
            SaleLine.with_context(skip_monta_write_hook=True).create(line_vals)

        # Extra line: 1 x VERVOER (Transportation costs) with forced transport tax
        vervoer = cfg.bun_transport_product_id
        vervoer_vals = {
            "order_id": so.id,
            "product_id": vervoer.id,
            "product_uom_qty": 1.0,
            "tax_id": [Command.set([cfg.bun_transport_tax_id.id])],
            "sequence": 900,
        }
        if vervoer.uom_id:
            vervoer_vals["product_uom"] = vervoer.uom_id.id
        SaleLine.with_context(skip_monta_write_hook=True).create(vervoer_vals)

        # Confirm SO (picking push-back is blocked by monta_bun_import=True)
        so.with_context(skip_monta_write_hook=True, monta_skip_push=True).action_confirm()
        # Preserve shipped_dt on date_order in case action_confirm overwrote date_order with now()
        so.with_context(skip_monta_write_hook=True).write({"date_order": shipped_dt})

        pickings = so.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state != "cancel"
        )
        if not pickings and not has_unknown_sku:
            # Safety net if all mapped products were non-stockable
            return so, True, None

        any_error = None
        for picking in pickings:
            pick_update = {
                "origin": f"BUN {wid}",
                "monta_bun_import": True,
                "monta_eorder_guid": guid,
                "monta_eorder_id": eorder_id,
                "monta_webshop_order_id": wid,
            }
            if cfg.bun_picking_type_id and picking.picking_type_id.id != cfg.bun_picking_type_id.id:
                pick_update["picking_type_id"] = cfg.bun_picking_type_id.id
            picking.sudo().write(pick_update)

            _ok, err = self._validate_and_backdate_picking(
                cfg=cfg,
                picking=picking,
                src_location=cfg.bun_location_id,
                shipped_dt=shipped_dt,
                webshop_id=wid,
                has_unknown_sku=has_unknown_sku,
                auto_validate=cfg.bun_auto_validate_delivery,
                sale_order=so,
            )
            if err:
                any_error = err

        if has_unknown_sku and not any_error:
            any_error = f"Order {wid} had unmapped/ambiguous SKU(s); delivery left open."

        return so, (any_error is None), any_error

    # ------------------------------------------------------------------
    # Booking Mode B & Portal Orders: Standalone Picking (+ optional Monthly SO link)
    # ------------------------------------------------------------------
    @api.model
    def _resolve_portal_partner(self, cfg, order_dict, company):
        consumer = order_dict.get("ConsumerDetails") or {}
        addr = consumer.get("DeliveryAddress") or consumer.get("InvoiceAddress") or {}
        email = (addr.get("EmailAddress") or "").strip()
        Partner = self.env["res.partner"].sudo()
        if email and email.lower() != "test@example.com":
            found = Partner.search([
                ("email", "=ilike", email),
                ("company_id", "in", [company.id, False]),
            ], limit=1)
            if found:
                return found
        if cfg.portal_default_partner_id:
            return cfg.portal_default_partner_id
        return cfg.bun_partner_id or company.partner_id

    @api.model
    def _import_as_standalone_picking(self, cfg, order_dict, sku_qty_map, shipped_dt, is_bun=False):
        """
        Create an outgoing stock.picking out of Monta/Stock (224) for a Monta-originated
        shipment (either a Monta Portal order, or a BUN order in picking_to_monthly_so mode).
        Optionally links BUN moves to cfg.bun_monthly_sale_order_id without creating
        a second delivery.
        """
        Product = self.env["product.product"].sudo()
        Picking = self.env["stock.picking"].sudo()
        SaleLine = self.env["sale.order.line"].sudo()

        company = cfg.bun_company_id
        wid = str(order_dict.get("WebshopOrderId") or "").strip()
        guid = str(order_dict.get("MontaEorderGuid") or "").strip() or False
        eorder_id = int(order_dict.get("MontaEorderId") or 0)

        partner = cfg.bun_partner_id if is_bun else self._resolve_portal_partner(cfg, order_dict, company)
        picking_type = self._resolve_outgoing_picking_type(cfg, company)
        src_loc = cfg.bun_location_id
        dest_loc = (
            (picking_type.default_location_dest_id if picking_type else False)
            or self.env.ref("stock.stock_location_customers", raise_if_not_found=False)
        )

        monthly_so = (
            cfg.bun_monthly_sale_order_id
            if (is_bun and cfg.bun_booking_mode == "picking_to_monthly_so" and cfg.bun_monthly_sale_order_id)
            else self.env["sale.order"]
        )

        has_unknown_sku = False
        move_commands = []
        for sku, shipped_qty in sku_qty_map.items():
            prod, _err = Product.resolve_monta_primary_product(
                sku=sku,
                company=company,
                pricelist=cfg.bun_pricelist_id if is_bun else None,
                allow_pricelist_fallback=is_bun,
                log_errors=True,
                notify=True,
                context_ref=f"{'BUN' if is_bun else 'Monta Portal'} Order {wid}",
                sale_order=monthly_so or None,
            )
            if not prod:
                has_unknown_sku = True
                continue

            sale_line_id = False
            if monthly_so:
                # Link onto monthly Bundles SO without triggering a second stock picking
                existing_line = monthly_so.order_line.filtered(
                    lambda l: l.product_id.id == prod.id and not l.display_type
                )[:1]
                if existing_line:
                    existing_line.with_context(
                        skip_monta_write_hook=True, monta_skip_stock_rule=True
                    ).write({"product_uom_qty": existing_line.product_uom_qty + shipped_qty})
                    sale_line_id = existing_line.id
                else:
                    sl_vals = {
                        "order_id": monthly_so.id,
                        "product_id": prod.id,
                        "product_uom_qty": shipped_qty,
                    }
                    if cfg.bun_coffee_tax_id:
                        sl_vals["tax_id"] = [Command.set([cfg.bun_coffee_tax_id.id])]
                    new_sl = SaleLine.with_context(
                        skip_monta_write_hook=True, monta_skip_stock_rule=True
                    ).create(sl_vals)
                    sale_line_id = new_sl.id

            move_commands.append(Command.create({
                "name": prod.display_name,
                "product_id": prod.id,
                "product_uom_qty": shipped_qty,
                "product_uom": prod.uom_id.id,
                "location_id": src_loc.id,
                "location_dest_id": dest_loc.id,
                "company_id": company.id,
                "date": shipped_dt,
                "sale_line_id": sale_line_id,
            }))

        if monthly_so and is_bun and cfg.bun_transport_product_id:
            vervoer = cfg.bun_transport_product_id
            v_line = monthly_so.order_line.filtered(lambda l: l.product_id.id == vervoer.id)[:1]
            if v_line:
                v_line.with_context(skip_monta_write_hook=True, monta_skip_stock_rule=True).write({
                    "product_uom_qty": v_line.product_uom_qty + 1.0
                })
            else:
                v_vals = {
                    "order_id": monthly_so.id,
                    "product_id": vervoer.id,
                    "product_uom_qty": 1.0,
                    "sequence": 900,
                }
                if cfg.bun_transport_tax_id:
                    v_vals["tax_id"] = [Command.set([cfg.bun_transport_tax_id.id])]
                SaleLine.with_context(skip_monta_write_hook=True, monta_skip_stock_rule=True).create(v_vals)

        if not move_commands:
            err = f"Order {wid}: zero mapped stock moves created (all SKUs unmapped)."
            return self.env["stock.picking"], False, err

        origin_label = f"BUN {wid}" if is_bun else f"Monta Portal {wid}"
        picking = Picking.with_context(monta_skip_push=True).create({
            "picking_type_id": picking_type.id,
            "partner_id": partner.id if partner else False,
            "origin": origin_label,
            "sale_id": monthly_so.id if monthly_so else False,
            "location_id": src_loc.id,
            "location_dest_id": dest_loc.id,
            "company_id": company.id,
            "scheduled_date": shipped_dt,
            "move_type": "direct",
            "monta_bun_import": True,
            "monta_eorder_guid": guid,
            "monta_eorder_id": eorder_id,
            "monta_webshop_order_id": wid,
            "move_ids": move_commands,
        })

        auto_val = cfg.bun_auto_validate_delivery if is_bun else cfg.portal_auto_validate_delivery
        _ok, err = self._validate_and_backdate_picking(
            cfg=cfg,
            picking=picking,
            src_location=src_loc,
            shipped_dt=shipped_dt,
            webshop_id=wid,
            has_unknown_sku=has_unknown_sku,
            auto_validate=auto_val,
            sale_order=monthly_so or None,
        )
        return picking, (err is None), err

    # ------------------------------------------------------------------
    # Public entry point (cron + manual button)
    # ------------------------------------------------------------------
    @api.model
    def run_outbound_import(self):
        """
        Pull shipped Monta-originated orders (BUN + optional Portal orders) and
        book them idempotently in Odoo without pushing back to Monta.
        """
        Log = self.env["monta.sale.log"].sudo()
        cfg = self.env["monta.config"].sudo().get_singleton()

        summary = {
            "fetched": 0,
            "created": 0,
            "skipped_existing": 0,
            "errors": 0,
        }

        if not cfg or not cfg.enabled or (not cfg.bun_import_enable and not cfg.portal_import_enable):
            return summary

        ok_settings, missing = self._validate_settings(cfg)
        if not ok_settings:
            msg = "Monta Outbound / BUN Import skipped — missing required settings: " + ", ".join(missing)
            Log.log_event(
                name="Monta BUN Import Skipped (Missing Settings)",
                payload={"missing_settings": missing, "message": msg},
                level="error",
                category="bun_import",
            )
            return summary

        run_started_at = fields.Datetime.now()
        tz_name = (cfg.warehouse_tz or "Europe/Amsterdam").strip()
        start_dt = cfg.bun_start_date or fields.Datetime.from_string(_DEFAULT_BUN_START)
        since_dt = cfg.bun_last_sync or start_dt
        if since_dt < start_dt:
            since_dt = start_dt

        client = MontaClient(self.env, company=cfg.bun_company_id)
        try:
            raw_orders = self._fetch_shipped_orders_since(cfg, client, since_dt, start_dt)
        except Exception as exc:
            summary["errors"] += 1
            Log.log_event(
                name="Monta BUN Import Fetch Failed",
                payload={"error": str(exc), "since": str(since_dt)},
                level="error",
                category="bun_import",
            )
            return summary

        bun_prefix = (cfg.bun_prefix or "BUN").strip()

        for ord_dict in raw_orders:
            if ord_dict.get("Deleted"):
                continue

            wid = str(ord_dict.get("WebshopOrderId") or "").strip()
            if not wid:
                continue

            shipped_raw = ord_dict.get("Shipped") or ord_dict.get("ShippedDate")
            shipped_dt = self._parse_monta_dt_to_utc_naive(shipped_raw, tz_name)
            if not shipped_dt or shipped_dt < start_dt:
                # Strictly ignore unshipped orders and orders shipped before 2026-12-01
                continue

            is_bun = wid.upper().startswith(bun_prefix.upper())
            if is_bun and not cfg.bun_import_enable:
                continue
            if not is_bun:
                if not cfg.portal_import_enable:
                    continue
                if self._is_odoo_originated_order(wid, cfg.bun_company_id):
                    continue

            summary["fetched"] += 1
            guid = str(ord_dict.get("MontaEorderGuid") or "").strip() or False

            if self._is_already_imported(cfg, wid, guid, is_bun=is_bun):
                summary["skipped_existing"] += 1
                continue

            try:
                with self.env.cr.savepoint():
                    sku_qty = self.extract_shipped_sku_quantities(client, ord_dict)
                    if not sku_qty:
                        summary["errors"] += 1
                        Log.log_event(
                            name=f"Monta Outbound Import [{wid}] - Empty Shipped Lines",
                            payload={"webshop_order_id": wid, "order": ord_dict},
                            level="error",
                            category="bun_import",
                        )
                        continue

                    if is_bun and cfg.bun_booking_mode == "sale_order_per_bun":
                        _rec, ok, err = self._import_bun_as_sale_order(cfg, ord_dict, sku_qty, shipped_dt)
                    else:
                        _rec, ok, err = self._import_as_standalone_picking(
                            cfg, ord_dict, sku_qty, shipped_dt, is_bun=is_bun
                        )

                    summary["created"] += 1
                    if not ok or err:
                        summary["errors"] += 1
            except Exception as exc:
                summary["errors"] += 1
                _logger.exception("[Monta BUN Import] Failed importing %s", wid)
                Log.log_event(
                    name=f"Monta Outbound Import Exception [{wid}]",
                    payload={"webshop_order_id": wid, "error": str(exc)},
                    level="error",
                    category="bun_import",
                )

        # Advance cursor only after the batch completed without fatal fetch crash
        cfg.sudo().write({"bun_last_sync": run_started_at})

        Log.log_event(
            name=(
                f"Monta BUN/Outbound Sync Summary — "
                f"fetched={summary['fetched']} created={summary['created']} "
                f"skipped={summary['skipped_existing']} errors={summary['errors']}"
            ),
            payload={**summary, "since": str(since_dt), "finished_at": str(run_started_at)},
            level="error" if summary["errors"] > 0 else "info",
            category="bun_import",
        )
        return summary

