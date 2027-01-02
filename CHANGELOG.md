# Changelog — Monta-Odoo Integration

## [1.4.01] - 2027-01-03

### Added
- **Block Removed Free Products in Renewal Deliveries (`x_moyee_is_removed`):**
  - `_monta_create_subscription_delivery()` checks whether `x_moyee_is_removed` exists on `sale.order.line` (module remains compatible when absent) and skips free (`price_total == 0`, currency-rounded) invoice lines whose linked sale lines are all removed, as well as removed sale lines when creating from a sale order without an invoice.
  - Paid removed invoice lines (`price_total > 0`) are still shipped with one deduplicated internal note: `"Removed product was paid on this invoice and is shipped: <SKU> x <qty>."`
  - Non-removed, non-reward free invoice lines (`price_total == 0`, including 100% discount) are shipped with one deduplicated internal note: `"Free product in renewal: <SKU> x <qty>. Please check."`
  - When all lines are removed and no delivery is created, posts one internal note and skips duplicate notes on subsequent cron runs / retries via `account.move.monta_renewal_note_keys`.
- **Last Pre-Send Check for Renewal Deliveries:**
  - Added `_monta_check_renewal_against_invoice()` and `_monta_handle_renewal_invoice_mismatch()` in `stock.picking` (called before queuing and before `POST /order`) for outgoing non-extra renewal deliveries (skipping extra deliveries, returns, normal orders, and logging a warning without blocking when no invoice is found).
  - Blocks sending (normal error status, actionable SKU / delivery qty / invoice qty instructions, no automatic retry, deduplicated chatter note via `monta_renewal_check_note_key`, and one internal support ticket on repeated unfixed pushes) when a move belongs to a removed free/unpaid sale line or delivery quantities exceed the renewal invoice (compared in product UoM across all invoice lines including multi-SO invoices; negative and free removed invoice lines count as 0; kits collapsed pre-split; microlots matched by `sale_line_id` first, then by SKU).
  - Manual push works cleanly after an employee corrects the quantity or removes the move.

### Fixed
- Repaired staging tests `test_32` (set quantity to 0 instead of unlinking confirmed sale order line) and `test_40` (verify `flush_all` precedes lock SQL per call while accounting for `cr.savepoint()` flushes).

---

## [1.4.00] - 2027-01-01

### Added
- **Fair Parcel Status Queue & Dutch Carrier Statuses (Step 1 / Issue 3):**
  - Added indexed `monta_last_status_check` and `monta_status_group` (`returned`, `pickup_ready`, `delivered`, `in_transit`, `announced`, `backorder`, `blocked`, `error`, `cancelled`, `processing`) on `sale.order` and `stock.picking`.
  - Checks never-checked records first, then oldest-checked records, keeping open deliveries and `blocked`/`error` orders in rotation; throttles records older than 60 days to once per day and stops after 180 days.
  - Added Dutch PostNL/carrier status classification and an admin-only **"Clean Up Parcel Statuses (50)"** button / server action.
- **Fixed Renewal Order Numbers & Post-Commit Push (Step 2 / Issue 2):**
  - Added switch `use_fixed_renewal_order_id` (default **OFF**): assigns deterministic period-based renewal IDs (`<order>-<YYYYMMDD>`), commits Odoo transactions before calling Monta `POST /order`, recovers pending pushes via a 5-minute cron, checks Monta via `GET` before retrying after timeouts, and supports manual extra deliveries (`-EXTRA<n>`).
- **Deferred Delivery Validation, Safe Cancel & 2-Business-Day Unshipped Alert (Step 3 / Issue 4):**
  - Made `validate_only_on_monta_shipped` (default **OFF**) control all deliveries including renewals.
  - Updated `action_cancel` to check Monta's response before cancelling in Odoo, retry temporary / `not_yet_verified` (code 42) refusals, and alert internal users on refusals or timeouts.
  - Added **Monta → Not Shipped (>2 Days)** list view and daily internal To-Do alert (`ir_cron_monta_alert_unshipped_2d`).
- **Require Accepted Payment for Renewals (Step 4 / Issue 1):**
  - Added switch `require_accepted_payment` (default **OFF**), `monta_ship_without_mollie` on `sale.order`, **Monta → Invoice Without Coffee**, **Monta → No Valid Mandate**, and a **"Send coffee"** button on posted subscription invoices.
  - Marks recurring invoice cron runs with `monta_renewal_run=True` and requires accepted Mollie payment (or checkout payment proof on the first invoice) before creating a delivery when switched ON.
- **Error Classification, Safe Support Tickets & Log Privacy (Step 5 / Issue 6):**
  - Added switch `enable_error_classification_and_tickets` (default **OFF**) and `support_ticket_team_ref` on `monta.config`.
  - Separates temporary errors (retry with backoff and `GET`-before-retry after timeouts) from permanent errors (stop retrying immediately and create one internal Helpdesk ticket without customer partner/email/followers).
  - Removed raw request payloads containing customer personal data from order/delivery chatter and standard server logs.
- **Returned Parcels Tracking & Tickets (Step 6 / Issue 7):**
  - Added switch `enable_returned_parcel_tickets` (default **OFF**), `returned_parcel_tickets_since`, **Monta → Returned Parcels** view with **"Handled"** tracking and **"Mark Old Returns as Handled"** bulk action, and internal support ticket creation for newly returned parcels without altering stock or issuing refunds.
- **Improved Address Splitting & Pre-Push Validation (Step 7 / Issue 8):**
  - Added switch `use_improved_address_split` (default **OFF**): uses Odoo structured street fields when filled, parses European street/house number/addition formats, stops orders missing street/postcode/city before calling Monta, omits empty phone/email instead of fake placeholders, and warns internally when a house number is missing.
- **Home Delivery Only & Pickup Point Removal (Step 8 / Issue 9):**
  - Removed checkout pickup point selection UI and routes (`get_pickup_points`, `select_pickup_point`) while preserving delivery speed and packaging options.
  - Added switch `home_delivery_only` (default **OFF**) showing the home/business delivery notice (EN/NL/DE), non-blocking pickup-word warnings at checkout, cart cleanup, **Monta → Pickup Subscriptions**, and the **"Change to home delivery"** wizard.
- **Lot Tracking Preservation & Delivery Log Text Fixes (Step 9 / Issues 11 & 13):**
  - Removed `_monta_ensure_untracked_products()` so the module never turns off `tracking` on products.
  - Added **Monta → Waiting for lot number** and **Monta → Products: check lot tracking** read-only audit view, preserving received/shipped quantities until a user assigns lots and clicks Validate.
  - Fixed chatter notes to say `"Subscription delivery"` only for renewals and `"Delivery"` for regular orders.
- **Weight / UoM Protection & Monta Order Change Detection (Step 10 / Issue 10):**
  - Added switch `convert_uom_and_check_whole_qty` (default **OFF**) to convert order/delivery/BoM quantities into each product's own unit of measure and block non-whole quantities before pushing.
  - Added **Monta → Changed in Monta** list and **"Use Monta's products"** wizard to reconcile deliveries modified in Monta, plus automatic push blocking on Monta-created backorders.
  - Fixed `expand_to_leaf_components()` sibling-branch tracking so shared components in kits/BoMs are not dropped.
- **Hardened Bundles Import, Inbound Start Date, Separate Jobs & Conflict Warning (Step 11 & Step 12 / Issues 5 & 12):**
  - Added read-only **"Dry Run BUN Import"** wizard, resumable multi-page BUN import rounds, **Monta → Failed BUN / Portal Imports** queue, and strict `/colli` error handling.
  - Added `inbound_start_date` on `monta.config` (auto-filled with the current time when `inbound_receipt_sync_enable` is turned ON while empty); `/inbounds` rows with `Created` before this date only advance `inbound_last_id` and are counted as `"before start date"`.
  - Added `to_book` inbound event state for crash-safe receipt recovery, merged backorder wizard context safely on short receipts, switched delivery row locks to `FOR NO KEY UPDATE SKIP LOCKED` so retry rows referencing `stock.picking` can be saved while locked, and flushed ORM state before row-lock `try` blocks so serialization errors propagate to Odoo for normal transaction retry instead of being misread as lock contention.
  - Split confirmation retries (15m), BUN/Portal import (60m), and inbound receipt sync (60m) into separate scheduled jobs with a shared HTTP 429 cooldown (`monta.rate_limit_until` in `ir.config_parameter`), bounded retry loops on non-updating failures, and queued `+5m` retries when push locks are busy.
  - Hardened order changes after sending (`validate_only_on_monta_shipped` ON): positive extra quantities / new products go into a separate `<order>-PICK<id>` delivery without merging into sent/pending deliveries (relying cleanly on Odoo's `picking.action_confirm()` so timeouts at confirmation never double-POST), while reduced/removed lines keep Odoo's standard behavior (no return picking), post an internal note + alert (`"Monta still has the old quantity"`), and deduct Monta's actual shipped quantities (`/colli` with fallback to `monta_sent_lines_json`).
  - Converted Monta quantities (in product UoM) to `move.product_uom` in shipment confirmation, inbound receipts, and **Use Monta's products**, comparing shortages in the product unit.
  - Hardened missing-SKU handling so confirming an order (`action_confirm`) is never blocked in any switch mode; skipped `"service"` product order lines (discounts, gift cards, delivery) in `sale.order._prepare_monta_lines()` so discount lines with or without SKU never block confirmation or sending while free physical product rewards (price 0, including `is_reward_line`) are still sent; extended post-timeout cancel verification (`outbound_cancel_verify`) to work when `use_fixed_renewal_order_id` is OFF; restricted `monta.config` API `username`/`password` to `base.group_system`; posted internal chatter notes on sales orders, invoices, and deliveries with `sudo()` (preserving the calling user as author and isolated in a savepoint) so restricted users such as "own documents only" salespeople never hit `AccessError` or roll back a completed Monta send; restricted **No Valid Mandate** and **Pickup Subscriptions** menus to sales groups (`-base.group_user,...` so upgrades remove `base.group_user`); fixed Dutch-language surcharge product creation using `uom.product_uom_unit` with savepoints in checkout routes.
  - Added red conflict warning banner in `monta.config` when `stock_sync_enabled` (from `monta_stock_sync`) and delivery/receipt booking switches are both ON, plus explained vs unexplained stock drift columns on `monta.stock.diff`.
  - Added `.gitignore` and removed unused helper scripts, `.DS_Store`, and `__pycache__` files from Git.

---

## [1.3.00] - 2026-12-23

### Added
- **Bundles (`BUN`) & Monta-Originated Outbound Order Import (Ticket #7414 & Stock-Drift Change 1):**
  - Pulls shipped `BUN*` orders (and optional Monta Portal orders) from Monta REST API v6 (`GET /order/updated_since/{updatedSince}?status=NonDeleted&shippedStatusOnly=true` + paginated `GET /order`) starting on or after `2026-12-01 00:00:00` Europe/Amsterdam (`2026-11-30 23:00:00` UTC; November is excluded).
  - Determines exact shipped SKU quantities via `GET /order/{webshoporderid}/colli` (`ShippedBoxesOnPallets` + `ShippedBoxesNotOnPallets`) with fallback to non-backorder `Order.Lines` only when `/colli` returns 200 empty or 404.
  - Supports both **One Sale Order per BUN Order** (default: creates confirmed `sale.order` with Bundles partner, Pricelist, 30-day payment term, forced coffee & transport taxes, `1 × VERVOER` line, no invoice created, and validated delivery out of `Monta/Stock` dated to Monta's `Shipped` timestamp) and **Delivery Picking Only (+ Optional Link to Monthly Bundles SO without double-delivering)**.
  - Strict push-back prevention (`monta_bun_import = True` blocks `_is_monta_push_eligible`, `_monta_create`, `_action_send_to_monta`, `DELETE /order` on cancel, and `cron_monta_sync_status`).
  - Manual **"Run BUN Import Now"** button and server action, per-order savepoints, raw payload logging on first run, and open-delivery fallback on unknown SKUs or insufficient stock in Location `224`.
- **Primary SKU Matching (`monta_primary`, Change 5):**
  - Added `monta_primary` boolean + ORM uniqueness constraint on `product.product` so at most one active product per Monta SKU owns physical stock and inbound receipts, plus 1-click **"Auto-Mark 1-to-1 SKUs as Primary"** helper and duplicate/missing-primary alerts.
- **Automated Monta Inbound Receipts (`GET /inbounds?sinceid=`, Change 3):**
  - Idempotently books supplier receipts (`monta.inbound.event`), creates backorders on short deliveries, flags over-deliveries for Purchasing, and creates draft receipts + alerts for unforecasted deliveries. Disabled by default (`inbound_receipt_sync_enable = False`).
  - Added `Monta: Allow Manual Monta/IN Receipt Edit & Validation` group restriction (`inbound_restrict_manual_edit = False` by default), UI warning banner, and **`Monta → Stale Monta/IN (>14d)`** report.
- **Failed Confirmation Retries & Overdue Shipped View (Change 4):**
  - Added `monta.confirmation.retry` with exponential back-off (`15m → 30m → 1h → 2h → 4h → 8h`) and **`Monta → Shipped, Open >24h`** list view.
- **Nightly Report-Only Stock Drift Check (`monta.stock.diff`, Change 6):**
  - Compares Location `224` on-hand stock against Monta's `/products` stock breakdown (`InWarehouse`, `Reserved`, `InTransit`, `Quarantine`, `Blocked`), storing daily `monta.stock.diff` records and alerting Supply Chain & Finance when unexplained drift exceeds `5%` or `€250` — without ever auto-adjusting `stock.quant`. Disabled by default (`stock_diff_enable = False`).

### Changed
- **Deferred Delivery Validation on Push (Change 2):**
  - Added `validate_only_on_monta_shipped` (default **OFF** / `False`) so deliveries keep legacy immediate-validation behaviour until switched ON. When switched ON, outgoing deliveries pushed to Monta remain open at push time and validate with Monta's actual shipped quantities and shipped date once Monta confirms shipment.
  - Enforced `subscription_state == '3_progress'`, valid Mollie mandate check, and cancelled-picking duplicate protection across both `account.move._post()` and `_cron_monta_subscription_delivery_sync()`.
