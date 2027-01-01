# Monta NL ⇄ Odoo 18 Integration (`Monta-Odoo-Integration` v1.4.00)

Enterprise two-way connector between **Odoo 18** and **Monta WMS REST API v6** (`https://api-v6.monta.nl`).

For a non-technical rollout checklist (switch order, checks, and rollback), see [RELEASE_NOTES_1.4.00.md](RELEASE_NOTES_1.4.00.md).

---

## Core Capabilities

1. **Outbound B2C & Subscription Fulfillment:**
   - Pushes eligible outgoing deliveries (`stock.picking`) to Monta (`POST /order`) with kit/BoM explosion, European street splitting, UoM conversion & whole-quantity checks, delivery speed and packaging options, and home/business delivery notices (pickup points removed).
   - **Fixed Renewal Order Numbers & Post-Commit Push (`use_fixed_renewal_order_id`):** Uses period-based renewal IDs (`<order>-<YYYYMMDD>`), commits Odoo before calling Monta, and recovers pending pushes safely.
   - **Deferred Validation (`validate_only_on_monta_shipped`):** Keeps all Monta-pushed deliveries open until Monta confirms shipment, then validates using Monta's actual shipped quantities and shipped timestamp.
   - **Paid Renewals Only (`require_accepted_payment`):** Sends coffee on automatic renewals only after an accepted Mollie charge (or when `monta_ship_without_mollie` is checked), with **Monta → Invoice Without Coffee**, **Monta → No Valid Mandate**, and a manual **"Send coffee"** button.
2. **Fair Parcel Status Sync, Smart Errors & Returned Parcels:**
   - Fair queue (`monta_last_status_check`), Dutch & English carrier status groups (`monta_status_group`), and safe Monta cancellation with retries.
   - Optional internal Helpdesk tickets for permanent push failures, pending-too-long deliveries, and newly returned parcels — never emailing customers.
   - Preserves product lot tracking (never overwrites `tracking` to `'none'`), pauses tracked deliveries/receipts on **Monta → Waiting for lot number**, and detects Monta-modified orders on **Monta → Changed in Monta**.
3. **Bundles (`BUN`) & Monta-Originated Outbound Import (`bun_import_enable` / `portal_import_enable`):**
   - Runs in its own hourly scheduled job (plus **Dry Run BUN Import** preview and **Run BUN Import Now**).
   - Imports shipped `BUN*` orders starting on or after `2026-12-01 00:00:00` Europe/Amsterdam (`2026-11-30 23:00:00` UTC), never pushing them back to Monta, with resumable paging and a **Monta → Failed BUN / Portal Imports** queue.
4. **Automated Inbound Receipts (`inbound_receipt_sync_enable`):**
   - Runs hourly, pulls `GET /inbounds?sinceid=<id>`, skips rows with `Created` before `inbound_start_date`, matches open `Monta/IN` receipts, creates backorders on short deliveries, flags over-deliveries, and creates draft receipts for unforecasted deliveries.
   - Optional manual edit guard (`inbound_restrict_manual_edit`) restricted to the **Monta: Allow Manual Monta/IN Receipt Edit & Validation** group, plus **Monta → Stale Monta/IN (>14d)**.
5. **Primary SKU Enforcement & Nightly Report-Only Stock Drift Check (`stock_diff_enable`):**
   - `monta_primary` boolean on `product.product` guarantees at most one active primary variant per Monta SKU.
   - Nightly job (**Monta → Stock Drift Check**, `monta.stock.diff`) compares Odoo `Monta/Stock` against Monta `/products`, separates explained vs unexplained differences, and alerts internal Supply Chain & Finance recipients when unexplained drift exceeds `5%` or `€250` — **never writing to `stock.quant`**.

---

## Settings (`Monta → Configuration`)

All new rollout switches default to **OFF (`False`)** on upgrade.

### Feature Switches

| Field (`monta.config`) | UI Label | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `enabled` | Global Sync Enabled | `True` | Master switch for all Monta push/sync jobs |
| `is_staging_mode` | Staging / Test Mode | `False` | Prefixes `Test ` to WebshopOrderId sent to Monta |
| `enable_route_filter` | Enable Route Filter | `False` | Push only orders matching `monta_route_ids` (skips subscriptions when `route_filter_skip_subscriptions=True`) |
| `home_delivery_only` | Home & Business Delivery Only | `False` | Shows home-delivery checkout notice, warns on pickup-point words, cleans open carts, enables "Change to home delivery" wizard |
| `use_improved_address_split` | Improved Address Split & Pre-Push Validation | `False` | Uses Odoo address fields & improved European parser; blocks missing street/postcode/city; omits fake placeholders |
| `convert_uom_and_check_whole_qty` | Convert Unit of Measure & Block Non-Whole Quantities | `False` | Converts line/BoM quantities to product UoM and stops non-whole quantities before pushing |
| `use_fixed_renewal_order_id` | Fixed Renewal Order Number & Post-Commit Push | `False` | Uses `<order>-<YYYYMMDD>` renewal IDs and sends to Monta only after Odoo commits |
| `enable_error_classification_and_tickets` | Smart Push Errors & Support Tickets | `False` | Stops retrying permanent push errors and creates internal Helpdesk tickets (no customer email) |
| `enable_returned_parcel_tickets` | Create Support Tickets for Returned Parcels | `False` | Creates one internal Helpdesk ticket when a parcel sent on/after `returned_parcel_tickets_since` becomes `returned` |
| `validate_only_on_monta_shipped` | Validate Deliveries Only on Monta Shipped Confirmation | `False` | Keeps all pushed deliveries open until Monta confirms shipment, then validates with shipped qty & date |
| `require_accepted_payment` | Require Accepted Payment for Renewals | `False` | Creates renewal deliveries only inside the recurring run with accepted Mollie payment (or `monta_ship_without_mollie`) |
| `inbound_enable` | Enable Inbound Forecast | `False` | Sends PO inbound forecasts to Monta |
| `inbound_receipt_sync_enable` | Enable Monta Inbound Receipt Pull (`/inbounds`) | `False` | Pulls received goods from Monta `/inbounds` and books open `Monta/IN` receipts |
| `inbound_restrict_manual_edit` | Restrict Manual Monta/IN Edits & Validation | `False` | Requires override group for manual `Monta/IN` edits/validation (only active while `inbound_receipt_sync_enable` is ON) |
| `bun_import_enable` | Enable Bundles (BUN) Import | `False` | Imports shipped `BUN*` orders into Odoo without pushing back to Monta |
| `portal_import_enable` | Import Other Monta-Originated Orders | `False` | Imports shipped Monta Portal orders with no matching Odoo order |
| `stock_diff_enable` | Enable Nightly Stock Drift Check (Report Only) | `False` | Enables the nightly report-only Monta vs Odoo stock comparison |
| `sku_require_explicit_primary` | Require Explicit Primary Flag on All SKUs | `False` | Requires `monta_primary=True` on every SKU (duplicates always require it) |
| `enable_next_day_delivery` | Enable Next Day Delivery | `True` | Shows Next Day Delivery option at checkout (optional `next_day_allowed_partner_ids`) |

### Key Configuration Fields & Live Checklist

| Field (`monta.config`) | Live Value (Moyee Coffee) / Default | Notes |
| :--- | :--- | :--- |
| `support_ticket_team_ref` | Internal Helpdesk Team | Fill before turning on error or return tickets; warns if first stage has an email template |
| `pending_ticket_after_hours` | `4` | Hours before pending deliveries create/update the shared pending ticket |
| `alert_user_ids` / `alert_emails` | Internal Supply Chain & Finance users/emails | Receives To-Do activities & internal alert emails (never customer/portal users) |
| `unshipped_alert_since` | Auto-filled on first use | Baseline for daily "Sent, not shipped (>2 business days)" alert |
| `require_accepted_payment_since` | Auto-filled when switched ON | Invoices before this date stay off "Invoice Without Coffee" |
| `returned_parcel_tickets_since` | Auto-filled when switched ON | Earlier already-returned parcels go on the list without a ticket |
| `inbound_start_date` | Empty (auto-filled when switched ON) | `/inbounds` rows with `Created` before this date only advance `inbound_last_id` and do not create events or draft receipts |
| `inbound_picking_type_id` / `inbound_last_id` | `Monta/IN` picking type / cursor (`0`) | Incoming picking type and last processed Monta inbound ID |
| `bun_company_id` | **Moyee Coffee** (`id = 1`) | Target company for BUN orders, inbound receipts & stock checks |
| `bun_partner_id` | **Bundles Nederland B.V.** (`id = 2780`) | Customer on imported BUN orders |
| `bun_pricelist_id` | **Pricelist `id = 364`** | Coffee line pricing & duplicate SKU disambiguation |
| `bun_payment_term_id` | **30 Days** (Company 1) | Applied to BUN Sale Orders |
| `bun_transport_product_id` | **VERVOER** (`id = 3326`, €7.70) | Added as `1 × VERVOER` on every BUN order |
| `bun_coffee_tax_id` / `bun_transport_tax_id` | `9% ST excl.` (`757`) / `9% ST S excl.` (`758`) | Forced taxes on BUN coffee and transport lines |
| `bun_location_id` | **Monta/Stock** (`id = 224`) | Internal Monta stock location for BUN/portal deliveries, inbounds & stock drift |
| `bun_warehouse_id` / `bun_picking_type_id` | Warehouse `id = 40` (`HQ`) / optional | Warehouse & outgoing picking type for BUN/portal orders |
| `bun_prefix` / `bun_booking_mode` | `BUN` / `sale_order_per_bun` | Order prefix and booking mode (`sale_order_per_bun` or `picking_to_monthly_so`) |
| `bun_start_date` | `2026-11-30 23:00:00` (UTC) | Equals `2026-12-01 00:00:00` Europe/Amsterdam (November excluded) |
| `bun_auto_validate_delivery` | `True` | Validates BUN deliveries automatically when stock is available |
| `stock_diff_pct_threshold` / `stock_diff_eur_threshold` | `5.0` (%) / `250.0` (€) | Alert thresholds on unexplained stock drift |

> **Important:** If the separate `monta_stock_sync` module is installed, keep `stock_sync_enabled` **OFF** whenever delivery/receipt booking is active. A red warning banner appears at the top of **Monta → Configuration** if both are ON.

---

## Scheduled Jobs (`Settings → Technical → Automation → Scheduled Actions`)

All background jobs share a single HTTP 429 cooldown (`ir.config_parameter` key `monta.rate_limit_until`) and use row locks so a slow or failing job never blocks another job.

| Scheduled Job | Model & Method | Interval | Default Active | Controlled By / Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **Monta: Process Pending Post-Commit Deliveries** (`ir_cron_monta_process_pending_pushes`) | `stock.picking._cron_monta_process_pending_pushes()` | Every 5 min | Active | Sends `monta_push_state='pending'` deliveries (up to 50/run), runs due cancel retries, and checks pending-too-long ticket threshold |
| **Monta: Confirmation Retries (every 15 min)** (`ir_cron_monta_confirmation_retries`) | `monta.confirmation.retry._cron_process_due_retries()` | Every 15 min | Active | Retries failed push, shipment confirmation, receipt confirmation, and Monta cancel calls with backoff |
| **Monta: Bundles & Portal Outbound Import (hourly)** (`ir_cron_monta_outbound_import`) | `monta.outbound.import.service._cron_run_outbound_import()` | Every 60 min | Active | No-op while `bun_import_enable` and `portal_import_enable` are OFF |
| **Monta: Inbound Receipt Pull (/inbounds, hourly)** (`ir_cron_monta_inbound_receipt_sync`) | `monta.inbound.receipt.service._cron_run_inbound_receipt_sync()` | Every 60 min | Active | No-op while `inbound_receipt_sync_enable` is OFF |
| **Monta: Daily Alert — Sent Not Shipped (>2 Business Days)** (`ir_cron_monta_alert_unshipped_2d`) | `stock.picking._cron_monta_alert_unshipped_2d()` | Daily | Active | Creates/updates one internal Odoo To-Do activity per alert user when deliveries stay unshipped >2 business days |
| **Monta: Nightly Stock Drift Check (Report Only)** (`ir_cron_monta_nightly_stock_diff`) | `monta.stock.diff._cron_run_nightly_stock_diff()` | Daily | Active | No-op while `stock_diff_enable` is OFF; strictly report-only (never touches `stock.quant`) |
| **Monta: Subscription Renewal Delivery Sync (Disabled)** (`ir_cron_monta_subscription_delivery_sync`) | `sale.order._cron_monta_subscription_delivery_sync()` | Every 1 hour | **Inactive** | Kept disabled for upgrade compatibility; renewal deliveries run from `account.move._post()` |
| **Parcel Status Sync** *(existing database crons)* | `sale.order.cron_monta_sync_status()` / `stock.picking.cron_monta_sync_status()` | Existing schedule (e.g. 30 min) | Existing | Syncs up to 200 oldest-checked orders/pickings per run, classifies Dutch & English statuses, and closes open shipped deliveries |

---

## Running Unit Tests

```bash
# Real Odoo 18 test suites (on staging / Odoo server)
odoo-bin -c /etc/odoo.conf -d <staging_db> -u Monta-Odoo-Integration --test-tags=monta_step1,monta_step2,monta_step3,monta_step4,monta_step5,monta_step6,monta_step7,monta_step8,monta_step9,monta_step10,monta_step11,monta_stock_drift --stop-after-init

# Local standalone Python unit tests (without Odoo)
python3 -m unittest discover -s tests -p "test_step*.py"
```
