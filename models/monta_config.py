# -*- coding: utf-8 -*-
from datetime import timedelta
import logging
import threading

from odoo import SUPERUSER_ID, api, fields, models, tools, _
from odoo.exceptions import ValidationError

from ..utils.html_markup import Markup

_logger = logging.getLogger(__name__)


class MontaConfig(models.Model):
    _name = "monta.config"
    _description = "Monta Configuration"
    _rec_name = "name"

    name = fields.Char(default="Monta Configuration", required=True)

    # API
    base_url = fields.Char(string="Base URL", default="https://api-v6.monta.nl", required=True)
    username = fields.Char(string="Username", groups="base.group_system")
    password = fields.Char(string="Password", groups="base.group_system")
    timeout = fields.Integer(string="Timeout (seconds)", default=20)
    channel = fields.Char(string="Channel")

    # Guards / behavior
    allowed_base_urls = fields.Text(
        string="Allowed Odoo Base URLs",
        help="Comma-separated list of Odoo web.base.url values allowed to push to Monta. Leave empty to allow all.",
    )
    enabled = fields.Boolean(string="Global Sync Enabled", default=True, help="Turn off to completely disable all Monta push/sync operations.")
    origin = fields.Char(string="Origin", help="Optional Monta 'Origin' field (send only if set).")
    match_loose = fields.Boolean(string="Loose Matching", default=True)
    is_staging_mode = fields.Boolean(
        string="Staging / Test Mode", 
        default=False,
        help="If enabled, 'Test ' is automatically prefixed to the Order Number sent to Monta."
    )

    # Companies
    allowed_company_ids = fields.Many2many(
        "res.company",
        "monta_config_company_rel",
        "config_id",
        "company_id",
        string="Allowed Companies",
        help="Only these companies are allowed to push/sync with Monta. Leave empty to allow all companies.",
    )

    # Inbound Forecast settings
    inbound_enable = fields.Boolean(string="Enable Inbound Forecast", default=False)
    inbound_receipt_sync_enable = fields.Boolean(
        string="Enable Monta Inbound Receipt Pull (/inbounds)",
        default=False,
        help="Automatically pull received goods from Monta GET /inbounds?sinceid= and validate open Monta/IN receipts.",
    )
    inbound_start_date = fields.Datetime(
        string="Inbound Receipt Start Date",
        help="Only Monta /inbounds rows with Created on or after this timestamp are processed. "
             "Filled automatically with the current time when Inbound Receipt Pull is turned ON while empty, "
             "so older receipts already booked by hand do not get duplicate draft receipts.",
    )
    inbound_last_id = fields.Integer(
        string="Last Processed Monta Inbound ID",
        default=0,
        help="Cursor for Monta GET /inbounds?sinceid=<id>.",
    )
    inbound_picking_type_id = fields.Many2one(
        "stock.picking.type",
        string="Monta Incoming Picking Type (Monta/IN)",
        domain="[('code', '=', 'incoming')]",
        help="Incoming picking type representing Monta/IN receipts.",
    )
    inbound_restrict_manual_edit = fields.Boolean(
        string="Restrict Manual Monta/IN Edits & Validation",
        default=False,
        help="When Inbound Receipt Pull is ON, prevent users without the Monta manual receipt override group from validating or editing Monta/IN receipts by hand.",
    )
    warehouse_tz = fields.Char(string="Warehouse Timezone", default="Europe/Amsterdam")
    inbound_warehouse_display_name = fields.Char(string="Inbound Warehouse Display Name")

    supplier_code_override = fields.Char(string="Supplier Code Override")
    supplier_code_map = fields.Text(string="Supplier Code Map (JSON)", default="{}")
    default_supplier_code = fields.Char(string="Default Supplier Code")

    # Delivery Filter
    enable_route_filter = fields.Boolean(
        string="Enable Route Filter",
        default=False,
        help="If enabled, only orders with delivery products matching the selected Monta Routes will be pushed."
    )
    monta_route_ids = fields.Many2many(
        "stock.route",
        string="Monta Routes",
        help="If route filter is enabled, only orders using a delivery product with one of these routes will be pushed to Monta.",
    )
    route_filter_skip_subscriptions = fields.Boolean(
        string="Route Filter: Skip Subscriptions",
        default=True,
        help="When enabled, the Route Filter is NOT applied to subscription orders (new subscriptions and renewals). "
             "They will always be pushed to Monta regardless of the route configuration.",
    )
    validate_only_on_monta_shipped = fields.Boolean(
        string="Validate Deliveries Only on Monta Shipped Confirmation",
        default=False,
        help="When ON: keep all Monta-pushed deliveries (including subscription renewals) open at push time, "
             "and validate them with Monta's actual shipped quantities and shipped timestamp once Monta reports Shipped. "
             "When OFF: Deliveries are done when Monta has received the order, also when no parcel leaves.",
    )
    unshipped_alert_since = fields.Datetime(
        string="Unshipped (>2 Business Days) Alert Baseline",
        help="Daily alert for unshipped deliveries only counts deliveries pushed on or after this timestamp "
             "(still capped to the last 30 days). Set automatically on first activation so old deliveries do not flood the first alert.",
    )
    unshipped_last_alert_date = fields.Date(
        string="Last Daily Unshipped Alert Date",
        readonly=True,
        help="Warehouse date (YYYY-MM-DD) when the daily unshipped (>2 business days) internal alert was last sent.",
    )
    use_fixed_renewal_order_id = fields.Boolean(
        string="Fixed Renewal Order Number & Post-Commit Push",
        default=False,
        help="Use a fixed period-based WebshopOrderId (<order>-<YYYYMMDD>) for subscription renewals "
             "and send deliveries to Monta only after Odoo has committed.",
    )
    require_accepted_payment = fields.Boolean(
        string="Require Accepted Payment for Renewals",
        default=False,
        help="When ON: automatic subscription renewals send coffee only when confirmed inside the "
             "scheduled renewal run with an accepted Mollie charge today (and an unused payment ID), "
             "or when the order has 'Ship Without Mollie' enabled. First checkout invoices require a "
             "done/authorized payment transaction or a paid/in_payment invoice.",
    )
    require_accepted_payment_since = fields.Datetime(
        string="Require Accepted Payment Baseline",
        help="Timestamp when 'Require Accepted Payment for Renewals' was first enabled. "
             "Invoices created before this timestamp are kept off the 'Invoice without coffee' list.",
    )
    enable_error_classification_and_tickets = fields.Boolean(
        string="Smart Push Errors & Support Tickets",
        default=False,
        help="When ON: permanent Monta refusals (postcode, street/house number, state, unknown SKU, etc.) "
             "stop retrying at once and create an internal support ticket without emailing the customer; "
             "auth/settings errors (401/403, invalid origin, URL guard) send one internal alert; "
             "deliveries pending too long are grouped into one shared support ticket.",
    )
    support_ticket_team_ref = fields.Selection(
        selection="_selection_helpdesk_teams",
        string="Support Ticket Team",
        help="Helpdesk team that receives Monta support tickets (shows 'Team (Company)' for allowed companies only).",
    )
    support_ticket_helpdesk_available = fields.Boolean(
        string="Helpdesk Installed",
        compute="_compute_support_ticket_team_warnings",
    )
    support_ticket_stage_template_warning = fields.Char(
        string="Helpdesk Stage Email Template Warning",
        compute="_compute_support_ticket_team_warnings",
    )
    pending_ticket_after_hours = fields.Integer(
        string="Pending Ticket Threshold (Hours)",
        default=4,
        help="Create or update the single shared 'N deliveries wait for Monta' ticket once deliveries "
             "stay pending longer than this many hours (default: 4).",
    )
    pending_ticket_id = fields.Integer(
        string="Pending Deliveries Ticket ID",
        copy=False,
        readonly=True,
    )
    pending_ticket_ref = fields.Char(
        string="Pending Deliveries Ticket",
        copy=False,
        readonly=True,
    )
    pending_ticket_last_updated_at = fields.Datetime(
        string="Pending Ticket Last Updated At",
        copy=False,
        readonly=True,
    )
    last_auth_alert_at = fields.Datetime(
        string="Last Auth/Settings Alert At",
        copy=False,
        readonly=True,
    )
    last_auth_alert_kind = fields.Char(
        string="Last Auth/Settings Alert Kind",
        copy=False,
        readonly=True,
    )
    enable_returned_parcel_tickets = fields.Boolean(
        string="Create Support Tickets for Returned Parcels",
        default=False,
        help="When ON: when a parcel's status changes to 'returned', creates one internal "
             "support ticket without emailing the customer. Old returns already returned on "
             "their first status check before the start date go only on the Returned Parcels list.",
    )
    returned_parcel_tickets_since = fields.Datetime(
        string="Returned Parcel Tickets Start Date",
        help="Set automatically when 'Create Support Tickets for Returned Parcels' is first enabled. "
             "Parcels sent before this date that are already returned at their first status check "
             "go only on the list without a ticket.",
    )
    use_improved_address_split = fields.Boolean(
        string="Improved Address Split & Pre-Push Validation",
        default=False,
        help="When ON: splits street, house number (digits only) and addition using Odoo address fields "
             "and improved parsing, stops before calling Monta when delivery street/postcode/city is empty, "
             "uses delivery address as invoice address when invoice address is incomplete, omits empty "
             "phone/email instead of fake placeholders, and posts one internal warning when house number "
             "or country is missing. When OFF: sends the exact legacy payload.",
    )
    convert_uom_and_check_whole_qty = fields.Boolean(
        string="Convert Unit of Measure & Block Non-Whole Quantities",
        default=False,
        help="When ON: converts delivery, order, and kit/BoM line quantities into each product's own "
             "unit of measure before pushing to Monta. If any resulting quantity is not a whole number, "
             "stops before calling Monta with a clear error and creates a support ticket (when Step 5 is ON). "
             "Normal orders with matching units keep the exact same payload.",
    )
    # Delivery Options Visibility
    home_delivery_only = fields.Boolean(
        string="Home & Business Delivery Only",
        default=False,
        help="When ON: shows the home/business delivery notice at checkout, warns when the delivery "
             "address looks like a pickup point (never blocking), cleans pickup shipper codes and "
             "pickup contacts on open draft/sent website carts at checkout, and enables the "
             "'Change to home delivery' button and shipper-code warnings on sales orders.",
    )
    enable_next_day_delivery = fields.Boolean(
        string="Enable Next Day Delivery",
        default=True,
        help="If enabled, Next Day Delivery option will be available to customers at checkout."
    )
    next_day_allowed_partner_ids = fields.Many2many(
        "res.partner",
        "monta_config_next_day_partner_rel",
        "config_id",
        "partner_id",
        string="Allowed Customers (Next Day)",
        help="If specified, only these customers will see Next Day Delivery. Leave empty to allow all customers."
    )
    enable_pickup_points = fields.Boolean(
        string="Enable Delivery Points",
        default=True,
        help="If enabled, Delivery/Pickup Points option will be available to customers at checkout."
    )
    pickup_allowed_partner_ids = fields.Many2many(
        "res.partner",
        "monta_config_pickup_partner_rel",
        "config_id",
        "partner_id",
        string="Allowed Customers (Delivery Points)",
        help="If specified, only these customers will see Delivery Points. Leave empty to allow all customers."
    )

    # SKU Matching & Alert Recipients
    sku_require_explicit_primary = fields.Boolean(
        string="Require Explicit Primary Flag on All SKUs",
        default=False,
        help="If enabled, every inbound/stock SKU must have 'Primary Monta Product' explicitly checked on product.product. "
             "Duplicate SKUs always require a Primary Monta Product regardless of this toggle.",
    )
    alert_user_ids = fields.Many2many(
        "res.users",
        "monta_config_alert_user_rel",
        "config_id",
        "user_id",
        string="Alert Users (Supply Chain & Finance)",
        domain="[('share', '=', False)]",
        help="Internal users notified via Odoo activities when SKU conflicts, unforecasted receipts, failed confirmations, or stock drift occur.",
    )
    alert_emails = fields.Char(
        string="Alert Emails",
        help="Comma-separated email addresses notified on Monta stock drift, unforecasted inbounds, or SKU conflicts.",
    )
    stock_diff_enable = fields.Boolean(
        string="Enable Nightly Stock Drift Check (Report Only)",
        default=False,
        help="When ON: nightly job compares Monta stock with Odoo Monta/Stock and reports unexplained differences. "
             "Strictly report-only: never writes stock.quant or creates inventory adjustments.",
    )
    monta_stock_sync_conflict_warning = fields.Boolean(
        string="Stock Sync Conflict Warning",
        compute="_compute_monta_stock_sync_conflict_warning",
    )
    stock_diff_pct_threshold = fields.Float(
        string="Stock Drift Alert Threshold (%)",
        default=5.0,
        help="Notify Supply Chain & Finance when a SKU's difference exceeds this percentage (default: 5%).",
    )
    stock_diff_eur_threshold = fields.Float(
        string="Stock Drift Alert Threshold (€)",
        default=250.0,
        help="Notify Supply Chain & Finance when a SKU's value difference at standard cost exceeds this amount (default: €250).",
    )

    # -------------------------
    # Bundles (BUN) & Monta-Originated Outbound Import Settings
    # -------------------------
    bun_import_enable = fields.Boolean(
        string="Enable Bundles (BUN) Import",
        default=False,
        help="Pull shipped BUN orders from Monta and book them in Odoo without pushing back to Monta.",
    )
    bun_prefix = fields.Char(
        string="BUN Order Prefix",
        default="BUN",
        required=True,
        help="Prefix of Bundles WebshopOrderId values in Monta (default: BUN).",
    )
    bun_booking_mode = fields.Selection(
        selection=[
            ("sale_order_per_bun", "One Sale Order per BUN Order (Ticket #7414)"),
            ("picking_to_monthly_so", "Delivery Picking Only (+ Optional Link to Monthly Bundles SO)"),
        ],
        string="BUN Booking Mode",
        default="sale_order_per_bun",
        required=True,
    )
    bun_company_id = fields.Many2one(
        "res.company",
        string="BUN Target Company",
        default=lambda self: self.env.company,
        help="Target Odoo company for BUN orders (Moyee Coffee, live ID 1).",
    )
    bun_partner_id = fields.Many2one(
        "res.partner",
        string="Bundles Partner",
        help="Customer for BUN orders (Bundles Nederland B.V., live ID 2780).",
    )
    bun_pricelist_id = fields.Many2one(
        "product.pricelist",
        string="Bundles Pricelist",
        help="Pricelist used to price BUN coffee lines and disambiguate duplicate SKUs (live ID 364).",
    )
    bun_payment_term_id = fields.Many2one(
        "account.payment.term",
        string="Bundles Payment Term",
        help="30-day payment term applied to BUN Sale Orders.",
    )
    bun_transport_product_id = fields.Many2one(
        "product.product",
        string="Transport Product (VERVOER)",
        help="Service product added as 1 × VERVOER on every BUN order (live ID 3326).",
    )
    bun_coffee_tax_id = fields.Many2one(
        "account.tax",
        string="Coffee Line Tax",
        help="Forced tax on BUN coffee lines (9% ST excl., live ID 757).",
    )
    bun_transport_tax_id = fields.Many2one(
        "account.tax",
        string="Transport Line Tax",
        help="Forced tax on BUN VERVOER line (9% ST S excl., live ID 758).",
    )
    bun_location_id = fields.Many2one(
        "stock.location",
        string="Monta Stock Location (224)",
        domain="[('usage', '=', 'internal')]",
        help="Internal Monta stock location in Odoo (Monta/Stock, live ID 224).",
    )
    bun_warehouse_id = fields.Many2one(
        "stock.warehouse",
        string="BUN Warehouse",
        help="Optional warehouse for BUN orders (e.g. Warehouse 40 / HQ).",
    )
    bun_picking_type_id = fields.Many2one(
        "stock.picking.type",
        string="BUN Outgoing Picking Type",
        domain="[('code', '=', 'outgoing')]",
        help="Optional dedicated outgoing picking type for BUN/portal deliveries.",
    )
    bun_monthly_sale_order_id = fields.Many2one(
        "sale.order",
        string="Monthly Bundles Sale Order",
        help="Used only in 'Delivery Picking Only' mode to link delivered quantities for monthly invoicing without creating a second delivery.",
    )
    bun_auto_validate_delivery = fields.Boolean(
        string="Auto-Validate BUN Deliveries",
        default=True,
        help="If enabled, validates BUN deliveries out of Monta/Stock automatically on Monta's shipped date (when stock is sufficient). If disabled, leaves them Ready.",
    )
    bun_start_date = fields.Datetime(
        string="BUN Import Start Date",
        default="2026-11-30 23:00:00",
        help="Only orders shipped on or after this timestamp are imported (default: 2026-12-01 00:00:00 Europe/Amsterdam = 2026-11-30 23:00:00 UTC; November is already booked).",
    )
    bun_last_sync = fields.Datetime(
        string="Last Successful BUN Sync",
        readonly=True,
    )
    bun_round_started_at = fields.Datetime(
        string="Current BUN Round Start",
        readonly=True,
        copy=False,
        help="Start timestamp of an in-progress multi-run BUN/Portal import round. Becomes bun_last_sync once the round finishes.",
    )
    bun_round_created_since = fields.Datetime(
        string="Current BUN Round Created Since",
        readonly=True,
        copy=False,
        help="Fixed created_since cursor kept stable across runs of the current BUN/Portal import round.",
    )
    bun_round_next_page = fields.Integer(
        string="Current BUN Round Next Page",
        default=0,
        readonly=True,
        copy=False,
    )
    bun_round_updated_since_done = fields.Boolean(
        string="Current BUN Round Updated-Since Done",
        default=False,
        readonly=True,
        copy=False,
    )
    rate_limit_until = fields.Datetime(
        string="Monta HTTP 429 Wait Until (UTC)",
        compute="_compute_rate_limit_until",
        store=False,
        readonly=True,
        help="Shared cooldown stored in ir.config_parameter ('monta.rate_limit_until') when any Monta background job receives HTTP 429. Other background jobs wait until this timestamp; manual user sends are never blocked.",
    )
    bun_first_raw_logged = fields.Boolean(
        string="First Raw BUN Response Logged",
        default=False,
    )

    # Non-BUN Monta Portal Outbound Orders
    portal_import_enable = fields.Boolean(
        string="Import Other Monta-Originated Orders",
        default=False,
        help="Also book deliveries out of Monta/Stock for shipped orders entered directly in Monta Portal that have no matching Odoo order.",
    )
    portal_auto_validate_delivery = fields.Boolean(
        string="Auto-Validate Portal Deliveries",
        default=False,
        help="Validate Monta Portal deliveries automatically (if stock is available) or leave them Ready for review.",
    )
    portal_default_partner_id = fields.Many2one(
        "res.partner",
        string="Default Portal Order Partner",
        help="Fallback contact for Monta Portal orders when customer email does not match an Odoo contact.",
    )

    # -------------------------
    # Singleton helpers
    # -------------------------
    @api.model
    def get_singleton(self):
        """Always keep exactly one config record in the DB."""
        rec = self.sudo().search([], limit=1)
        if not rec:
            rec = self.sudo().create({"name": "Monta Configuration"})
        return rec

    @api.model
    def get_config(self):
        """Preferred getter used by services."""
        return self.get_singleton()

    @api.model
    def get_for_company(self, company):
        """
        Backward-compatible helper used by other models.
        Returns config if enabled AND company is allowed, otherwise None.
        """
        cfg = self.get_singleton()
        if not cfg.enabled:
            return None
        if cfg.allowed_company_ids and company and company.id not in cfg.allowed_company_ids.ids:
            return None
        return cfg

    def ensure_company_allowed(self, company):
        """Raise if company is not allowed."""
        cfg = self.get_singleton()
        if cfg.allowed_company_ids and company and company.id not in cfg.allowed_company_ids.ids:
            raise ValidationError(_("Company '%s' is not allowed in Monta Configuration.") % company.display_name)
        return True

    def is_partner_allowed(self, partner, allowed_partners=None):
        """Check if a specific partner is allowed to use a delivery option.
        If allowed_partners is empty or None, all customers are allowed.
        If allowed_partners is set, only selected partners (or parent company) are allowed."""
        cfg = self.get_singleton()
        if not cfg.enabled:
            return False
        if not allowed_partners:
            return True
        if not partner:
            return False
        # If partner has a parent (company), check the parent as well
        partner_ids = [partner.id]
        if partner.parent_id:
            partner_ids.append(partner.parent_id.id)
        return bool(allowed_partners.filtered(lambda p: p.id in partner_ids))

    # -------------------------
    # UI Action: always open singleton
    # -------------------------
    @api.model
    def action_open_config(self):
        cfg = self.get_singleton()
        return {
            "type": "ir.actions.act_window",
            "name": "Monta Configuration",
            "res_model": "monta.config",
            "view_mode": "form",
            "target": "current",
            "res_id": cfg.id,
        }

    # -------------------------
    # Alerting & SKU Primary helpers
    # -------------------------
    def write(self, vals):
        now = None
        if vals.get("validate_only_on_monta_shipped") and "unshipped_alert_since" not in vals:
            now = now or fields.Datetime.now()
            for rec in self:
                if not rec.unshipped_alert_since:
                    super(MontaConfig, rec).write({"unshipped_alert_since": now})
        if vals.get("require_accepted_payment") and "require_accepted_payment_since" not in vals:
            now = now or fields.Datetime.now()
            for rec in self:
                if not rec.require_accepted_payment_since:
                    super(MontaConfig, rec).write({"require_accepted_payment_since": now})
        if vals.get("enable_returned_parcel_tickets") and "returned_parcel_tickets_since" not in vals:
            now = now or fields.Datetime.now()
            for rec in self:
                if not rec.returned_parcel_tickets_since:
                    super(MontaConfig, rec).write({"returned_parcel_tickets_since": now})
        if vals.get("inbound_receipt_sync_enable") and "inbound_start_date" not in vals:
            now = now or fields.Datetime.now()
            for rec in self:
                if not rec.inbound_start_date:
                    super(MontaConfig, rec).write({"inbound_start_date": now})
        return super(MontaConfig, self).write(vals)

    @api.model
    def _selection_helpdesk_teams(self):
        """
        Dynamically list helpdesk.team records as 'Name (Company)' without adding
        'helpdesk' to module depends. Restricts to allowed_company_ids when configured.
        """
        if "helpdesk.team" not in self.env:
            return []
        try:
            Team = self.env["helpdesk.team"].sudo()
            cfg = self[:1] if self else self.sudo().search([], limit=1)
            domain = []
            if cfg and cfg.allowed_company_ids and "company_id" in Team._fields:
                domain = [("company_id", "in", cfg.allowed_company_ids.ids)]
            teams = Team.search(domain)
            sorted_teams = teams.sorted(
                key=lambda t: (
                    (t.name or "").lower(),
                    (t.company_id.name or "").lower() if getattr(t, "company_id", False) else "",
                    t.id,
                )
            )
            result = []
            for t in sorted_teams:
                comp = getattr(t, "company_id", False)
                label = f"{t.name} ({comp.name})" if comp and comp.name else (t.name or f"Team #{t.id}")
                result.append((str(t.id), label))
            return result
        except Exception:
            return []

    @api.model
    def _get_helpdesk_team_first_stage(self, team):
        """Return the first (lowest sequence) helpdesk.stage for team, or empty recordset."""
        if not team or "helpdesk.stage" not in self.env:
            return None
        try:
            stages = getattr(team, "stage_ids", False)
            if stages:
                return stages.sorted(key=lambda s: (getattr(s, "sequence", 0) or 0, s.id))[:1]
            Stage = self.env["helpdesk.stage"].sudo()
            if "team_ids" in Stage._fields:
                return Stage.search([("team_ids", "in", [team.id])], order="sequence asc, id asc", limit=1)
            return Stage.search([], order="sequence asc, id asc", limit=1)
        except Exception:
            return None

    def _resolve_support_ticket_team(self, company=None):
        """
        Resolve the helpdesk.team record for support tickets.
        If the chosen team belongs to another company than the delivery's company,
        prefer a same-named team in the delivery's company so company_id matches.
        """
        cfg = self.get_singleton()
        if "helpdesk.team" not in self.env or not cfg or not cfg.support_ticket_team_ref:
            return None
        try:
            team_id = int(cfg.support_ticket_team_ref)
        except (TypeError, ValueError):
            return None
        Team = self.env["helpdesk.team"].sudo()
        team = Team.browse(team_id)
        if not team.exists():
            return None
        if company and getattr(team, "company_id", False) and team.company_id.id != company.id:
            if "company_id" in Team._fields:
                same_name = Team.search([
                    ("name", "=", team.name),
                    ("company_id", "=", company.id),
                ], limit=1)
                if same_name:
                    return same_name
        return team

    @api.depends(
        "validate_only_on_monta_shipped",
        "bun_import_enable",
        "portal_import_enable",
        "inbound_receipt_sync_enable",
    )
    def _compute_monta_stock_sync_conflict_warning(self):
        has_stock_sync_field = "stock_sync_enabled" in self._fields
        for rec in self:
            stock_sync_on = (
                bool(getattr(rec, "stock_sync_enabled", False))
                if has_stock_sync_field
                else False
            )
            booking_on = bool(
                rec.validate_only_on_monta_shipped
                or rec.bun_import_enable
                or rec.portal_import_enable
                or rec.inbound_receipt_sync_enable
            )
            rec.monta_stock_sync_conflict_warning = stock_sync_on and booking_on

    @api.depends("support_ticket_team_ref")
    def _compute_support_ticket_team_warnings(self):
        has_helpdesk = ("helpdesk.ticket" in self.env) and ("helpdesk.team" in self.env)
        for rec in self:
            rec.support_ticket_helpdesk_available = has_helpdesk
            warning = False
            if has_helpdesk and rec.support_ticket_team_ref:
                team = rec._resolve_support_ticket_team()
                if team:
                    first_stage = rec._get_helpdesk_team_first_stage(team)
                    tmpl = getattr(first_stage, "template_id", False) if first_stage else False
                    if tmpl:
                        extra = ""
                        email_to = (getattr(tmpl, "email_to", "") or "").strip()
                        if email_to and "{{" not in email_to and "${" not in email_to:
                            extra = f" Static email_to detected ({email_to})."
                        warning = (
                            f"First stage '{first_stage.name}' has email template '{tmpl.name}'. "
                            f"Monta suppresses stage emails and sets no customer/followers on tickets, "
                            f"but verify no custom automation sends emails on this team.{extra}"
                        )
            rec.support_ticket_stage_template_warning = warning

    def notify_settings_alert(self, kind_key, subject, body_text, target_record=None, throttle_hours=4):
        """
        Send ONE deduplicated internal alert for Monta credential/configuration issues
        (HTTP 401/403, Code 2 invalid origin, instance URL guard, missing config).
        Throttled per kind_key so a batch of 100 orders sends one alert, never 100.
        """
        cfg = self.get_singleton()
        now = fields.Datetime.now()
        last_at = cfg.last_auth_alert_at
        last_kind = (cfg.last_auth_alert_kind or "").strip()
        if (
            last_at
            and last_kind == (kind_key or "")
            and (now - last_at) < timedelta(hours=max(1, int(throttle_hours or 4)))
        ):
            return False

        cfg.sudo().write({
            "last_auth_alert_at": now,
            "last_auth_alert_kind": kind_key or "settings_error",
        })
        cfg.notify_alert(subject=subject, body_text=body_text, target_record=target_record)
        return True

    def clear_settings_alert(self):
        """Reset settings/auth alert throttle once Monta accepts a push again."""
        cfg = self.get_singleton()
        if cfg and (cfg.last_auth_alert_at or cfg.last_auth_alert_kind):
            cfg.sudo().write({
                "last_auth_alert_at": False,
                "last_auth_alert_kind": False,
            })
        return True

    def _monta_internal_alert_users(self):
        """Return only active internal Odoo users from alert_user_ids (never portal/customer users)."""
        cfg = self.get_singleton()
        users = cfg.alert_user_ids
        if not users:
            return users
        return users.filtered(
            lambda u: bool(getattr(u, "active", True))
            and not bool(getattr(u, "share", False))
            and (not hasattr(u, "has_group") or u.has_group("base.group_user"))
        )

    def notify_alert(self, subject, body_text, target_record=None):
        """
        Send non-blocking alert notifications (Odoo Todo activities + optional email)
        to configured internal Supply Chain / Finance recipients. Never auto-adjusts stock,
        never notifies portal/customer users.
        """
        cfg = self.get_singleton()
        from odoo.tools import html_escape

        internal_users = cfg._monta_internal_alert_users()

        # 1. Create mail.activity on target_record if it inherits mail.activity.mixin
        if target_record and hasattr(target_record, "activity_schedule") and internal_users:
            for user in internal_users:
                try:
                    with self.env.cr.savepoint():
                        existing = self.env["mail.activity"].sudo().search([
                            ("res_model", "=", target_record._name),
                            ("res_id", "=", target_record.id),
                            ("user_id", "=", user.id),
                            ("summary", "=", subject[:120]),
                        ], limit=1)
                        if not existing:
                            target_record.sudo().activity_schedule(
                                "mail.mail_activity_data_todo",
                                user_id=user.id,
                                summary=subject[:120],
                                note=f"<p>{html_escape(body_text or '')}</p>",
                            )
                except Exception:
                    pass
        elif target_record and hasattr(target_record, "message_post"):
            try:
                with self.env.cr.savepoint():
                    partner_ids = internal_users.mapped("partner_id").ids if internal_users else []
                    target_record.sudo().message_post(
                        body=Markup("⚠️ <b>{}</b><br/>{}").format(subject or "", body_text or ""),
                        partner_ids=partner_ids,
                        subtype_xmlid="mail.mt_note",
                    )
            except Exception:
                pass

        # 2. Existing outbound email to internal alert users + configured alert_emails
        emails_raw = (cfg.alert_emails or "").strip()
        user_emails = [u.email.strip() for u in internal_users if u.email and u.email.strip()]
        extra_emails = [e.strip() for e in emails_raw.split(",") if e.strip()]
        all_emails = sorted(set(user_emails + extra_emails))
        if all_emails and "mail.mail" in self.env:
            try:
                with self.env.cr.savepoint():
                    self.env["mail.mail"].sudo().create({
                        "subject": f"[Monta Alert] {subject}",
                        "email_to": ",".join(all_emails),
                        "body_html": f"<p><strong>{html_escape(subject)}</strong></p><pre>{html_escape(body_text or '')}</pre>",
                    })
            except Exception:
                pass
        return True

    def action_auto_assign_primary_skus(self):
        """
        Mark unambiguous 1-to-1 active storable products in the target company as
        monta_primary=True, and log any duplicate SKUs for manual selection.
        """
        self.ensure_one()
        from collections import defaultdict
        from ..utils.sku import resolve_sku

        company = self.allowed_company_ids[:1] or self.env.company
        Product = self.env["product.product"].sudo()
        products = Product.search([
            ("active", "=", True),
            ("company_id", "in", [company.id, False]),
        ]).filtered(Product._is_eligible_monta_stock_product)

        by_sku = defaultdict(list)
        for p in products:
            sku, _src = resolve_sku(p, env=self.env, allow_synthetic=False)
            if sku:
                by_sku[sku].append(p)

        assigned = 0
        duplicates = []
        for sku, prods in sorted(by_sku.items()):
            if any(p.monta_primary for p in prods):
                continue
            if len(prods) == 1:
                prods[0].write({"monta_primary": True})
                assigned += 1
            else:
                comp_only = [p for p in prods if p.company_id.id == company.id]
                if len(comp_only) == 1:
                    comp_only[0].write({"monta_primary": True})
                    assigned += 1
                else:
                    duplicates.append({"sku": sku, "product_ids": [p.id for p in prods]})

        self.env["monta.sale.log"].sudo().log_event(
            name=f"Auto-Assign Primary SKUs: {assigned} marked, {len(duplicates)} duplicate SKUs",
            payload={"company": company.display_name, "assigned": assigned, "duplicates": duplicates},
            level="error" if duplicates else "info",
            category="sku_matching",
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Primary Monta SKUs Updated"),
                "message": _(
                    "Marked %(assigned)d unambiguous SKUs as Primary. %(dups)d duplicate SKUs require manual choice (see Monta Logs).",
                    assigned=assigned,
                    dups=len(duplicates),
                ),
                "type": "warning" if duplicates else "success",
                "sticky": bool(duplicates),
            },
        }

    # -------------------------
    # Shared HTTP 429 rate-limit coordination across background jobs
    # -------------------------
    _RATE_LIMIT_PARAM_KEY = "monta.rate_limit_until"
    _RATE_LIMIT_DEFAULT_SECONDS = 30
    _RATE_LIMIT_MAX_SECONDS = 60

    @api.model
    def _monta_in_test_mode(self):
        return (
            bool(getattr(threading.current_thread(), "testing", False))
            or bool(self.env.registry.in_test_mode())
            or bool(tools.config.get("test_enable"))
            or bool(self.env.context.get("monta_no_commit"))
        )

    def _compute_rate_limit_until(self):
        until_dt = self.get_rate_limit_until()
        for rec in self:
            rec.rate_limit_until = until_dt

    @api.model
    def _monta_is_serialization_failure(self, exc):
        pgcode = getattr(exc, "pgcode", None)
        if pgcode == "40001":
            return True
        return "could not serialize access" in str(exc or "").lower()

    @api.model
    def _monta_write_config_safe(self, vals, allow_commit=True, max_retries=3):
        """
        Safely write cursor/state fields onto monta.config from a background job:
          - In test mode or when allow_commit=False: writes normally in current transaction.
          - In production (allow_commit=True): commits prior work first, writes vals,
            and commits immediately. On PostgreSQL SerializationFailure (40001), rolls back
            and retries up to max_retries (3) times.
        """
        if not vals:
            return True
        if not allow_commit or self._monta_in_test_mode():
            cfg = self.sudo().get_singleton()
            cfg.sudo().write(vals)
            return True

        self.env.cr.commit()
        retries = max(1, int(max_retries or 3))
        for attempt in range(1, retries + 1):
            try:
                cfg = self.sudo().get_singleton()
                cfg.sudo().write(vals)
                self.env.cr.commit()
                return True
            except Exception as exc:
                self.env.cr.rollback()
                if self._monta_is_serialization_failure(exc) and attempt < retries:
                    _logger.warning(
                        "[Monta Config] SerializationFailure writing %s (attempt %d/%d); retrying.",
                        sorted(vals.keys()), attempt, retries,
                    )
                    continue
                raise
        return False

    @api.model
    def set_rate_limit_until(self, seconds=None, until_dt=None):
        """
        Save a shared HTTP 429 'wait until' timestamp ONLY in ir.config_parameter
        'monta.rate_limit_until' (never writes monta.config).
        In production (outside tests): uses a short second cursor with
        SET LOCAL lock_timeout = '2s' and NEVER falls back to writing in the main
        transaction (if the second cursor fails, logs a warning and continues).
        """
        now = fields.Datetime.now()
        if until_dt is not None:
            target = fields.Datetime.from_string(until_dt) if isinstance(until_dt, str) else until_dt
        else:
            try:
                sec = float(seconds) if seconds is not None else float(self._RATE_LIMIT_DEFAULT_SECONDS)
            except (TypeError, ValueError):
                sec = float(self._RATE_LIMIT_DEFAULT_SECONDS)
            sec = max(1.0, min(float(self._RATE_LIMIT_MAX_SECONDS), sec))
            target = now + timedelta(seconds=sec)

        if not target or target <= now:
            return False

        if self._monta_in_test_mode():
            ICP = self.env["ir.config_parameter"].sudo()
            existing_raw = ICP.get_param(self._RATE_LIMIT_PARAM_KEY)
            existing_dt = False
            if existing_raw:
                try:
                    existing_dt = fields.Datetime.from_string(existing_raw)
                except Exception:
                    existing_dt = False
            final_dt = max(target, existing_dt) if existing_dt else target
            ICP.set_param(self._RATE_LIMIT_PARAM_KEY, fields.Datetime.to_string(final_dt))
            return final_dt

        try:
            with self.env.registry.cursor() as rl_cr:
                rl_cr.execute("SET LOCAL lock_timeout = '2s'")
                rl_cr.execute(
                    "SELECT value FROM ir_config_parameter WHERE key = %s FOR UPDATE",
                    (self._RATE_LIMIT_PARAM_KEY,),
                )
                row = rl_cr.fetchone()
                existing_dt = False
                if row and row[0]:
                    try:
                        existing_dt = fields.Datetime.from_string(row[0])
                    except Exception:
                        existing_dt = False
                final_dt = max(target, existing_dt) if existing_dt else target
                final_str = fields.Datetime.to_string(final_dt)
                if row is not None:
                    rl_cr.execute(
                        "UPDATE ir_config_parameter SET value = %s, write_date = NOW() WHERE key = %s",
                        (final_str, self._RATE_LIMIT_PARAM_KEY),
                    )
                else:
                    rl_cr.execute(
                        "INSERT INTO ir_config_parameter (key, value, create_uid, write_uid, create_date, write_date) "
                        "VALUES (%s, %s, %s, %s, NOW(), NOW()) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, write_date = NOW()",
                        (self._RATE_LIMIT_PARAM_KEY, final_str, SUPERUSER_ID, SUPERUSER_ID),
                    )
                rl_cr.commit()
                return final_dt
        except Exception as exc:
            _logger.warning(
                "[Monta Rate Limit] Could not update shared %s via second cursor (continuing without main-tx write): %s",
                self._RATE_LIMIT_PARAM_KEY, exc,
            )
            return False

    @api.model
    def get_rate_limit_until(self, now=None):
        """Return the shared HTTP 429 wait-until UTC datetime from ir.config_parameter if still in the future, else False."""
        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)

        raw = None
        if not self._monta_in_test_mode():
            try:
                with self.env.registry.cursor() as rl_cr:
                    rl_cr.execute("SET LOCAL lock_timeout = '2s'")
                    rl_cr.execute(
                        "SELECT value FROM ir_config_parameter WHERE key = %s LIMIT 1",
                        (self._RATE_LIMIT_PARAM_KEY,),
                    )
                    row = rl_cr.fetchone()
                    raw = row[0] if row else None
            except Exception:
                raw = None

        if raw is None:
            raw = self.env["ir.config_parameter"].sudo().get_param(self._RATE_LIMIT_PARAM_KEY)

        dt = False
        if raw:
            try:
                dt = fields.Datetime.from_string(raw)
            except Exception:
                dt = False

        if dt and dt > now:
            return dt
        return False

    @api.model
    def is_rate_limited(self, now=None):
        """Return True iff the shared HTTP 429 cooldown is currently active."""
        return bool(self.get_rate_limit_until(now=now))

    @api.model
    def clear_rate_limit_until(self):
        if self._monta_in_test_mode():
            self.env["ir.config_parameter"].sudo().set_param(self._RATE_LIMIT_PARAM_KEY, "")
            return True
        try:
            with self.env.registry.cursor() as rl_cr:
                rl_cr.execute("SET LOCAL lock_timeout = '2s'")
                rl_cr.execute(
                    "UPDATE ir_config_parameter SET value = '', write_date = NOW() WHERE key = %s",
                    (self._RATE_LIMIT_PARAM_KEY,),
                )
                rl_cr.commit()
        except Exception as exc:
            _logger.warning("[Monta Rate Limit] Could not clear %s: %s", self._RATE_LIMIT_PARAM_KEY, exc)
        return True

    def action_dry_run_bun_import(self):
        """Open a read-only dry-run preview of what BUN import would create (works even when bun_import_enable is OFF)."""
        self.ensure_one()
        return self.env["monta.outbound.import.service"].sudo().action_open_dry_run_wizard()

    def action_run_bun_import_now(self):
        """Manual trigger button in Monta Configuration to run shipped BUN / Portal outbound import."""
        self.ensure_one()
        summary = self.env["monta.outbound.import.service"].sudo().run_outbound_import()
        has_err = bool(summary.get("errors"))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Monta BUN / Outbound Import"),
                "message": _(
                    "Fetched: %(fetched)d | Created: %(created)d | Skipped (Existing): %(skipped_existing)d | Errors: %(errors)d",
                    **summary,
                ),
                "type": "warning" if has_err else "success",
                "sticky": has_err,
            },
        }

    def action_run_inbound_receipt_sync_now(self):
        """Manual trigger button in Monta Configuration to pull received Monta /inbounds."""
        self.ensure_one()
        summary = self.env["monta.inbound.receipt.service"].sudo().run_inbound_receipt_sync()
        has_err = bool(summary.get("errors"))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Monta Inbound Receipt Sync"),
                "message": _(
                    "Fetched: %(fetched)d | Booked: %(booked)d | Draft Unforecasted: %(draft_unforecasted)d | Ignored Returns: %(ignored)d | Before Start Date: %(before_start_date)d | Errors: %(errors)d",
                    **summary,
                ),
                "type": "warning" if has_err else "success",
                "sticky": has_err,
            },
        }

    def action_run_stock_diff_now(self):
        """Manual trigger button in Monta Configuration to run report-only stock drift check."""
        self.ensure_one()
        return self.env["monta.stock.diff"].action_run_check_from_ui()

    def action_cleanup_old_parcel_statuses(self):
        """Manual trigger button (Monta Admins only) to clean up 50 non-terminal parcel statuses per click."""
        self.ensure_one()
        return self.env["sale.order"].action_monta_cleanup_old_statuses(batch_limit=50)

    def action_mark_old_returns_handled(self):
        """Manual trigger button (Monta Admins only) to mark all old returned parcels without a ticket as handled."""
        self.ensure_one()
        count = self.env["stock.picking"]._monta_mark_old_returns_handled(cfg=self)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Old Returned Parcels Marked Handled"),
                "message": _(
                    "Marked %(count)d old returned parcel(s) as handled.",
                    count=count,
                ),
                "type": "success" if count else "info",
                "sticky": False,
            },
        }
