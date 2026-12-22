# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    monta_status = fields.Char(string="Monta Status", copy=False, index=True)
    monta_status_code = fields.Char(string="Monta Status Code", copy=False)
    monta_status_source = fields.Selection(
        selection=[("shipments", "Shipments"), ("orderevents", "Order Events"), ("orders", "Orders Header")],
        string="Monta Status Source",
        copy=False,
    )
    monta_track_trace = fields.Char(string="Monta Track & Trace", copy=False)
    monta_last_sync = fields.Datetime(string="Monta Last Sync", copy=False)

    def _monta_candidate_reference(self):
        self.ensure_one()
        return self.name

    def action_monta_sync_status(self):
        _logger.info("[Monta] Manual sync for %d sales orders", len(self))
        self._monta_sync_batch()
        return True

    @api.model
    def cron_monta_sync_status(self, batch_limit=200):
        from dateutil.relativedelta import relativedelta
        cutoff = fields.Datetime.now() - relativedelta(days=60)
        
        # 1. Sync Sale Orders (Initial deliveries)
        domain = [
            ("state", "in", ["sale", "done"]), 
            ("monta_bun_import", "=", False),
            ("create_date", ">", cutoff),
            ("monta_status", "not in", ("Delivered", "delivered", "Cancelled", "cancelled", "Error", "error", "Blocked", "blocked")),
        ]
        orders = self.search(domain, limit=batch_limit, order="write_date desc")
        _logger.info("[Monta] Cron sync starting for %d orders", len(orders))
        orders._monta_sync_batch()
        
        # 2. Sync Pickings (Crucial for Subscription Renewals!)
        # Always include open pushed pickings (state not in done/cancel) so deferred renewals validate reliably.
        pick_domain = [
            ("picking_type_code", "=", "outgoing"),
            ("monta_pushed", "=", True),
            ("monta_bun_import", "=", False),
            ("create_date", ">", cutoff),
            "|",
            ("state", "not in", ("done", "cancel")),
            ("monta_status", "not in", ("Delivered", "delivered", "Cancelled", "cancelled", "Error", "error", "Blocked", "blocked")),
        ]
        pickings = self.env["stock.picking"].search(pick_domain, limit=batch_limit, order="write_date desc")
        _logger.info("[Monta] Cron sync starting for %d pickings", len(pickings))
        pickings._monta_sync_batch()

        # 3. Pull Monta-originated shipped outbound orders (BUN & Portal)
        try:
            self.env["monta.outbound.import.service"].sudo().run_outbound_import()
        except Exception:
            _logger.exception("[Monta] Outbound/BUN import failed inside cron_monta_sync_status")

        # 4. Pull received Monta /inbounds PO receipts
        try:
            self.env["monta.inbound.receipt.service"].sudo().run_inbound_receipt_sync()
        except Exception:
            _logger.exception("[Monta] Inbound receipt sync failed inside cron_monta_sync_status")

        # 5. Process due confirmation retries with exponential back-off
        try:
            self.env["monta.confirmation.retry"].sudo().process_due_retries()
        except Exception:
            _logger.exception("[Monta] Confirmation retry processing failed inside cron_monta_sync_status")
        
        _logger.info("[Monta] Cron sync finished")
        return True

    def _monta_sync_batch(self):
        from ..services.monta_status_resolver import MontaStatusResolver

        Snapshot = self.env["monta.order.status"].sudo()

        # Cache resolvers per company (so we don't init one per order)
        resolver_by_company = {}

        for so in self:
            ref = so._monta_candidate_reference()
            if not ref:
                _logger.warning("[Monta] %s has no reference; skipping", so.display_name)
                continue

            company = so.company_id or self.env.company
            resolver = resolver_by_company.get(company.id)
            if not resolver:
                try:
                    resolver = MontaStatusResolver(self.env, company=company)
                    resolver_by_company[company.id] = resolver
                except Exception as e:
                    _logger.exception(
                        "[Monta] Resolver init failed for company %s (%s): %s",
                        company.display_name,
                        company.id,
                        e,
                    )
                    try:
                        if "monta_on_monta" in so._fields:
                            so.write({"monta_on_monta": False})
                    except Exception:
                        pass
                    continue

            try:
                status, meta = resolver.resolve(ref)
            except Exception as e:
                _logger.exception("[Monta] %s (%s) -> resolve() failed: %s", so.name, ref, e)
                continue

            meta = meta or {}
            now = fields.Datetime.now()

            # Not found -> mark as not available on Monta, upsert snapshot with reason
            if not status:
                try:
                    if "monta_on_monta" in so._fields:
                        so.write({"monta_on_monta": False})
                    Snapshot.upsert_for_order(
                        so,
                        order_status=False,
                        delivery_message=meta.get("reason"),
                        status_raw=meta.get("status_raw"),
                        last_sync=now,
                    )
                except Exception:
                    _logger.exception("[Monta] Snapshot upsert failed for %s on not-found", so.name)

                _logger.warning("[Monta] %s (%s) -> no status returned (%s)", so.name, ref, meta)
                continue

            # Use raw Monta status for display accuracy
            raw_status = meta.get("monta_raw_status") or status

            vals_so = {
                "monta_status": raw_status,
                "monta_status_code": meta.get("status_code"),
                "monta_status_source": meta.get("source") or "orders",
                "monta_track_trace": meta.get("track_trace"),
                "monta_last_sync": now,
            }

            # Optional mirrors if present
            if "monta_order_ref" in so._fields:
                vals_so["monta_order_ref"] = meta.get("monta_order_ref")
            if "monta_delivery_message" in so._fields:
                vals_so["monta_delivery_message"] = meta.get("delivery_message")
            if "monta_delivery_date" in so._fields:
                vals_so["monta_delivery_date"] = meta.get("delivery_date")
            if "monta_status_raw" in so._fields:
                vals_so["monta_status_raw"] = meta.get("status_raw")

            # Mirror Available on Monta (true if we have a stable Monta ref)
            if "monta_on_monta" in so._fields:
                vals_so["monta_on_monta"] = bool(meta.get("monta_order_ref"))

            try:
                so.write(vals_so)

                # FIX: Only update the BASE picking (webshop_order_id == SO name),
                # NOT renewal pickings. Renewal pickings have their own Monta order
                # references and must be synced independently below.
                base_pickings = so.picking_ids.filtered(
                    lambda p: p.picking_type_code == "outgoing"
                    and (p.monta_pushed or p.monta_webshop_order_id)
                    and (p.monta_webshop_order_id == so.name or not p.monta_webshop_order_id)
                )
                if base_pickings:
                    vals_pick = {
                        "monta_status": raw_status,
                        "monta_status_code": meta.get("status_code"),
                        "monta_track_trace": meta.get("track_trace"),
                        "monta_delivery_date": meta.get("delivery_date"),
                    }
                    base_pickings.write(vals_pick)

                    # Auto-validate picking when Monta confirms Shipped / Delivered
                    shipped_lower = (raw_status or "").lower()
                    is_shipped_now = ("shipped" in shipped_lower) or ("delivered" in shipped_lower) or (status == "shipped") or (status == "delivered")
                    for picking in base_pickings:
                        if is_shipped_now and picking.state not in ("done", "cancel"):
                            _logger.info("[Monta propagation] Validating picking %s with Monta shipped quantities", picking.name)
                            picking._monta_validate_on_shipped_confirmation(webshop_order_id=ref, meta=meta)
            except Exception as e:
                _logger.exception("[Monta] SO status propagation to pickings failed for %s: %s", so.name, e)

            # Snapshot for history/audit
            try:
                Snapshot.upsert_for_order(
                    so,
                    monta_order_ref=meta.get("monta_order_ref") or so.name,
                    monta_raw_status=raw_status,
                    order_status=status,
                    delivery_message=meta.get("delivery_message"),
                    track_trace_url=meta.get("track_trace"),
                    delivery_date=meta.get("delivery_date"),
                    status_raw=meta.get("status_raw"),
                    last_sync=now,
                )
            except Exception as e:
                _logger.exception("[Monta] Snapshot upsert failed for %s: %s", so.name, e)

            # FIX: Resolve each renewal picking INDEPENDENTLY against Monta
            # so each gets its own accurate status instead of inheriting the SO's.
            try:
                renewal_pickings = so.picking_ids.filtered(
                    lambda p: p.picking_type_code == "outgoing"
                    and p.monta_pushed
                    and p.monta_webshop_order_id
                    and p.monta_webshop_order_id != so.name  # skip the base picking
                )
                for rp in renewal_pickings:
                    try:
                        rp_status, rp_meta = resolver.resolve(rp.monta_webshop_order_id)
                        rp_meta = rp_meta or {}
                        rp_raw = rp_meta.get("monta_raw_status") or rp_status or raw_status
                        rp_display = rp_raw or raw_status

                        # Update the picking itself with its own status
                        rp.write({
                            "monta_status": rp_display,
                            "monta_status_code": rp_meta.get("status_code") or meta.get("status_code"),
                            "monta_track_trace": rp_meta.get("track_trace") or meta.get("track_trace"),
                            "monta_delivery_date": rp_meta.get("delivery_date") or meta.get("delivery_date"),
                        })

                        # Auto-validate renewal picking with Monta shipped quantities & shipped timestamp
                        rp_lower = (rp_display or "").lower()
                        rp_is_shipped = ("shipped" in rp_lower) or ("delivered" in rp_lower) or (rp_status in ("shipped", "delivered"))
                        if rp_is_shipped and rp.state not in ("done", "cancel"):
                            _logger.info("[Monta] Validating renewal picking %s with Monta shipped quantities", rp.name)
                            rp._monta_validate_on_shipped_confirmation(
                                webshop_order_id=rp.monta_webshop_order_id,
                                meta=rp_meta,
                            )

                        Snapshot.upsert_for_renewal(
                            so,
                            rp,
                            rp.monta_webshop_order_id,
                            monta_order_ref=rp_meta.get("monta_order_ref") or rp.monta_webshop_order_id,
                            monta_raw_status=rp_display,
                            status=rp_status or status,
                            delivery_message=rp_meta.get("delivery_message") or meta.get("delivery_message"),
                            track_trace=rp_meta.get("track_trace") or meta.get("track_trace"),
                            delivery_date=rp_meta.get("delivery_date") or meta.get("delivery_date"),
                            status_raw=rp_meta.get("status_raw") or meta.get("status_raw"),
                            last_sync=now,
                        )
                    except Exception as e:
                        _logger.warning(
                            "[Monta] Could not resolve renewal picking %s independently, "
                            "falling back to SO status: %s", rp.name, e
                        )
                        # Fallback: use SO-level status
                        Snapshot.upsert_for_renewal(
                            so,
                            rp,
                            rp.monta_webshop_order_id,
                            monta_order_ref=meta.get("monta_order_ref") or rp.monta_webshop_order_id,
                            monta_raw_status=raw_status,
                            status=status,
                            delivery_message=meta.get("delivery_message"),
                            track_trace=meta.get("track_trace"),
                            delivery_date=meta.get("delivery_date"),
                            status_raw=meta.get("status_raw"),
                            last_sync=now,
                        )
            except Exception as e:
                _logger.exception("[Monta] Renewal snapshot propagation failed for %s: %s", so.name, e)


class StockPicking(models.Model):
    _inherit = "stock.picking"

    def _monta_candidate_reference(self):
        self.ensure_one()
        webshop_id = self.monta_webshop_order_id
        if webshop_id:
            return webshop_id
        return False

    def action_monta_sync_status(self):
        _logger.info("[Monta] Manual sync for %d pickings", len(self))
        self._monta_sync_batch()
        return True

    @api.model
    def cron_monta_sync_status(self, batch_limit=200):
        domain = [
            ("picking_type_code", "=", "outgoing"),
            ("monta_pushed", "=", True),
            ("monta_bun_import", "=", False),
            ("monta_status", "not in", ["Shipped", "Delivered"]),
        ]
        pickings = self.search(domain, limit=batch_limit, order="write_date desc")
        _logger.info("[Monta] Picking Cron sync starting for %d pickings", len(pickings))
        pickings._monta_sync_batch()
        _logger.info("[Monta] Picking Cron sync finished")
        return True

    def _monta_sync_batch(self):
        from ..services.monta_status_resolver import MontaStatusResolver
        Snapshot = self.env["monta.order.status"].sudo()
        resolver_by_company = {}

        for picking in self:
            ref = picking._monta_candidate_reference()
            if not ref:
                continue

            company = picking.company_id or self.env.company
            resolver = resolver_by_company.get(company.id)
            if not resolver:
                try:
                    resolver = MontaStatusResolver(self.env, company=company)
                    resolver_by_company[company.id] = resolver
                except Exception as e:
                    _logger.exception("[Monta] Resolver init failed for company %s: %s", company.display_name, e)
                    continue

            try:
                status, meta = resolver.resolve(ref)
            except Exception as e:
                _logger.exception("[Monta] Picking %s (%s) -> resolve() failed: %s", picking.name, ref, e)
                continue

            meta = meta or {}
            now = fields.Datetime.now()

            if not status:
                try:
                    Snapshot.upsert_for_renewal(
                        picking.sale_id,
                        picking,
                        ref,
                        status=False,
                        delivery_message=meta.get("reason"),
                        status_raw=meta.get("status_raw"),
                        last_sync=now,
                    )
                except Exception:
                    _logger.exception("[Monta] Snapshot upsert failed for picking %s", picking.name)
                continue

            # Use raw Monta status for display accuracy
            raw_status = meta.get("monta_raw_status") or status

            vals = {
                "monta_status": raw_status,
                "monta_status_code": meta.get("status_code"),
                "monta_track_trace": meta.get("track_trace"),
                "monta_delivery_date": meta.get("delivery_date"),
            }
            try:
                picking.write(vals)

                # FIX: Only propagate to SO if this is the BASE delivery (not a renewal).
                # Renewal pickings should NOT overwrite the SO-level status, because
                # the SO status should reflect the SO's own Monta order, not a renewal's.
                is_base_picking = (
                    picking.sale_id
                    and (picking.monta_webshop_order_id == picking.sale_id.name or not picking.monta_webshop_order_id)
                )
                if picking.sale_id and is_base_picking:
                    vals_so = {
                        "monta_status": raw_status,
                        "monta_status_code": meta.get("status_code"),
                        "monta_track_trace": meta.get("track_trace"),
                        "monta_last_sync": now,
                    }
                    if "monta_delivery_date" in picking.sale_id._fields:
                        vals_so["monta_delivery_date"] = meta.get("delivery_date")
                    if "monta_delivery_message" in picking.sale_id._fields:
                        vals_so["monta_delivery_message"] = meta.get("delivery_message")
                    picking.sale_id.write(vals_so)
                
                # Auto-validate picking with Monta shipped quantities & shipped timestamp
                shipped_lower = (raw_status or "").lower()
                is_shipped_now = ("shipped" in shipped_lower) or ("delivered" in shipped_lower) or (status in ("shipped", "delivered"))
                if is_shipped_now and picking.state not in ("done", "cancel"):
                    _logger.info("[Monta] Validating picking %s with Monta shipped quantities", picking.name)
                    picking._monta_validate_on_shipped_confirmation(webshop_order_id=ref, meta=meta)
            except Exception as e:
                _logger.exception("[Monta] Picking %s (%s) -> write/validate failed: %s", picking.name, ref, e)

            try:
                Snapshot.upsert_for_renewal(
                    picking.sale_id,
                    picking,
                    ref,
                    monta_order_ref=meta.get("monta_order_ref") or ref,
                    monta_raw_status=raw_status,
                    status=status,
                    delivery_message=meta.get("delivery_message"),
                    track_trace=meta.get("track_trace"),
                    delivery_date=meta.get("delivery_date"),
                    status_raw=meta.get("status_raw"),
                    last_sync=now,
                )
            except Exception as e:
                _logger.exception("[Monta] Snapshot upsert failed for picking %s: %s", picking.name, e)
