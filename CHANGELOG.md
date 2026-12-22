# Changelog — Monta-Odoo Integration

## [1.3.00] - 2026-12-23

### Added
- **Bundles (`BUN`) & Monta-Originated Outbound Order Import (Ticket #7414 & Stock-Drift Change 1):**
  - Pulls shipped `BUN*` orders (and optional Monta Portal orders) from Monta REST API v6 (`GET /order/updated_since/{updatedSince}?status=NonDeleted&shippedStatusOnly=true` + paginated `GET /order`) starting on or after `2026-12-01 00:00:00` (November is excluded).
  - Determines exact shipped SKU quantities via `GET /order/{webshoporderid}/colli` (`ShippedBoxesOnPallets` + `ShippedBoxesNotOnPallets`) with fallback to non-backorder `Order.Lines`.
  - Supports both **One Sale Order per BUN Order** (default: creates confirmed `sale.order` with Bundles partner, Pricelist, 30-day payment term, forced coffee & transport taxes, `1 × VERVOER` line, no invoice created, and validated delivery out of `Monta/Stock` dated to Monta's `Shipped` timestamp) and **Delivery Picking Only (+ Optional Link to Monthly Bundles SO without double-delivering)**.
  - Strict push-back prevention (`monta_bun_import = True` blocks `_is_monta_push_eligible`, `_monta_create`, `_action_send_to_monta`, `DELETE /order` on cancel, and `cron_monta_sync_status`).
  - Manual **"Run BUN Import Now"** button and server action, per-order savepoints, raw payload logging on first run, and open-delivery fallback on unknown SKUs or insufficient stock in Location `224`.
- **Primary SKU Matching (`monta_primary`, Change 5):**
  - Added `monta_primary` boolean + ORM uniqueness constraint on `product.product` so at most one active product per Monta SKU owns physical stock and inbound receipts, plus 1-click **"Auto-Mark 1-to-1 SKUs as Primary"** helper and duplicate/missing-primary alerts.
- **Automated Monta Inbound Receipts (`GET /inbounds?sinceid=`, Change 3):**
  - Idempotently books supplier receipts (`monta.inbound.event`), creates backorders on short deliveries, flags over-deliveries for Purchasing, and creates draft receipts + alerts for unforecasted deliveries.
  - Added `Monta: Allow Manual Monta/IN Receipt Edit & Validation` group restriction, UI warning banner, and **`Monta → Stale Monta/IN (>14d)`** report.
- **Failed Confirmation Retries & Overdue Shipped View (Change 4):**
  - Added `monta.confirmation.retry` with exponential back-off (`15m → 30m → 1h → 2h → 4h → 8h`) and **`Monta → Shipped, Open >24h`** list view.
- **Nightly Report-Only Stock Drift Check (`monta.stock.diff`, Change 6):**
  - Compares Location `224` on-hand stock against Monta's `/products` stock breakdown (`InWarehouse`, `Reserved`, `InTransit`, `Quarantine`, `Blocked`), storing daily `monta.stock.diff` records and alerting Supply Chain & Finance when drift exceeds `5%` or `€250` — without ever auto-adjusting `stock.quant`.

### Changed
- **Deferred Delivery Validation on Push (Change 2):**
  - Outgoing deliveries pushed to Monta (including `PNLMD/OUT` subscription renewals from Location `224`) remain open at push time (`validate_only_on_monta_shipped = True`) and validate with Monta's actual shipped quantities and shipped date once Monta confirms `Shipped`.
  - Enforced `subscription_state == '3_progress'`, valid Mollie mandate check, and cancelled-picking duplicate protection across both `account.move._post()` and `_cron_monta_subscription_delivery_sync()`.

