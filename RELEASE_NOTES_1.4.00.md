# Monta-Odoo Integration 1.4.00 — Release Notes & Rollout Guide

This guide is written for operations, finance, support, and Odoo administrators. You do not need to be a developer to follow it.

Version **1.4.00** upgrades the Monta integration from **1.2.08**. Every new behaviour that can block an order, create a ticket, book stock, or import orders is controlled by its own switch in **Monta → Configuration**, and **every new switch starts OFF** after the upgrade.

---

## Before You Upgrade

Do these three checks before touching production:

1. **Make a full database backup.**
   Keep a clean backup (and filestore backup) from right before the upgrade so you can restore if anything unexpected happens.
2. **Keep `stock_sync_enabled` OFF.**
   If the separate `monta_stock_sync` module is installed on your database, check that its **Stock Sync Enabled** (`stock_sync_enabled`) switch is **OFF** and stays **OFF**. If both `stock_sync_enabled` and delivery/receipt booking run at the same time, stock in Odoo can be counted twice. (If both are ever ON together, a red warning banner appears at the top of **Monta → Configuration**.)
3. **Check that all new switches are OFF right after the upgrade.**
   Immediately after upgrading the module, open **Monta → Configuration** and confirm all of these switches are **OFF**:
   - `home_delivery_only` (**Home & Business Delivery Only**)
   - `use_improved_address_split` (**Improved Address Split & Pre-Push Validation**)
   - `convert_uom_and_check_whole_qty` (**Convert Unit of Measure & Block Non-Whole Quantities**)
   - `use_fixed_renewal_order_id` (**Fixed Renewal Order Number & Post-Commit Push**)
   - `enable_error_classification_and_tickets` (**Smart Push Errors & Support Tickets**)
   - `enable_returned_parcel_tickets` (**Create Support Tickets for Returned Parcels**)
   - `validate_only_on_monta_shipped` (**Validate Deliveries Only on Monta Shipped Confirmation**)
   - `require_accepted_payment` (**Require Accepted Payment for Renewals**)
   - `inbound_receipt_sync_enable` (**Enable Monta Inbound Receipt Pull (/inbounds)**)
   - `inbound_restrict_manual_edit` (**Restrict Manual Monta/IN Edits & Validation**)
   - `bun_import_enable` (**Enable Bundles (BUN) Import**)
   - `portal_import_enable` (**Import Other Monta-Originated Orders**)
   - `stock_diff_enable` (**Enable Nightly Stock Drift Check (Report Only)**)

---

## Rollout Plan: One Step at a Time

**Golden rule:** Wait **at least one full day of subscription renewals** between turning on two steps. That way, if something looks unusual, you immediately know which switch caused it.

---

### Step 1 — Upgrade Only (All Switches OFF)

#### What it does
Even with all switches OFF, the upgrade activates the core stability improvements:
- **Fair parcel status sync:** Odoo now checks the oldest-checked parcels first instead of re-checking the newest 200 forever, understands Dutch PostNL/carrier statuses (like *Afgeleverd*, *In distributie*, *Ligt klaar*, *Retour*, *Voorgemeld*), keeps open deliveries in the queue until they are closed, and slows down checks after 60 days (stops after 180 days).
- **Pickup points removed from checkout:** Customers can no longer pick a PostNL/DHL pickup point at checkout. Delivery speed (normal / next-day) and packaging choices work as before.
- **Safer cancellations:** Cancelling a delivery in Odoo asks Monta first, retries if Monta says the order is not verified yet, and also re-checks Monta after a timed-out send instead of quietly cancelling in Odoo while Monta still ships the parcel.
- **Lot tracking is never turned off:** The module no longer removes lot tracking from products.
- **Cleaner logs & tighter permissions:** Delivery notes say *"Subscription delivery"* only for renewals and *"Delivery"* for normal orders, raw customer address payloads are no longer pasted into order chatter, Monta API credentials (`username` / `password`) are visible only to Odoo Administrators, and the **No Valid Mandate** and **Pickup Subscriptions** menus are restricted to Sales users (also cleaned up automatically on upgrade from older versions).
- **Order confirmation, service lines & Dutch checkout safety:** Service lines (discounts, gift cards, and delivery lines) are skipped when building Monta order lines, so discount products without a SKU (or with SKU `DISC`) never block confirming or sending an order, while free physical product rewards (price 0) are still sent normally. A physical product missing a Monta SKU still never blocks confirming an order (the delivery stays unsent with the error recorded on the delivery and in **Monta Logs**), a timed-out send during confirmation never sends a duplicate request, and Dutch storefront packaging/delivery surcharges always use Odoo's standard Units measure safely.
- With all switches OFF, subscriptions without a Mollie mandate get coffee, the same as before.

#### What must be ready first
- Full database backup completed.
- `stock_sync_enabled` is OFF.
- Confirm in **Inventory → Configuration → Settings** whether Odoo's automatic delivery confirmation email/SMS is turned on (see note under *What to check* below).

#### What to check the next day
- Check **Monta → Order Status**: older parcels should now receive real statuses (including Dutch statuses) instead of staying stuck on *Sent* or *Unknown*.
- If you want to catch up old backlog statuses faster, an Odoo Administrator can click **Clean Up Parcel Statuses (50)** at the top of **Monta → Configuration** a few times.
- Check that regular webshop orders and subscription renewals were sent to Monta once and arrived normally.
- Check **Monta → Monta Logs** and **Monta → Failed Calls & Retries** for any unexpected errors.
- Check **Monta → Not Shipped (>2 Days)** to see if any deliveries were sent to Monta without leaving the warehouse.

#### How to turn it OFF again
There is no single switch for the upgrade itself. To go back to 1.2.08 completely, you would restore your pre-upgrade backup. If there is an emergency with Monta communication, you can pause all Monta sync by turning **Global Sync Enabled** (`enabled`) OFF in **Monta → Configuration**.

#### What stays changed
Any parcel statuses already updated, deliveries already validated, and Monta log entries already written remain in Odoo.

---

### Step 2 — Checkout Notice, Better Addresses, and Whole-Unit Quantities

Turn ON these three switches together in **Monta → Configuration**:
1. `home_delivery_only` (**Home & Business Delivery Only**)
2. `use_improved_address_split` (**Improved Address Split & Pre-Push Validation**)
3. `convert_uom_and_check_whole_qty` (**Convert Unit of Measure & Block Non-Whole Quantities**)

---

#### 2A. `home_delivery_only` — Home & Business Delivery Only
- **What it does:**
  - Shows customers at checkout that you deliver to home and business addresses only (in English, Dutch, and German).
  - Shows a polite warning (without blocking the order) if the customer types pickup-point words like *"pakketpunt"*, *"pakketautomaat"*, *"servicepunt"*, or *"PostNL punt"*.
  - Clears old pickup-point shipper codes/contacts from open website carts at checkout.
  - Unlocks **Monta → Pickup Subscriptions** and the **Change to home delivery** button on sales orders so support can switch old pickup subscriptions cleanly to a home address.
- **What must be ready first:**
  - Customer support knows about **Monta → Pickup Subscriptions** and how to use **Change to home delivery**.
- **What to check the next day:**
  - Place a test checkout (or review recent website orders) to confirm normal delivery, next-day delivery, and packaging choices look right and prices did not change.
  - Open **Monta → Pickup Subscriptions** to see how many active subscriptions still have a pickup-point address.
- **How to turn it OFF again:**
  - Set **Home & Business Delivery Only** (`home_delivery_only`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Pickup point selection itself stays removed from checkout (it was removed in 1.4.00).
  - Any open carts or orders already switched to home delivery keep their updated home delivery address and chatter note.

#### 2B. `use_improved_address_split` — Improved Address Split & Pre-Push Validation
- **What it does:**
  - Splits European addresses accurately into street, house number, and addition (for example `Davisstraat 38-1` → street `Davisstraat`, number `38`, addition `1`; `Kortrijksesteenweg 33/402` → `33` / `402`), using Odoo's own street/number fields first when filled.
  - Stops an order **before** sending it to Monta if street, postal code, or city is completely empty (instead of sending fake values like `0000AA` or `TestCity`).
  - Omits missing phone numbers or emails instead of sending fake `0000000000` or `test@example.com`.
  - If an address has no house number at all, it still sends the order and writes a warning note on the delivery so staff can review it.
- **What must be ready first:**
  - Nothing extra is required (note: automatic Helpdesk tickets for stopped bad addresses start in Step 4; until then, stopped orders appear in **Monta → Monta Logs** and on the delivery chatter).
- **What to check the next day:**
  - Check **Monta → Monta Logs** for any orders stopped due to missing street, postal code, or city, fix the address on the customer/order, and click **Send to Monta** again.
  - Spot-check a few sent orders in Monta to confirm house numbers and additions look clean.
- **How to turn it OFF again:**
  - Set **Improved Address Split & Pre-Push Validation** (`use_improved_address_split`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Orders already sent to Monta keep the address that was sent to Monta. Orders already stopped stay open in Odoo until you fix and send them (or resend them under the old splitter).

#### 2C. `convert_uom_and_check_whole_qty` — Convert Unit of Measure & Block Non-Whole Quantities
- **What it does:**
  - Converts order, delivery, and kit/bundle line quantities into each product's own unit of measure before sending to Monta (preventing unit mismatches like sending 1 kg instead of 250 g).
  - If a converted quantity is not a whole number (for example `0.5` bag), it stops the delivery before calling Monta and logs a clear error instead of rounding silently.
- **What must be ready first:**
  - Check that coffee products and kits/BoMs use the right units of measure in Odoo.
- **What to check the next day:**
  - Check **Monta → Monta Logs** and **Monta → Failed Calls & Retries** for any order blocked because of a non-whole quantity.
  - Spot-check parcel weights in Monta on recent orders.
- **How to turn it OFF again:**
  - Set **Convert Unit of Measure & Block Non-Whole Quantities** (`convert_uom_and_check_whole_qty`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Deliveries already sent keep the quantities already sent. Any delivery that was blocked stays open until you fix its unit/quantity and send it again.

---

### Step 3 — `use_fixed_renewal_order_id` (Fixed Renewal Order Number & Post-Commit Push)

- **What it does:**
  - Gives every subscription renewal a fixed Monta order number based on the renewal period (`<OrderNumber>-<YYYYMMDD>`, for example `S12345-20270201`) instead of a random database picking number (`-PICK999`).
  - Saves and commits the delivery in Odoo **first**, and only sends it to Monta **after** Odoo has saved it. If a crash or retry happens, Monta sees the same order number and rejects duplicates instead of shipping two boxes.
  - A 5-minute background job automatically finishes any delivery left in *Pending* state if the server restarted mid-send.
- **What must be ready first:**
  - Check that the scheduled action **Monta: Process Pending Post-Commit Deliveries** (every 5 min) is active in **Settings → Technical → Automation → Scheduled Actions**.
- **What to check the next day:**
  - Check the day's renewal deliveries: their Monta order IDs should look like `<Order>-<YYYYMMDD>`.
  - Verify there are no duplicate deliveries for the same subscription period, and no deliveries stuck in *Pending* push state for more than 10–15 minutes.
  - Confirm that old deliveries with `-PICK...` numbers still update their parcel status normally.
- **How to turn it OFF again:**
  - Set **Fixed Renewal Order Number & Post-Commit Push** (`use_fixed_renewal_order_id`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Existing deliveries keep the `<Order>-<YYYYMMDD>` Monta order ID they were already given (nothing is renamed).
  - Any delivery currently in *Pending* state will still be finished by the 5-minute recovery job. New renewals after turning it OFF go back to `-PICK<id>` numbers.

---

### Step 4 — Smart Push Error Tickets & Returned Parcel Tickets

Turn ON both switches after filling in your team and alert users:
1. `enable_error_classification_and_tickets` (**Smart Push Errors & Support Tickets**)
2. `enable_returned_parcel_tickets` (**Create Support Tickets for Returned Parcels**)

#### What must be ready first (for both switches)
1. In **Monta → Configuration**:
   - Fill in **Alert Users (Supply Chain & Finance)** (`alert_user_ids`) — choose internal staff only.
   - Optionally fill in **Alert Emails** (`alert_emails`) — internal team addresses only (never customer emails).
   - Select **Support Ticket Team** (`support_ticket_team_ref`).
2. Check for any yellow warning banner right under **Support Ticket Team**:
   - If the chosen Helpdesk team's first stage has an email template, check that no custom Odoo automation emails customers automatically. (Monta itself never sets a customer, email, or follower on its tickets and disables stage emails, so customers are never emailed.)

#### 4A. `enable_error_classification_and_tickets` — Smart Push Errors & Support Tickets
- **What it does:**
  - Splits push failures into **temporary** (timeout, network error, Monta busy — retried automatically, checking Monta first after timeouts) and **permanent** (bad postal code, missing street, unknown SKU — stops retrying right away).
  - Creates **one internal Helpdesk ticket** per failing delivery (or groups unknown-SKU / stuck-pending deliveries into shared tickets) explaining in plain words what to fix. Never emails the customer.
  - Sends one internal alert (not 100) if Monta credentials or settings fail.
- **What to check the next day:**
  - Open your chosen Helpdesk team and verify any new Monta push tickets have **no customer/email** attached and show clear instructions.
  - Fix one failed order (if any) and click **Send to Monta** to confirm it goes through cleanly.
- **How to turn it OFF again:**
  - Set **Smart Push Errors & Support Tickets** (`enable_error_classification_and_tickets`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Helpdesk tickets already created stay in Helpdesk until your team closes them.
  - Deliveries already marked with an error keep their error message until resent.

#### 4B. `enable_returned_parcel_tickets` — Create Support Tickets for Returned Parcels
- **What it does:**
  - When a parcel sent on or after **Returned Parcel Tickets Start Date** (`returned_parcel_tickets_since`) changes status to **Returned**, Odoo creates **one internal Helpdesk ticket** with the order number, Monta return reason, shipping address used, tracking link, and payment status.
  - Never changes stock, never creates a refund, and never creates a replacement delivery automatically — a person decides.
  - Older parcels that were already returned before the start date go only on **Monta → Returned Parcels** without flooding Helpdesk with old tickets.
- **What to check the next day:**
  - Confirm **Returned Parcel Tickets Start Date** (`returned_parcel_tickets_since`) filled itself automatically with the date/time you turned the switch ON.
  - Open **Monta → Returned Parcels** (filter: *Not Handled*) and check your Helpdesk team to confirm only new returns got a ticket and no customer was emailed.
  - If old historical returns clutter the list, an Administrator can click **Mark Old Returns as Handled** at the top of **Monta → Configuration**.
- **How to turn it OFF again:**
  - Set **Create Support Tickets for Returned Parcels** (`enable_returned_parcel_tickets`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Tickets already created stay in Helpdesk.
  - Parcels already marked as returned or handled stay that way on **Monta → Returned Parcels**, and `returned_parcel_tickets_since` keeps its saved date.

---

### Step 5 — `validate_only_on_monta_shipped` ("Done" Only When the Parcel Has Left)

- **What it does:**
  - Stops marking deliveries as **Done** the moment the order is sent to Monta.
  - Keeps deliveries **open** until Monta confirms the parcel has actually left the warehouse (*Shipped / In distributie / Delivered / etc.*). Once shipped, Odoo closes the delivery with Monta's **actual shipped quantities** (converted into each delivery line's unit of measure) and **actual shipped date**.
  - **If an order is edited after sending:** adding extra quantity or a new product automatically goes into its own separate delivery (sent once as `<Order>-PICK<id>` without merging into the already-sent delivery). Reducing quantity or removing a line posts an internal note and alerts your team (*"Monta still has the old quantity"*), and when Monta ships, stock goes down by what Monta really shipped.
  - If Monta changed the products or quantities on the order, Odoo keeps the delivery open and lists it under **Monta → Changed in Monta** so staff can review it and click **Use Monta's products**.
- **What must be ready first:**
  - Confirm `stock_sync_enabled` (in `monta_stock_sync`, if installed) is **OFF**.
  - Confirm your warehouse stock in **Monta/Stock** is up to date enough that shipped deliveries can validate (if stock is too low, Odoo will not force negative stock; it leaves the delivery open and alerts internal staff once a day).
  - Confirm **Monta: Confirmation Retries (every 15 min)** and the parcel status sync job are active.
- **What to check the next day:**
  - Newly pushed orders should stay **Ready** (not **Done**) until Monta ships them.
  - Orders shipped by Monta should automatically turn **Done** after the next status sync, with `Effective Date` matching Monta's shipped time.
  - Check **Monta → Shipped, Open >24h**, **Monta → Changed in Monta**, **Monta → Not Shipped (>2 Days)**, and **Monta → Failed Calls & Retries**.
- **How to turn it OFF again:**
  - Set **Validate Deliveries Only on Monta Shipped Confirmation** (`validate_only_on_monta_shipped`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Deliveries that were already left open while the switch was ON stay open until Monta confirms shipment (the status sync job will still close them when they ship).
  - Deliveries already validated keep their backdated shipped dates and stock movements.
  - Only **new** deliveries pushed after turning it OFF go back to validating immediately on push.

---

### Step 6 — `require_accepted_payment` (Only Paid Renewals Send Coffee)

- **What it does:**
  - Automatic subscription renewals only create a delivery when:
    1. The invoice was posted by Odoo's scheduled subscription renewal run, **and**
    2. Mollie accepted the payment for that renewal today (and that payment ID has not already sent a delivery).
  - First checkout invoices of new subscriptions check for a completed/authorized checkout payment (or paid invoice) so new customers still get their first box right away.
  - Old invoices reset to draft and re-posted by Finance, or invoices created by hand, **never** send coffee automatically.
  - Any skipped invoice is listed under **Monta → Invoice Without Coffee** with the exact reason. Staff can still click **Send coffee** on the invoice (with a confirmation pop-up) whenever they deliberately want to ship it.
- **What must be ready first (IMPORTANT):**
  1. Open **Monta → No Valid Mandate** to see every active subscription that does **not** have a valid Mollie mandate (for example, customers paying by bank transfer, invoice, or a non-Mollie method).
  2. Review that list with Finance and tick **Ship Without Mollie** (`monta_ship_without_mollie`) on every subscription that is supposed to ship without Mollie. (Only Sales Managers or Monta Administrators can change this checkbox.)
  3. Confirm your Mollie module updates `mollie_last_charged_date`, `mollie_last_payment_status`, and `last_payment_id` on the subscription when charging renewals.
- **What to check the next day:**
  - Check **Monta → Invoice Without Coffee**: confirm that unpaid/refused renewals and Finance corrections were caught here, and that no paid customer was wrongly skipped.
  - Confirm that subscriptions with **Ship Without Mollie** ticked did receive their renewal delivery.
  - Confirm **Require Accepted Payment Baseline** (`require_accepted_payment_since`) filled itself automatically so old invoices did not flood the list.
- **How to turn it OFF again:**
  - Set **Require Accepted Payment for Renewals** (`require_accepted_payment`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Invoices already skipped stay on **Monta → Invoice Without Coffee** (they will NOT suddenly ship on their own; use the **Send coffee** button on any invoice that should ship).
  - The **Ship Without Mollie** checkboxes on subscriptions stay saved.
  - `require_accepted_payment_since` keeps its saved date.

---

### Step 7 — `inbound_receipt_sync_enable` (Automatic Supplier Receipts from Monta)

- **What it does:**
  - Every hour, Odoo reads received supplier goods from Monta (`GET /inbounds`) and automatically validates matching open **Monta/IN** purchase receipts with Monta's received quantity and receipt date.
  - **Short delivery:** validates what arrived and creates a backorder for the rest.
  - **Over-delivery:** books what arrived, flags the receipt as over-delivered, and notifies Purchasing.
  - **No matching open PO receipt:** creates a **Draft** receipt (never auto-validated) and alerts staff so nothing is booked silently.
  - **Customer returns / negative / quarantine rows:** ignored or marked *Needs Human Review* without touching stock.
  - **Start date protection (`inbound_start_date`):** rows created in Monta **before** `inbound_start_date` are skipped completely (no event and no draft receipt); Odoo only moves `inbound_last_id` past them and counts them as *"before start date"*.
- **What must be ready first (IMPORTANT):**
  1. Confirm `stock_sync_enabled` is **OFF**.
  2. In **Monta → Configuration**, fill in:
     - **Monta Incoming Picking Type (Monta/IN)** (`inbound_picking_type_id`)
     - **Monta Stock Location (224)** (`bun_location_id`)
     - **BUN Target Company** (`bun_company_id`)
  3. Click **Auto-Mark 1-to-1 SKUs as Primary** in **Monta → Configuration** and resolve any duplicate SKUs listed in **Monta → Monta Logs** by ticking **Primary Monta Product** (`monta_primary`) on the one product per SKU that holds stock.
  4. **Check `inbound_start_date` (Inbound Receipt Start Date):**
     - When you turn **Enable Monta Inbound Receipt Pull (/inbounds)** ON while `inbound_start_date` is empty, Odoo automatically fills it with the **current date and time** so receipts from the last 30 days that were already booked by hand do **not** create duplicate draft receipts.
     - Double-check that this date/time matches the exact moment you stopped booking Monta/IN receipts by hand!
  5. Leave **Restrict Manual Monta/IN Edits & Validation** (`inbound_restrict_manual_edit`) **OFF** for the first day. Turn it ON later only once you have assigned the **Monta: Allow Manual Monta/IN Receipt Edit & Validation** user group to anyone who still needs override rights.
- **What to check the next day:**
  - Open **Monta → Inbound Receipts**: verify older hand-booked receipts were skipped (*before start date* in **Monta → Monta Logs**), new PO receipts booked cleanly, and any unexpected items are sitting safely in **Draft** or **Needs Human Review**.
  - Check **Monta → Stale Monta/IN (>14d)** for old open PO receipts.
- **How to turn it OFF again:**
  - Set **Enable Monta Inbound Receipt Pull (/inbounds)** (`inbound_receipt_sync_enable`) to **OFF** and save. (If you turned on `inbound_restrict_manual_edit`, manual editing is automatically unlocked as soon as `inbound_receipt_sync_enable` is OFF.)
- **What stays changed after turning it OFF:**
  - Receipts already validated and draft receipts already created stay in Odoo.
  - `inbound_last_id`, `inbound_start_date`, and the history rows in **Monta → Inbound Receipts** stay saved.
  - Staff must resume booking new **Monta/IN** supplier receipts by hand while the switch is OFF.

---

### Step 8 — `bun_import_enable` (Automatic Bundles `BUN` Order Import)

- **What it does:**
  - Every hour, Odoo pulls shipped Bundles (`BUN*`) orders from Monta (starting on or after `bun_start_date`, default **1 December 2026 00:00 Amsterdam time** — November is never imported).
  - Creates one confirmed Sale Order per `BUN` order (with the Bundles partner, pricelist, 30-day payment term, forced coffee and transport taxes, and `1 × VERVOER`), leaves invoicing for monthly consolidated billing, validates the delivery out of **Monta/Stock** on Monta's shipped date, and **never sends the order back to Monta**.
  - If an SKU is unknown, stock is insufficient, or Monta quantities cannot be read, the order is kept open or placed on **Monta → Failed BUN / Portal Imports** instead of guessing.
- **What must be ready first (IMPORTANT):**
  1. Confirm `stock_sync_enabled` is **OFF**.
  2. Fill in **every** setting on the **Bundles (BUN) & Outbound Import** tab in **Monta → Configuration**:
     - `bun_booking_mode`, `bun_prefix` (`BUN`), `bun_company_id`, `bun_partner_id`, `bun_pricelist_id`, `bun_payment_term_id`, `bun_transport_product_id` (`VERVOER`), `bun_coffee_tax_id`, `bun_transport_tax_id`, `bun_location_id` (`Monta/Stock`), `bun_warehouse_id`, `bun_start_date`.
  3. **Run the Dry Run first (while `bun_import_enable` is still OFF!):**
     - Click **Dry Run BUN Import** at the top of **Monta → Configuration**. This creates **nothing** in Odoo — it only shows a preview list of every `BUN` order that would be imported, its shipped date, products, quantities, and estimated total.
     - **Compare that list with any December Bundles orders that were already booked by hand in Odoo.**
     - If December orders (or part of December) were already booked by hand, adjust **BUN Import Start Date** (`bun_start_date`) forward to right after the last hand-booked order (or make sure those orders already have the `BUN...` number in *Customer Reference* / `client_order_ref`) so nothing is booked twice.
  4. Keep **Import Other Monta-Originated Orders** (`portal_import_enable`) **OFF** unless you explicitly want non-BUN Monta Portal orders imported too.
- **What to check the next day:**
  - Check the newly created Bundles Sale Orders: confirm partner, pricelist prices, `1 × VERVOER`, taxes, **no invoices created automatically**, deliveries validated from **Monta/Stock** with Monta's shipped date, and confirm none of them were pushed back to Monta.
  - Check **Monta → Failed BUN / Portal Imports** and **Monta → Monta Logs** for any skipped or failed orders.
- **How to turn it OFF again:**
  - Set **Enable Bundles (BUN) Import** (`bun_import_enable`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Bundles Sale Orders and deliveries already imported stay in Odoo (and stay marked so they are never pushed back to Monta).
  - `bun_last_sync` and any rows in **Monta → Failed BUN / Portal Imports** stay saved.

---

### Step 9 — `stock_diff_enable` (Nightly Stock Drift Check — Report Only)

- **What it does:**
  - Once every night, compares Odoo on-hand stock in **Monta/Stock** against Monta's live stock for every SKU.
  - Separates **explained** differences (open deliveries already shipped in Monta, open BUN orders, unbooked Monta receipts, recent done-but-not-yet-shipped deliveries) from **unexplained** differences.
  - Records the daily snapshot in **Monta → Stock Drift Check** and alerts **Alert Users** / **Alert Emails** when any SKU's unexplained difference exceeds the configured thresholds (default **5%** or **€250**).
  - **Strictly report-only:** it **never** changes stock quantities or creates inventory adjustments.
- **What must be ready first:**
  - `bun_location_id` (**Monta/Stock**), `bun_company_id`, `alert_user_ids` / `alert_emails`, and Primary SKUs (`monta_primary`) are set.
  - Steps 5, 7, and 8 are already running so daily movements stay in sync and unexplained drift stays small.
- **What to check the next day:**
  - Open **Monta → Stock Drift Check**: review the **Explained**, **Unexplained**, and **Explained Detail** columns and verify that real drift alerts make sense and reach Supply Chain & Finance.
- **How to turn it OFF again:**
  - Set **Enable Nightly Stock Drift Check (Report Only)** (`stock_diff_enable`) to **OFF** and save.
- **What stays changed after turning it OFF:**
  - Previous daily reports stay readable in **Monta → Stock Drift Check**. No stock was ever modified.

---

## Lot Tracking (Separate — Test on One Product First)

In older versions, sending an order to Monta silently changed products from **By Lots** back to **No Tracking**. Version **1.4.00** stops doing that completely.

When a product uses lot tracking:
- **Outbound orders still go to Monta right away** (customers are never delayed).
- If Odoo cannot automatically pick a valid lot when closing the delivery (or when Monta receives a supplier PO), Odoo leaves that delivery or receipt **open** with Monta's exact quantity already filled in, and places it on **Monta → Waiting for lot number** with a clear message telling you which product and quantity need a lot number.
- A warehouse user opens that transfer, enters the lot number on the move line (without changing the quantity), and clicks **Validate**.

### How to turn lot tracking back ON safely (start with ONE product)

1. **Review the affected products first:**
   - Open **Monta → Products: check lot tracking** (available to Sales Managers and Monta Administrators).
   - This read-only list shows storable products that currently have **Tracking = No Tracking** even though they already have historical lot numbers in Odoo.
2. **Pick ONE low-volume product for a pilot test.**
   - Do not turn lot tracking back on for all products at once.
3. **Prepare existing stock on that one product:**
   - Check the product's current on-hand stock in **Monta/Stock** (and any other internal locations).
   - Note down the real lot number(s) currently sitting on the shelf in Monta for that product.
   - Make sure no open draft/in-progress stock moves are stuck in a half-done state for that product, then set **Inventory → Traceability → Tracking = By Lots** on the product form and assign the real lot number(s) to existing on-hand stock via an inventory adjustment / lot assignment as required by Odoo.
4. **Follow one full cycle on that single product:**
   - **One outbound order:** confirm the order pushes to Monta immediately, the product's **Tracking** stays **By Lots** (never reset to No Tracking), and when Monta ships it, either Odoo reserves an available lot automatically (posting a note *"Lot chosen by Odoo, not confirmed by Monta"*) or places the delivery on **Monta → Waiting for lot number**.
   - **One supplier receipt (if `inbound_receipt_sync_enable` is ON):** when Monta receives a PO for that product, confirm the receipt appears on **Monta → Waiting for lot number** with Monta's received quantity preserved. Enter the supplier lot number and click **Validate** — confirm the receipt closes cleanly and stays closed on the next hourly sync.
5. **Roll out gradually:**
   - Once your team is comfortable with the **Monta → Waiting for lot number** workflow on that one product, enable lot tracking on the next small batch of products and repeat.

---

## How to Go Live on Odoo.sh

On Odoo.sh, `Monta-Odoo-Integration` is a normal folder inside your project repository — **not** a Git submodule.

1. **Update the staging branch first:**
   - Replace the `Monta-Odoo-Integration` folder on your Odoo.sh **staging** branch with the `1.4.00` version.
   - Make sure to **delete any files that no longer exist** in `1.4.00` (such as old helper scripts, `.DS_Store`, and `__pycache__` folders) rather than only copying new files on top.
   - Let Odoo.sh build staging and upgrade the `Monta-Odoo-Integration` module.
2. **Test on staging:**
   - Check that all new switches in **Monta → Configuration** are **OFF** and `stock_sync_enabled` is **OFF**.
   - Run the Odoo tests and verify normal webshop orders, renewals, and status sync on staging.
3. **Merge to production during a quiet hour:**
   - Make a fresh production backup first.
   - Merge the staging branch into **production** during a quiet hour — **never during the daily subscription renewal run**.
   - Right after the production deploy finishes, open **Monta → Configuration** and confirm all new switches are **OFF** before starting the day-by-day rollout plan above.

