# -*- coding: utf-8 -*-
import logging
from collections import defaultdict
from datetime import timedelta

from odoo import api, fields, models, _

from ..services.monta_client import MontaClient

_logger = logging.getLogger(__name__)

_MAX_PRODUCT_PAGES = 500
_SHIPPED_STATUS_GROUPS = ("in_transit", "pickup_ready", "delivered", "returned")
_DONE_UNSHIPPED_EXCLUDED_GROUPS = ("in_transit", "pickup_ready", "delivered", "returned", "cancelled")
_DONE_UNSHIPPED_LOOKBACK_DAYS = 14


class MontaStockDiff(models.Model):
    _name = "monta.stock.diff"
    _description = "Monta vs Odoo Location 224 Stock Drift Report (Report-Only)"
    _order = "date desc, exceeds_threshold desc, sku asc"
    _rec_name = "sku"

    date = fields.Date(
        string="Date",
        required=True,
        default=fields.Date.context_today,
        index=True,
    )
    checked_at = fields.Datetime(
        string="Checked At",
        default=fields.Datetime.now,
        readonly=True,
    )
    company_id = fields.Many2one(
        "res.company",
        string="Company",
        required=True,
        index=True,
    )
    currency_id = fields.Many2one(
        "res.currency",
        related="company_id.currency_id",
        store=True,
    )
    location_id = fields.Many2one(
        "stock.location",
        string="Odoo Location",
        index=True,
    )
    sku = fields.Char(string="SKU", required=True, index=True)
    product_id = fields.Many2one(
        "product.product",
        string="Product",
        ondelete="set null",
        index=True,
    )

    odoo_qty = fields.Float(string="Odoo Qty")
    monta_qty = fields.Float(string="Monta Qty")

    # Monta stock breakdown fields (from MontaRESTApiModels.Product.Stock)
    monta_in_warehouse = fields.Float(string="Monta In Warehouse")
    monta_reserved = fields.Float(string="Monta Reserved")
    monta_in_transit = fields.Float(string="Monta In Transit")
    monta_quarantine = fields.Float(string="Monta Quarantine")
    monta_blocked = fields.Float(string="Monta Blocked")
    monta_breakdown = fields.Char(string="Monta Breakdown")

    diff_qty = fields.Float(
        string="Difference (Qty)",
        help="Odoo Location Qty minus Monta Qty (positive = Odoo higher than Monta).",
    )
    explained_qty = fields.Float(
        string="Explained by Open Deliveries / Receipts",
        help="Portion of (Odoo Qty - Monta Qty) explained by open deliveries Monta already shipped (+), "
             "open imported BUN/portal deliveries (+), done deliveries not yet shipped by Monta in the last 14 days (-), "
             "and Monta receipts not yet booked in Odoo (-).",
    )
    explained_detail = fields.Char(
        string="Explained Breakdown",
        help="Details of open shipped deliveries, done unshipped deliveries (and any >14 days not counted), and unbooked receipts.",
    )
    unexplained_diff_qty = fields.Float(
        string="Unexplained Diff (Qty)",
        help="Difference (Qty) minus Explained by Open Deliveries / Receipts. Used for threshold alerts.",
    )
    standard_cost = fields.Float(string="Standard Cost (€)")
    diff_eur = fields.Monetary(
        string="Difference (€)",
        currency_field="currency_id",
        help="(Odoo Qty - Monta Qty) × Product Standard Cost.",
    )
    diff_pct = fields.Float(string="Difference (%)")
    unexplained_diff_eur = fields.Monetary(
        string="Unexplained Diff (€)",
        currency_field="currency_id",
        help="Unexplained Diff (Qty) × Product Standard Cost.",
    )
    unexplained_diff_pct = fields.Float(string="Unexplained Diff (%)")
    exceeds_threshold = fields.Boolean(
        string="Exceeds Alert Threshold",
        default=False,
        index=True,
    )
    note = fields.Char(string="Notes")

    @api.model
    def _fetch_monta_stock_breakdown(self, client):
        """
        Fetch paginated GET /products?page=<n>&includeSplitStock=true from Monta API v6.
        Returns dict ``{sku: breakdown_dict}``. Never modifies Odoo quants.
        """
        result = {}
        page = 0
        prev_page_skus = None

        while page < _MAX_PRODUCT_PAGES:
            st, body = client.request(None, "GET", f"products?page={page}&includeSplitStock=true")
            if st == 429:
                cfg = self.env["monta.config"].sudo().get_singleton()
                if cfg and callable(getattr(cfg, "set_rate_limit_until", None)):
                    retry_after = (getattr(client, "last_response_headers", None) or {}).get("Retry-After")
                    cfg.set_rate_limit_until(seconds=retry_after)
                raise RuntimeError(f"GET /products?page={page} rate limited (HTTP 429)")
            if not (200 <= st < 300):
                raise RuntimeError(f"GET /products?page={page} failed with HTTP {st}: {body}")

            if isinstance(body, dict):
                rows = body.get("Products") or body.get("products") or body.get("items") or body.get("data") or []
            elif isinstance(body, list):
                rows = body
            else:
                rows = []

            if not rows:
                break

            page_skus = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                p_data = row.get("Product") if isinstance(row.get("Product"), dict) else row
                if not isinstance(p_data, dict):
                    continue
                sku = str(p_data.get("Sku") or p_data.get("sku") or p_data.get("SKU") or "").strip()
                if not sku:
                    continue

                st_obj = p_data.get("Stock") if isinstance(p_data.get("Stock"), dict) else (p_data.get("stock") or {})
                if not isinstance(st_obj, dict):
                    st_obj = {}

                def _num(key):
                    val = st_obj.get(key)
                    if val is None:
                        return None
                    try:
                        return float(val)
                    except (TypeError, ValueError):
                        return 0.0

                stock_all = _num("StockAll")
                in_wh_raw = _num("StockInWarehouse")
                in_warehouse = in_wh_raw if in_wh_raw is not None else (stock_all if stock_all is not None else 0.0)
                effective_monta_qty = stock_all if stock_all is not None else in_warehouse
                reserved = _num("StockReserved") or 0.0
                in_transit = _num("StockInTransit") or 0.0
                quarantine = _num("StockQuarantaine") or 0.0
                blocked = _num("StockBlocked") or 0.0

                breakdown_str = (
                    f"InWH: {in_warehouse:g} | Res: {reserved:g} | "
                    f"Transit: {in_transit:g} | Quar: {quarantine:g} | Blocked: {blocked:g}"
                )
                result[sku] = {
                    "monta_qty": effective_monta_qty,
                    "in_warehouse": in_warehouse,
                    "reserved": reserved,
                    "in_transit": in_transit,
                    "quarantine": quarantine,
                    "blocked": blocked,
                    "breakdown": breakdown_str,
                }
                page_skus.add(sku)

            if prev_page_skus is not None and page_skus and page_skus == prev_page_skus:
                break
            prev_page_skus = page_skus
            page += 1

        return result

    @api.model
    def _move_qty_in_product_uom(self, move, use_done_qty=False):
        """Return move quantity in product's base UoM without modifying anything."""
        prod = getattr(move, "product_id", False)
        if not prod:
            return 0.0
        if use_done_qty:
            qty = float(getattr(move, "quantity", 0.0) or 0.0)
            if qty <= 1e-6:
                mls = getattr(move, "move_line_ids", ()) or ()
                qty = sum(float(getattr(ml, "quantity", 0.0) or 0.0) for ml in mls)
            if qty <= 1e-6:
                qty = float(getattr(move, "product_uom_qty", 0.0) or 0.0)
        else:
            pqty = float(getattr(move, "product_qty", 0.0) or 0.0)
            if pqty > 1e-6:
                return pqty
            qty = float(getattr(move, "product_uom_qty", 0.0) or 0.0)

        move_uom = getattr(move, "product_uom", False)
        prod_uom = getattr(prod, "uom_id", False)
        if move_uom and prod_uom and getattr(move_uom, "id", None) != getattr(prod_uom, "id", None):
            if hasattr(move_uom, "_compute_quantity"):
                try:
                    qty = float(move_uom._compute_quantity(qty, prod_uom))
                except Exception:
                    pass
        return qty

    @api.model
    def _compute_explained_stock_by_product(self, company, location, primary_by_sku, now=None):
        """
        Strictly read-only calculation of expected (Odoo - Monta) differences per product_id:
          1. Open outgoing deliveries already shipped by Monta (+qty):
             - Regular/subscription deliveries (monta_pushed=True, shipped date or shipped status group)
             - Open BUN/Portal imported deliveries (monta_bun_import=True)
          2. Done outgoing deliveries pushed to Monta that are NOT shipped yet (Step 3 OFF):
             - Last 14 days: counted as explained (-qty)
             - Older than 14 days: NOT counted in explained_qty, shown in detail text
          3. Unbooked Monta receipts (monta.inbound.event not yet validated on a done receipt):
             - Counted as explained (-qty)
        Returns dict ``{product_id: {"explained_qty": float, "detail": str, ...}}``.
        """
        now = now or fields.Datetime.now()
        cutoff_14d = now - timedelta(days=_DONE_UNSHIPPED_LOOKBACK_DAYS)

        loc_ids = set(
            self.env["stock.location"].sudo().search([("id", "child_of", location.id)]).ids
        )
        if not loc_ids:
            loc_ids = {location.id}

        open_shipped_out = defaultdict(float)
        open_bun_out = defaultdict(float)
        done_unshipped_14d = defaultdict(float)
        done_unshipped_older = defaultdict(float)
        unbooked_in = defaultdict(float)

        Picking = self.env["stock.picking"].sudo()

        # 1a. Open outgoing non-BUN deliveries that Monta already shipped (+)
        open_shipped_picks = Picking.search([
            ("company_id", "=", company.id),
            ("picking_type_code", "=", "outgoing"),
            ("state", "not in", ("done", "cancel")),
            ("monta_bun_import", "=", False),
            ("monta_pushed", "=", True),
            "|",
            ("monta_shipped_at", "!=", False),
            ("monta_status_group", "in", list(_SHIPPED_STATUS_GROUPS)),
        ])
        for p in open_shipped_picks:
            for m in p.move_ids:
                if m.state in ("done", "cancel") or not m.product_id:
                    continue
                if m.location_id and m.location_id.id not in loc_ids:
                    continue
                q = self._move_qty_in_product_uom(m, use_done_qty=False)
                if q > 1e-6:
                    open_shipped_out[m.product_id.id] += q

        # 1b. Open BUN / Portal outgoing deliveries (already shipped in Monta) (+)
        open_bun_picks = Picking.search([
            ("company_id", "=", company.id),
            ("picking_type_code", "=", "outgoing"),
            ("state", "not in", ("done", "cancel")),
            ("monta_bun_import", "=", True),
        ])
        for p in open_bun_picks:
            for m in p.move_ids:
                if m.state in ("done", "cancel") or not m.product_id:
                    continue
                if m.location_id and m.location_id.id not in loc_ids:
                    continue
                q = self._move_qty_in_product_uom(m, use_done_qty=False)
                if q > 1e-6:
                    open_bun_out[m.product_id.id] += q

        # 2. Done outgoing deliveries pushed to Monta without shipped status/date (Step 3 OFF)
        done_unshipped_picks = Picking.search([
            ("company_id", "=", company.id),
            ("picking_type_code", "=", "outgoing"),
            ("state", "=", "done"),
            ("monta_bun_import", "=", False),
            ("monta_pushed", "=", True),
            ("monta_shipped_at", "=", False),
            "|",
            ("monta_status_group", "=", False),
            ("monta_status_group", "not in", list(_DONE_UNSHIPPED_EXCLUDED_GROUPS)),
        ])
        for p in done_unshipped_picks:
            ref_dt = p.date_done or p.monta_last_push or getattr(p, "write_date", False)
            is_recent = bool(ref_dt and ref_dt >= cutoff_14d)
            bucket = done_unshipped_14d if is_recent else done_unshipped_older
            for m in p.move_ids:
                if m.state != "done" or not m.product_id:
                    continue
                if m.location_id and m.location_id.id not in loc_ids:
                    continue
                q = self._move_qty_in_product_uom(m, use_done_qty=True)
                if q > 1e-6:
                    bucket[m.product_id.id] += q

        # 3. Unbooked Monta receipts (received in Monta, not yet validated in Odoo) (-)
        if "monta.inbound.event" in self.env:
            events = self.env["monta.inbound.event"].sudo().search([
                ("inbound_type", "=", "Inbound"),
                ("quarantaine", "=", False),
                ("quantity", ">", 0.0),
                ("state", "in", ("to_book", "draft_unforecasted", "needs_review", "error")),
            ])
            for ev in events:
                pick = ev.picking_id
                if pick:
                    if pick.state in ("done", "cancel"):
                        continue
                    if pick.company_id and pick.company_id.id != company.id:
                        continue
                    if pick.location_dest_id and pick.location_dest_id.id not in loc_ids:
                        continue
                prod = ev.product_id or primary_by_sku.get((ev.sku or "").strip())
                if not prod:
                    continue
                q = float(ev.quantity or 0.0)
                if q > 1e-6:
                    unbooked_in[prod.id] += q

        all_pids = (
            set(open_shipped_out.keys())
            | set(open_bun_out.keys())
            | set(done_unshipped_14d.keys())
            | set(done_unshipped_older.keys())
            | set(unbooked_in.keys())
        )
        explained = {}
        for pid in all_pids:
            o_ship = open_shipped_out.get(pid, 0.0)
            o_bun = open_bun_out.get(pid, 0.0)
            d_14 = done_unshipped_14d.get(pid, 0.0)
            d_old = done_unshipped_older.get(pid, 0.0)
            u_in = unbooked_in.get(pid, 0.0)
            net_explained = o_ship + o_bun - d_14 - u_in

            parts = []
            if o_ship > 1e-6:
                parts.append(f"Open shipped deliveries: +{o_ship:g}")
            if o_bun > 1e-6:
                parts.append(f"Open BUN/portal: +{o_bun:g}")
            if d_14 > 1e-6:
                parts.append(f"Done unshipped (<=14d): -{d_14:g}")
            if u_in > 1e-6:
                parts.append(f"Unbooked receipts: -{u_in:g}")
            if d_old > 1e-6:
                parts.append(f"Older done unshipped (>14d, not counted): -{d_old:g}")

            explained[pid] = {
                "explained_qty": net_explained,
                "open_shipped_out": o_ship,
                "open_bun_out": o_bun,
                "done_unshipped_14d": d_14,
                "done_unshipped_older": d_old,
                "unbooked_in": u_in,
                "detail": " | ".join(parts) if parts else False,
            }
        return explained

    @api.model
    def run_stock_diff_check(self):
        """
        Compare Monta stock per SKU with Odoo Location 224 (Monta/Stock) and
        store report rows in monta.stock.diff.
        Strictly report-only: NEVER writes stock.quant or creates inventory adjustments.
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        Log = self.env["monta.sale.log"].sudo()
        Product = self.env["product.product"].sudo()
        OutboundSvc = self.env["monta.outbound.import.service"].sudo()

        summary = {"checked": 0, "drifted": 0, "alerts": 0, "sku_issues": 0}
        if not cfg or not cfg.enabled:
            return summary

        company = cfg.bun_company_id or (cfg.allowed_company_ids[:1] or self.env.company)
        location = cfg.bun_location_id
        if not location:
            Log.log_event(
                name="Monta Stock Diff Check Skipped — Monta Stock Location Not Configured",
                payload={"company": company.display_name},
                level="info",
                category="stock_diff",
            )
            return summary

        client = MontaClient(self.env, company=company)
        monta_by_sku = self._fetch_monta_stock_breakdown(client)

        primary_by_sku, sku_issues = Product.build_primary_sku_directory(company)
        summary["sku_issues"] = len(sku_issues)
        if sku_issues:
            issue_msg = "\n".join(
                f"- SKU {iss['sku']}: {iss['reason']} (Product IDs: {iss['product_ids']})"
                for iss in sku_issues[:30]
            )
            Log.log_event(
                name=f"Monta Stock Diff — {len(sku_issues)} SKU Primary Issue(s)",
                payload={"issues": sku_issues},
                level="error",
                category="sku_matching",
            )
            cfg.notify_alert(
                subject=f"Monta SKU Primary Issues ({len(sku_issues)} SKUs)",
                body_text=issue_msg,
            )

        today = fields.Date.context_today(self)
        now = fields.Datetime.now()
        pct_thresh = float(cfg.stock_diff_pct_threshold or 5.0)
        eur_thresh = float(cfg.stock_diff_eur_threshold or 250.0)

        explained_by_pid = self._compute_explained_stock_by_product(
            company=company,
            location=location,
            primary_by_sku=primary_by_sku,
            now=now,
        )

        # Idempotency for same-day runs: replace today's snapshot for (company, location)
        old_today = self.sudo().search([
            ("date", "=", today),
            ("company_id", "=", company.id),
            ("location_id", "=", location.id),
        ])
        if old_today:
            old_today.unlink()

        all_skus = sorted(set(primary_by_sku.keys()) | set(monta_by_sku.keys()))
        issue_by_sku = {iss["sku"]: iss["reason"] for iss in sku_issues}
        rows_to_create = []
        alert_lines = []

        for sku in all_skus:
            prod = primary_by_sku.get(sku)
            m_info = monta_by_sku.get(sku)

            # Skip unmapped Monta SKUs that have 0 stock in Monta and no primary Odoo product
            if not prod and m_info and abs(m_info["monta_qty"]) < 1e-6 and sku not in issue_by_sku:
                continue

            odoo_qty = OutboundSvc._get_on_hand_at_location(prod, location) if prod else 0.0
            monta_qty = m_info["monta_qty"] if m_info else 0.0
            diff_qty = odoo_qty - monta_qty

            exp_info = explained_by_pid.get(prod.id, {}) if prod else {}
            explained_qty = float(exp_info.get("explained_qty", 0.0) or 0.0)
            explained_detail = exp_info.get("detail") or False
            unexplained_qty = diff_qty - explained_qty

            std_cost = float(prod.with_company(company).standard_price or 0.0) if prod else 0.0
            diff_eur = diff_qty * std_cost
            unexplained_eur = unexplained_qty * std_cost

            if abs(diff_qty) < 1e-6:
                diff_pct = 0.0
            elif abs(monta_qty) > 1e-6:
                diff_pct = round(abs(diff_qty) / abs(monta_qty) * 100.0, 2)
            else:
                diff_pct = 100.0

            if abs(unexplained_qty) < 1e-6:
                unexplained_pct = 0.0
            elif abs(monta_qty) > 1e-6:
                unexplained_pct = round(abs(unexplained_qty) / abs(monta_qty) * 100.0, 2)
            else:
                unexplained_pct = 100.0

            exceeds = (abs(unexplained_qty) >= 1e-6) and (
                unexplained_pct > pct_thresh or abs(unexplained_eur) > eur_thresh
            )
            note = issue_by_sku.get(sku) or (
                "Not returned by Monta /products" if not m_info else (
                    "No primary Odoo product matched" if not prod else False
                )
            )

            rows_to_create.append({
                "date": today,
                "checked_at": now,
                "company_id": company.id,
                "location_id": location.id,
                "sku": sku,
                "product_id": prod.id if prod else False,
                "odoo_qty": odoo_qty,
                "monta_qty": monta_qty,
                "monta_in_warehouse": m_info["in_warehouse"] if m_info else 0.0,
                "monta_reserved": m_info["reserved"] if m_info else 0.0,
                "monta_in_transit": m_info["in_transit"] if m_info else 0.0,
                "monta_quarantine": m_info["quarantine"] if m_info else 0.0,
                "monta_blocked": m_info["blocked"] if m_info else 0.0,
                "monta_breakdown": m_info["breakdown"] if m_info else "Not in Monta response",
                "diff_qty": diff_qty,
                "explained_qty": explained_qty,
                "explained_detail": explained_detail,
                "unexplained_diff_qty": unexplained_qty,
                "standard_cost": std_cost,
                "diff_eur": diff_eur,
                "diff_pct": diff_pct,
                "unexplained_diff_eur": unexplained_eur,
                "unexplained_diff_pct": unexplained_pct,
                "exceeds_threshold": exceeds,
                "note": note,
            })

            summary["checked"] += 1
            if abs(unexplained_qty) >= 1e-6:
                summary["drifted"] += 1
            if exceeds:
                summary["alerts"] += 1
                p_label = prod.display_name if prod else "Unmapped Product"
                alert_lines.append(
                    f"- [{sku}] {p_label}: Odoo={odoo_qty:g}, Monta={monta_qty:g}, "
                    f"RawDiff={diff_qty:+g}, Explained={explained_qty:+g}, "
                    f"Unexplained={unexplained_qty:+g} ({unexplained_pct:.1f}%), €={unexplained_eur:+.2f}"
                )

        if rows_to_create:
            self.sudo().create(rows_to_create)

        Log.log_event(
            name=(
                f"Monta Nightly Stock Diff — checked={summary['checked']} "
                f"drifted={summary['drifted']} alerts={summary['alerts']}"
            ),
            payload={**summary, "location": location.display_name, "date": str(today)},
            level="error" if summary["alerts"] > 0 else "info",
            category="stock_diff",
        )

        if alert_lines:
            body = (
                f"Monta vs Odoo ({location.display_name}) stock check on {today} found "
                f"{len(alert_lines)} SKU(s) with unexplained stock difference exceeding "
                f"{pct_thresh:g}% or €{eur_thresh:g}:\n\n"
                + "\n".join(alert_lines[:50])
            )
            cfg.notify_alert(
                subject=f"Monta Stock Drift Alert: {len(alert_lines)} SKU(s) Exceed Threshold",
                body_text=body,
            )

        return summary

    @api.model
    def _cron_run_nightly_stock_diff(self):
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled or not cfg.stock_diff_enable:
            return True
        if callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta Stock Diff] Skipping nightly check: shared HTTP 429 cooldown is active.")
            return True
        try:
            self.run_stock_diff_check()
        except Exception:
            _logger.exception("[Monta Stock Diff] Nightly stock diff check failed")
        return True

    @api.model
    def action_run_check_from_ui(self):
        summary = self.sudo().run_stock_diff_check()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Monta Stock Diff Check Complete"),
                "message": _(
                    "Checked: %(checked)d | Non-Zero Diff: %(drifted)d | Alerts (>Threshold): %(alerts)d | SKU Issues: %(sku_issues)d",
                    **summary,
                ),
                "type": "warning" if summary.get("alerts") else "success",
                "sticky": bool(summary.get("alerts")),
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

