# Monta NL ⇄ Odoo 18 Integration (`Monta-Odoo-Integration` v1.3.00)

Enterprise two-way connector between **Odoo 18** and **Monta WMS REST API v6** (`https://api-v6.monta.nl`).

---

## Core Capabilities

1. **Outbound B2C & Subscription Fulfillment:**
   - Pushes eligible outgoing deliveries (`stock.picking`) to Monta (`POST /order`) with kit/BoM explosion, European street splitting, PostNL/DHL pickup points, and next-day delivery options.
   - **Deferred Validation (`Change 2`):** Outgoing deliveries and `PNLMD/OUT` subscription renewals stay open when pushed and are validated with Monta's actual shipped quantities and `Shipped` timestamp once Monta confirms shipment.
2. **Bundles (`BUN`) & Monta-Originated Outbound Import (`Ticket #7414` & `Change 1`):**
   - Runs every 30 minutes alongside `cron_monta_sync_status` (or manually via **Monta → Configuration → Run BUN Import Now**).
   - Fetches shipped `BUN*` orders (and optional Monta Portal orders) shipped on or after **`2026-12-01 00:00:00`** (November is excluded).
   - Creates one confirmed `sale.order` per `BUN` order (`client_order_ref = BUN…`), prices coffee lines via the configured Bundles Pricelist, adds `1 × VERVOER`, forces coffee & transport taxes, leaves the order at `"To Invoice"` for monthly consolidated invoicing, validates the delivery from `Monta/Stock` backdated to Monta's `Shipped` date, and **never pushes imported orders back to Monta**.
   - Alternatively supports standalone `stock.picking` booking linked to an open monthly Bundles Sale Order (`bun_booking_mode = 'picking_to_monthly_so'`) without double-delivering.
3. **Automated Inbound Receipts (`Change 3`):**
   - Pulls `GET /inbounds?sinceid=<id>`, matches `InboundForecastReference` (= PO number) + primary SKU to open `Monta/IN` receipts, validates with Monta's received quantity & receipt date, creates backorders on short deliveries, flags over-deliveries for Purchasing, and creates **draft** receipts for unforecasted deliveries.
   - Restricts manual edits/validation on `Monta/IN` receipts to users in **Monta: Allow Manual Monta/IN Receipt Edit & Validation** and provides **Monta → Stale Monta/IN (>14d)**.
4. **Retries & Overdue Views (`Change 4`):**
   - Exponential back-off retry queue (**Monta → Failed Calls & Retries**) and **Monta → Shipped, Open >24h** view.
5. **Primary SKU Enforcement (`Change 5`) & Nightly Report-Only Stock Drift Check (`Change 6`):**
   - `monta_primary` boolean on `product.product` guarantees at most one active primary variant per Monta SKU.
   - Nightly cron (**Monta → Stock Drift Check**, `monta.stock.diff`) compares Odoo Location `224` against Monta's stock breakdown and alerts Supply Chain & Finance when any SKU drifts by `> 5%` or `> €250` — **never auto-adjusting stock**.

---

## Live Settings Checklist (Fill After Upgrade)

Open **Monta → Configuration** (all database-specific IDs are stored in settings, never hardcoded):

| Setting Field | Live Value (Moyee Coffee) | Notes |
| :--- | :--- | :--- |
| **BUN Target Company** (`bun_company_id`) | **Moyee Coffee** (`id = 1`) | Target company for BUN orders & stock checks |
| **Bundles Partner** (`bun_partner_id`) | **Bundles Nederland B.V.** (`id = 2780`) | Customer on imported BUN orders |
| **Bundles Pricelist** (`bun_pricelist_id`) | **Pricelist `id = 364`** | Sets coffee line prices & disambiguates duplicate SKUs |
| **Bundles Payment Term** (`bun_payment_term_id`) | **30 Days** payment term (Company 1) | Lookup in `account.payment.term` |
| **Transport Product** (`bun_transport_product_id`) | **VERVOER** (`id = 3326`, €7.70, Company 1) | On staging: create a Company 1 service product at €7.70 first |
| **Coffee Line Tax** (`bun_coffee_tax_id`) | **9% ST excl.** (`id = 757`) | Forced on coffee order lines |
| **Transport Line Tax** (`bun_transport_tax_id`) | **9% ST S excl.** (`id = 758`) | Forced on the `1 × VERVOER` line |
| **Monta Stock Location** (`bun_location_id`) | **Monta/Stock** (`id = 224`) | Source location for BUN/portal deliveries & stock diff |
| **BUN Warehouse** (`bun_warehouse_id`) | **Warehouse `id = 40`** (`HQ`, `HQ/OUT/...`) | Optional warehouse for BUN Sale Orders |
| **BUNOrder Prefix** (`bun_prefix`) | `BUN` | Default `BUN` |
| **BUN Import Start Date** (`bun_start_date`) | `2026-12-01 00:00:00` | Backfills December only; November is already booked |
| **Enable Bundles (BUN) Import** (`bun_import_enable`) | `True` (turn on after filling fields above) | If any required field is empty, import safely skips & logs |
| **Alert Users / Alert Emails** | Supply Chain & Finance users/emails | Receives >5% / >€250 drift, unforecasted inbound & SKU alerts |

---

## Running Unit Tests (Staging / Local CLI)

```bash
odoo-bin -c /etc/odoo.conf -d <staging_db> -u Monta-Odoo-Integration --test-tags=monta_stock_drift --stop-after-init
```
