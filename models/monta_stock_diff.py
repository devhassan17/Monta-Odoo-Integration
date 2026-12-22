# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models, _

from ..services.monta_client import MontaClient

_logger = logging.getLogger(__name__)

_MAX_PRODUCT_PAGES = 500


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
    standard_cost = fields.Float(string="Standard Cost (€)")
    diff_eur = fields.Monetary(
        string="Difference (€)",
        currency_field="currency_id",
        help="(Odoo Qty - Monta Qty) × Product Standard Cost.",
    )
    diff_pct = fields.Float(string="Difference (%)")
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
            wh = self.env["stock.warehouse"].sudo().search([("company_id", "=", company.id)], limit=1)
            location = wh.lot_stock_id if wh else self.env["stock.location"]
        if not location:
            Log.log_event(
                name="Monta Stock Diff Check Skipped — Missing Monta Stock Location",
                payload={"company": company.display_name},
                level="error",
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

            std_cost = float(prod.with_company(company).standard_price or 0.0) if prod else 0.0
            diff_eur = diff_qty * std_cost

            if abs(diff_qty) < 1e-6:
                diff_pct = 0.0
            elif abs(monta_qty) > 1e-6:
                diff_pct = round(abs(diff_qty) / abs(monta_qty) * 100.0, 2)
            else:
                diff_pct = 100.0

            exceeds = (abs(diff_qty) >= 1e-6) and (diff_pct > pct_thresh or abs(diff_eur) > eur_thresh)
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
                "standard_cost": std_cost,
                "diff_eur": diff_eur,
                "diff_pct": diff_pct,
                "exceeds_threshold": exceeds,
                "note": note,
            })

            summary["checked"] += 1
            if abs(diff_qty) >= 1e-6:
                summary["drifted"] += 1
            if exceeds:
                summary["alerts"] += 1
                p_label = prod.display_name if prod else "Unmapped Product"
                alert_lines.append(
                    f"- [{sku}] {p_label}: Odoo={odoo_qty:g}, Monta={monta_qty:g}, "
                    f"Diff={diff_qty:+g} ({diff_pct:.1f}%), €={diff_eur:+.2f}"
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
                f"{len(alert_lines)} SKU(s) off by more than {pct_thresh:g}% or €{eur_thresh:g}:\n\n"
                + "\n".join(alert_lines[:50])
            )
            cfg.notify_alert(
                subject=f"Monta Stock Drift Alert: {len(alert_lines)} SKU(s) Exceed Threshold",
                body_text=body,
            )

        return summary

    @api.model
    def _cron_run_nightly_stock_diff(self):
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

