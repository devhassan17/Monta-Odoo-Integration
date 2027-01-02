# -*- coding: utf-8 -*-
import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

from html import escape as _stdlib_html_escape
from odoo import SUPERUSER_ID, api, fields, models, tools, _
try:
    from odoo.exceptions import AccessError, UserError, ValidationError
except ImportError:
    class AccessError(Exception):
        pass
    class UserError(Exception):
        pass
    class ValidationError(Exception):
        pass
try:
    from odoo.tools import html_escape
except ImportError:
    def html_escape(text):
        return _stdlib_html_escape(str(text or ""), quote=True)

from ..utils.html_markup import Markup

_logger = logging.getLogger(__name__)


def _monta_post_note_sudo(record, body, subtype_xmlid="mail.mt_note"):
    """Post an internal chatter note with sudo(), preserving the calling user as author, without aborting the tx."""
    if not record:
        return
    user = getattr(record.env, "user", None)
    user_sudo = user.sudo() if user and hasattr(user, "sudo") else user
    partner = getattr(user_sudo, "partner_id", False) if user_sudo else False
    kwargs = {"body": body}
    if subtype_xmlid:
        kwargs["subtype_xmlid"] = subtype_xmlid
    if partner and getattr(partner, "id", False):
        kwargs["author_id"] = partner.id
    try:
        with record.env.cr.savepoint():
            record.sudo().message_post(**kwargs)
    except Exception:
        _logger.exception(
            "[Monta] Failed posting internal note on %s(%s)",
            getattr(record, "_name", "record"),
            getattr(record, "id", "?"),
        )

_EXTRA_SUFFIX_RE = re.compile(r"-EXTRA(\d+)$", re.IGNORECASE)
_COPY_EXTRA_HINT = "Mark this as an extra delivery to send it again."
_DAILY_UNSHIPPED_ACTIVITY_SUMMARY = "Monta: Sent deliveries not shipped after 2 business days"
_MONTA_TICKET_ACTIVITY_SUMMARY = "Monta: New error on existing ticket"
_CANCEL_NOT_VERIFIED_MARKERS = (
    "not yet verified",
    "not verified",
    "nog niet geverifieerd",
)
_CANCEL_ALREADY_CANCELLED_MARKERS = (
    "already cancelled",
    "already canceled",
    "reeds geannuleerd",
    "al geannuleerd",
)

# Real Monta API v6 OrderInvalidReasons codes from Moyee production history (checked FIRST)
_MONTA_ERROR_CODE_MAP = {
    2: (
        "settings",
        "settings_origin",
        "Monta origin setting is invalid (Code 2).",
        "Check the 'Origin' value in Monta Configuration (this is a configuration issue, not an order error).",
    ),
    7: (
        "permanent",
        "push_postcode",
        "Invalid or missing postal code (Code 7).",
        "Check and correct the customer's postal code and country on the delivery address, then click 'Push to Monta' on the delivery.",
    ),
    9: (
        "permanent",
        "push_street",
        "Invalid or missing house number (Code 9).",
        "Check and correct the street and house number on the delivery address, then click 'Push to Monta' on the delivery.",
    ),
    16: (
        "permanent",
        "push_sku",
        "Unknown SKU in Monta (Code 16).",
        "Verify the product's Internal Reference / Monta SKU matches Monta (or fix the product on the order), then click 'Push to Monta' on the affected deliveries.",
    ),
    36: (
        "permanent",
        "push_email",
        "Invalid email address (Code 36).",
        "Check and correct the customer's email address on the contact/delivery address, then click 'Push to Monta' on the delivery.",
    ),
    38: (
        "permanent",
        "push_postcode",
        "City and postal code are equal (Code 38).",
        "Correct the city and postal code on the delivery address (both currently hold the same value), then click 'Push to Monta' on the delivery.",
    ),
}

# Field-name classification for ASP.NET {"errors": {"ConsumerDetails.InvoiceAddress.Street": [...]}} (checked SECOND)
_MONTA_FIELD_TOKEN_RULES = (
    (
        {"origin"},
        "settings",
        "settings_origin",
        "Monta origin setting is invalid.",
        "Check the 'Origin' value in Monta Configuration (this is a configuration issue, not an order error).",
    ),
    (
        {"postalcode", "postal_code", "postcode", "zip", "zipcode"},
        "permanent",
        "push_postcode",
        "Invalid or missing postal code.",
        "Check and correct the customer's postal code and country on the delivery address, then click 'Push to Monta' on the delivery.",
    ),
    (
        {"street", "housenumber", "house_number", "housenumberaddition", "city", "countrycode", "country_code", "deliveryaddress", "invoiceaddress", "address"},
        "permanent",
        "push_street",
        "Invalid or missing street / house number / address.",
        "Check and correct the street, house number, city, or country on the delivery address, then click 'Push to Monta' on the delivery.",
    ),
    (
        {"state", "statecode", "province", "region", "statename"},
        "permanent",
        "push_state",
        "Missing or invalid state/province.",
        "Fill in the state/province on the delivery address (required for this destination country), then click 'Push to Monta' on the delivery.",
    ),
    (
        {"sku", "lines", "orderlines", "orderedquantity", "product", "ean"},
        "permanent",
        "push_sku",
        "Unknown or missing product SKU.",
        "Verify the product's Internal Reference / Monta SKU matches Monta (or fix the product on the order), then click 'Push to Monta' on the affected deliveries.",
    ),
    (
        {"emailaddress", "email"},
        "permanent",
        "push_email",
        "Invalid or missing email address.",
        "Check and correct the customer's email address on the contact/delivery address, then click 'Push to Monta' on the delivery.",
    ),
    (
        {"phonenumber", "phone", "firstname", "lastname", "consumerdetails", "shippercode", "shippercodes", "shipperoptions", "currency"},
        "permanent",
        "push_data",
        "Invalid customer or shipping data.",
        "Review the customer details and shipping options on the order/delivery, fix the invalid value, and click 'Push to Monta'.",
    ),
)

# Whole-word message fallback rules (checked THIRD — strictly \b word boundaries so 'state' never matches 'status')
_MONTA_MESSAGE_WORD_RULES = (
    (
        re.compile(r"\b(?:invalid\s+origin|unknown\s+origin|origin\s+(?:is\s+)?(?:invalid|not\s+found|unknown|required))\b", re.IGNORECASE),
        "settings",
        "settings_origin",
        "Monta origin setting is invalid.",
        "Check the 'Origin' value in Monta Configuration (this is a configuration issue, not an order error).",
    ),
    (
        re.compile(r"\b(?:postal\s*code|postcode|zip\s*code|zipcode|zip)\b", re.IGNORECASE),
        "permanent",
        "push_postcode",
        "Invalid or missing postal code.",
        "Check and correct the customer's postal code and country on the delivery address, then click 'Push to Monta' on the delivery.",
    ),
    (
        re.compile(r"\b(?:not\s+a\s+whole\s+number|non-whole|unit\s+of\s+measure)\b", re.IGNORECASE),
        "permanent",
        "push_uom",
        "Product quantity is not a whole number in the product's unit of measure.",
        "Check the product's unit of measure and kit/BoM line unit, fix the quantity or unit, then click 'Push to Monta' on the delivery.",
    ),
    (
        re.compile(r"\b(?:sku|unknown\s+product|product\s+not\s+found|product\s+does\s+not\s+exist|onbekend\s+product|artikel|ean|order\s*lines?|orderedquantity|missing\s+a\s+real\s+sku|no\s+resolvable\s+components)\b", re.IGNORECASE),
        "permanent",
        "push_sku",
        "Unknown or missing product SKU.",
        "Verify the product's Internal Reference / Monta SKU matches Monta (or fix the product on the order), then click 'Push to Monta' on the affected deliveries.",
    ),
    (
        re.compile(r"\b(?:state|state\s*code|province|provincie|region)\b", re.IGNORECASE),
        "permanent",
        "push_state",
        "Missing or invalid state/province.",
        "Fill in the state/province on the delivery address (required for this destination country), then click 'Push to Monta' on the delivery.",
    ),
    (
        re.compile(r"\b(?:street|straat|house\s*number|huisnummer|city|plaats|woonplaats|country\s*code|delivery\s*address|invoice\s*address|adres)\b", re.IGNORECASE),
        "permanent",
        "push_street",
        "Invalid or missing street / house number / address.",
        "Check and correct the street, house number, city, or country on the delivery address, then click 'Push to Monta' on the delivery.",
    ),
    (
        re.compile(r"\b(?:e-?mail(?:\s*address)?)\b", re.IGNORECASE),
        "permanent",
        "push_email",
        "Invalid or missing email address.",
        "Check and correct the customer's email address on the contact/delivery address, then click 'Push to Monta' on the delivery.",
    ),
    (
        re.compile(r"\b(?:phone\s*number|first\s*name|last\s*name|consumer\s*details|shipper\s*code|shipper\s*option|pickup\s*point|currency)\b", re.IGNORECASE),
        "permanent",
        "push_data",
        "Invalid customer or shipping data.",
        "Review the customer details and shipping options on the order/delivery, fix the invalid value, and click 'Push to Monta'.",
    ),
)

_SKU_EXTRACT_PATTERNS = (
    re.compile(r"\bsku\s*(?:is|=|:)?\s*['\"`]?([A-Za-z0-9][A-Za-z0-9_./-]{1,60})['\"`]?", re.IGNORECASE),
    re.compile(r"\b(?:product|material|artikel)\s+(?:with\s+sku\s+)?['\"`]([A-Za-z0-9][A-Za-z0-9_./-]{1,60})['\"`]", re.IGNORECASE),
    re.compile(r"['\"`]([A-Za-z0-9][A-Za-z0-9_./-]{1,60})['\"`]\s+(?:not\s+found|does\s+not\s+exist|is\s+unknown|is\s+invalid)", re.IGNORECASE),
)
_SKU_STOPWORDS = frozenset({
    "sku", "is", "not", "found", "unknown", "invalid", "missing", "required",
    "product", "does", "exist", "the", "a", "an", "for", "with", "in", "on", "of", "to",
})


def _monta_lock_key_int64(tag, value):
    raw = f"{tag}:{value}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big", signed=True)


class StockPicking(models.Model):
    _inherit = "stock.picking"

    monta_pushed = fields.Boolean(string="Pushed to Monta", default=False, copy=False)
    monta_webshop_order_id = fields.Char(string="Monta Webshop Order ID", copy=False, index=True)
    monta_last_push = fields.Datetime(string="Monta Last Push", copy=False, index=True)
    monta_cancel_state = fields.Selection(
        selection=[
            ("none", "Not Cancelled"),
            ("pending", "Waiting for Cancel in Monta"),
            ("cancelled", "Cancelled in Monta"),
            ("refused", "Cancel Refused by Monta"),
        ],
        string="Monta Cancel State",
        default="none",
        copy=False,
        index=True,
    )
    monta_cancel_error = fields.Text(
        string="Monta Cancel Error",
        copy=False,
    )
    monta_cancel_requested_at = fields.Datetime(
        string="Monta Cancel Requested At",
        copy=False,
    )
    monta_last_stock_alert_date = fields.Date(
        string="Last Monta Low-Stock Alert Date",
        copy=False,
    )
    monta_renewal_invoice_id = fields.Many2one(
        comodel_name="account.move",
        string="Monta Renewal Invoice",
        copy=False,
        index=True,
        ondelete="set null",
    )
    monta_renewal_period_start = fields.Date(
        string="Monta Renewal Period Start",
        copy=False,
        index=True,
    )
    monta_is_extra_delivery = fields.Boolean(
        string="Extra Monta Delivery (-EXTRA)",
        default=False,
        copy=False,
        help="Check this to send an additional manual delivery with a unique -EXTRA number.",
    )
    monta_mollie_payment_id = fields.Char(
        string="Mollie Payment ID",
        copy=False,
        index=True,
        help="Mollie payment ID (or checkout transaction reference) that authorized this delivery.",
    )
    monta_push_state = fields.Selection(
        selection=[
            ("none", "Not Queued"),
            ("pending", "Pending Push"),
            ("sent", "Sent"),
            ("error", "Error"),
        ],
        string="Monta Push State",
        default="none",
        copy=False,
        index=True,
    )
    monta_push_queued_at = fields.Datetime(
        string="Monta Push Queued At",
        copy=False,
        index=True,
    )
    monta_push_error = fields.Text(
        string="Monta Push Error",
        copy=False,
    )
    monta_push_attempts = fields.Integer(
        string="Monta Pending Push Attempts",
        default=0,
        copy=False,
    )
    monta_push_next_retry_at = fields.Datetime(
        string="Monta Next Pending Retry At",
        copy=False,
        index=True,
    )
    monta_push_last_error_kind = fields.Char(
        string="Monta Last Pending Error Kind",
        copy=False,
    )
    monta_push_first_failed_at = fields.Datetime(
        string="Monta Push First Failed At",
        copy=False,
        index=True,
    )
    monta_push_needs_get_check = fields.Boolean(
        string="Monta Push Needs GET Check",
        default=False,
        copy=False,
    )
    monta_ticket_id = fields.Integer(
        string="Monta Support Ticket ID",
        copy=False,
        index=True,
    )
    monta_ticket_ref = fields.Char(
        string="Monta Support Ticket",
        copy=False,
    )
    monta_ticket_kind = fields.Char(
        string="Monta Ticket Kind",
        copy=False,
    )
    monta_ticket_sku = fields.Char(
        string="Monta Ticket SKU",
        copy=False,
        index=True,
    )
    monta_ticket_last_reason = fields.Text(
        string="Monta Ticket Last Reason",
        copy=False,
    )
    monta_address_warning_flags = fields.Char(
        string="Monta Address Warning Flags",
        copy=False,
    )
    monta_address_error_alert_key = fields.Char(
        string="Monta Address Error Alert Key",
        copy=False,
    )
    monta_renewal_check_note_key = fields.Char(
        string="Monta Renewal Check Note Key",
        copy=False,
    )
    monta_returned_at = fields.Datetime(
        string="Returned Detected At",
        copy=False,
        index=True,
        readonly=True,
    )
    monta_return_ticket_id = fields.Integer(
        string="Monta Return Ticket ID",
        copy=False,
        index=True,
    )
    monta_return_ticket_ref = fields.Char(
        string="Return Ticket",
        copy=False,
        readonly=True,
    )
    monta_return_ticket_error = fields.Char(
        string="Return Ticket Status",
        copy=False,
        readonly=True,
    )
    monta_return_notified = fields.Boolean(
        string="Monta Return Alert Sent",
        default=False,
        copy=False,
    )
    monta_return_handled = fields.Boolean(
        string="Handled",
        default=False,
        copy=False,
        index=True,
    )
    monta_return_handled_by = fields.Many2one(
        comodel_name="res.users",
        string="Handled By",
        copy=False,
        readonly=True,
    )
    monta_return_handled_at = fields.Datetime(
        string="Handled At",
        copy=False,
        readonly=True,
    )
    monta_return_reopened_delivered = fields.Boolean(
        string="Later Delivered",
        default=False,
        copy=False,
        index=True,
    )
    monta_bun_import = fields.Boolean(
        string="Imported from Monta (BUN/Portal)",
        default=False,
        copy=False,
        index=True,
    )
    monta_allow_reimport = fields.Boolean(
        string="Allow Re-Import from Monta",
        default=False,
        copy=False,
        help="Set temporarily by a Monta Admin via 'Import again' on a cancelled BUN/Portal delivery.",
    )
    monta_eorder_guid = fields.Char(string="Monta Eorder GUID", copy=False, index=True)
    monta_eorder_id = fields.Integer(string="Monta Eorder ID", copy=False, index=True)

    monta_status = fields.Char(string="Monta Status", copy=False, index=True)
    monta_status_code = fields.Char(string="Monta Status Code", copy=False)
    monta_track_trace = fields.Char(string="Monta Track & Trace", copy=False)
    monta_delivery_date = fields.Date(string="Monta Delivery Date", copy=False)
    monta_shipped_at = fields.Datetime(
        string="Monta Shipped Timestamp",
        copy=False,
        index=True,
        help="Exact timestamp when Monta reported this order as Shipped.",
    )
    monta_confirm_error = fields.Text(
        string="Last Monta Confirmation Error",
        copy=False,
    )
    monta_waiting_for_lot = fields.Boolean(
        string="Waiting for Lot Number",
        default=False,
        copy=False,
        index=True,
    )
    monta_waiting_lot_message = fields.Text(
        string="Waiting for Lot Message",
        copy=False,
    )
    monta_lot_note_posted = fields.Boolean(
        string="Monta Lot Note Posted",
        default=False,
        copy=False,
    )
    monta_lot_note_last_body = fields.Char(
        string="Last Monta Lot Note",
        copy=False,
    )
    monta_waiting_target_qty_json = fields.Text(
        string="Monta Waiting Target Quantities (JSON)",
        copy=False,
    )
    monta_inbound_expected_qty_json = fields.Text(
        string="Monta Reported Receipt Quantities (JSON)",
        copy=False,
    )
    monta_inbound_receipt_dt = fields.Datetime(
        string="Monta Inbound Receipt Timestamp",
        copy=False,
    )
    monta_lot_source = fields.Selection(
        selection=[
            ("person", "Person"),
            ("odoo", "Odoo (Auto-Reserved)"),
        ],
        string="Lot Number Source",
        copy=False,
        index=True,
    )
    monta_odoo_lot_note_posted = fields.Boolean(
        string="Monta Odoo-Lot Note Posted",
        default=False,
        copy=False,
    )
    monta_over_delivery = fields.Boolean(
        string="Monta Over-Delivery Flagged",
        default=False,
        copy=False,
        index=True,
    )
    monta_unforecasted_inbound = fields.Boolean(
        string="Unforecasted Monta Inbound",
        default=False,
        copy=False,
        index=True,
    )
    monta_sent_lines_json = fields.Text(
        string="Monta Sent Lines (JSON)",
        copy=False,
        help="Exact SKU and quantity map sent to Monta when this delivery became sent.",
    )
    monta_actual_lines_json = fields.Text(
        string="Monta Actual Lines (JSON)",
        copy=False,
        help="Latest SKU and quantity map reported by Monta (shipped colli or order lines).",
    )
    monta_actual_lines_from_colli = fields.Boolean(
        string="Monta Actual Lines From Shipped Colli",
        default=False,
        copy=False,
    )
    monta_order_changed = fields.Boolean(
        string="Changed in Monta",
        default=False,
        copy=False,
        index=True,
        help="True when Monta's order lines or shipped products differ from the lines sent by Odoo.",
    )
    monta_order_changed_summary = fields.Text(
        string="Monta Order Changes",
        copy=False,
        readonly=True,
    )
    monta_order_changed_at = fields.Datetime(
        string="Change Detected At",
        copy=False,
        readonly=True,
        index=True,
    )
    monta_order_changed_note_sig = fields.Char(
        string="Monta Order Change Note Signature",
        copy=False,
    )
    monta_sent_weight_kg = fields.Float(
        string="Sent Weight (kg)",
        digits=(10, 3),
        copy=False,
        readonly=True,
    )
    monta_actual_weight_kg = fields.Float(
        string="Monta Weight (kg)",
        digits=(10, 3),
        copy=False,
        readonly=True,
    )
    monta_weight_diff_kg = fields.Float(
        string="Weight Diff (kg)",
        digits=(10, 3),
        copy=False,
        readonly=True,
    )
    monta_weight_unknown = fields.Boolean(
        string="Weight Unknown",
        default=False,
        copy=False,
        readonly=True,
    )
    monta_weight_diff_display = fields.Char(
        string="Weight Diff",
        copy=False,
        readonly=True,
    )
    monta_block_auto_push_backorder = fields.Boolean(
        string="Monta Shipped-Close Backorder (Do Not Push)",
        default=False,
        copy=False,
        index=True,
        help="Set automatically on backorders created when closing a Monta-shipped or Monta-changed delivery. "
             "Cannot be pushed via normal buttons or jobs; only via Extra Monta Delivery (-EXTRA).",
    )
    is_monta_managed_receipt = fields.Boolean(
        string="Is Monta/IN Managed Receipt",
        compute="_compute_monta_receipt_flags",
    )
    monta_days_overdue = fields.Integer(
        string="Days Past Scheduled Date",
        compute="_compute_monta_receipt_flags",
    )
    monta_hours_open_since_shipped = fields.Float(
        string="Hours Open Since Monta Shipped",
        compute="_compute_monta_receipt_flags",
        digits=(10, 1),
    )

    def write(self, vals):
        if "monta_return_handled" in vals:
            if not self._monta_user_can_handle_returns():
                raise AccessError(_("Only internal users can mark returned parcels as handled."))
            vals = dict(vals)
            if vals.get("monta_return_handled"):
                if "monta_return_handled_by" not in vals:
                    vals["monta_return_handled_by"] = self.env.user.id if getattr(self.env, "user", False) else False
                if "monta_return_handled_at" not in vals:
                    vals["monta_return_handled_at"] = fields.Datetime.now()
            else:
                if "monta_return_handled_by" not in vals:
                    vals["monta_return_handled_by"] = False
                if "monta_return_handled_at" not in vals:
                    vals["monta_return_handled_at"] = False
        return super(StockPicking, self).write(vals)

    def _monta_user_can_handle_returns(self):
        if hasattr(self.env, "is_superuser") and self.env.is_superuser():
            return True
        user = getattr(self.env, "user", None)
        if not user or not hasattr(user, "has_group"):
            return True
        if bool(getattr(user, "share", False)):
            return False
        return bool(user.has_group("base.group_user"))

    def _compute_monta_receipt_flags(self):
        cfg = self.env["monta.config"].sudo().get_singleton()
        monta_loc = cfg.bun_location_id if cfg else self.env["stock.location"]
        monta_in_type = cfg.inbound_picking_type_id if cfg else self.env["stock.picking.type"]
        now = fields.Datetime.now()

        monta_loc_ids = set()
        if monta_loc:
            monta_loc_ids = set(
                self.env["stock.location"].sudo().search([("id", "child_of", monta_loc.id)]).ids
            )

        for p in self:
            is_managed = False
            if p.picking_type_code == "incoming":
                if monta_in_type and p.picking_type_id.id == monta_in_type.id:
                    is_managed = True
                elif monta_loc_ids and p.location_dest_id.id in monta_loc_ids:
                    is_managed = True
                elif p.picking_type_id and "monta" in (p.picking_type_id.warehouse_id.name or "").lower():
                    is_managed = True
            p.is_monta_managed_receipt = is_managed

            if p.scheduled_date and p.state not in ("done", "cancel") and p.scheduled_date < now:
                p.monta_days_overdue = max(0, (now - p.scheduled_date).days)
            else:
                p.monta_days_overdue = 0

            if p.state not in ("done", "cancel") and p.monta_shipped_at and p.monta_shipped_at < now:
                p.monta_hours_open_since_shipped = round((now - p.monta_shipped_at).total_seconds() / 3600.0, 1)
            elif p.state not in ("done", "cancel") and "shipped" in (p.monta_status or "").lower() and p.write_date and p.write_date < now:
                p.monta_hours_open_since_shipped = round((now - p.write_date).total_seconds() / 3600.0, 1)
            else:
                p.monta_hours_open_since_shipped = 0.0

    def action_assign(self):
        return super(StockPicking, self.with_context(monta_odoo_auto_assign=True)).action_assign()

    def _create_backorder(self):
        bun_parents = self.filtered(
            lambda p: getattr(p, "monta_bun_import", False)
            or (p.sale_id and getattr(p.sale_id, "monta_bun_import", False))
        )
        ctx_self = self.with_context(monta_skip_push=True) if bun_parents else self
        backorders = super(StockPicking, ctx_self)._create_backorder()
        for bo in backorders:
            parent = getattr(bo, "backorder_id", False)
            if not parent:
                continue
            is_bun_parent = bool(
                getattr(parent, "monta_bun_import", False)
                or (parent.sale_id and getattr(parent.sale_id, "monta_bun_import", False))
            )
            if is_bun_parent and not getattr(bo, "monta_bun_import", False):
                bo.sudo().write({"monta_bun_import": True})
            should_block = bool(
                self.env.context.get("monta_automated_close")
                or self.env.context.get("monta_mark_backorder_not_pushable")
                or getattr(parent, "monta_order_changed", False)
            )
            if should_block and not getattr(bo, "monta_block_auto_push_backorder", False):
                bo.sudo().write({"monta_block_auto_push_backorder": True})
        return backorders

    def _monta_check_inbound_manual_quantities_at_validate(self):
        """
        Adjustment 5: When inbound_restrict_manual_edit is ON and a regular user
        validates a waiting-for-lot Monta/IN receipt, allow it ONLY if the total
        received quantity per product matches what Monta reported (and no product
        was added/changed).
        """
        self.ensure_one()
        raw_expected = (self.monta_inbound_expected_qty_json or "").strip()
        if not raw_expected:
            raise UserError(
                _(
                    "Monta/IN receipt '%s' has no recorded Monta quantities. "
                    "Manual validation requires the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                )
                % self.name
            )
        try:
            expected_raw_map = json.loads(raw_expected) or {}
        except Exception:
            expected_raw_map = {}

        expected_by_pid = {int(k): float(v or 0.0) for k, v in expected_raw_map.items()}
        actual_by_pid = {}
        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        for move in active_moves:
            pid = move.product_id.id
            if move.move_line_ids:
                qty = sum(float(getattr(ml, "quantity", 0.0) or 0.0) for ml in move.move_line_ids)
            else:
                qty = float(getattr(move, "quantity", 0.0) or 0.0)
            qty_prod = self._monta_convert_qty_between_uoms(
                qty, getattr(move, "product_uom", False), getattr(move.product_id, "uom_id", False)
            )
            actual_by_pid[pid] = actual_by_pid.get(pid, 0.0) + qty_prod

        all_pids = set(expected_by_pid.keys()) | set(actual_by_pid.keys())
        mismatches = []
        Product = self.env["product.product"].sudo()
        for pid in sorted(all_pids):
            exp_q = float(expected_by_pid.get(pid, 0.0))
            act_q = float(actual_by_pid.get(pid, 0.0))
            if abs(act_q - exp_q) > 1e-6:
                prod = Product.browse(pid)
                pname = prod.display_name if prod.exists() else f"Product #{pid}"
                mismatches.append(f"{pname}: entered {self._monta_format_qty(act_q)}, Monta reported {self._monta_format_qty(exp_q)}")

        if mismatches:
            raise UserError(
                _(
                    "Cannot validate Monta/IN receipt '%(name)s': received quantities must match what Monta reported "
                    "(%(diff)s). Changing quantities or products requires the "
                    "'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group.",
                    name=self.name,
                    diff="; ".join(mismatches),
                )
            )

    def button_validate(self):
        if not self.env.context.get("monta_automated_inbound") and not self.env.is_superuser():
            cfg = self.env["monta.config"].sudo().get_singleton()
            if cfg and cfg.inbound_receipt_sync_enable and cfg.inbound_restrict_manual_edit:
                managed_in = self.filtered(lambda p: p.is_monta_managed_receipt)
                if managed_in:
                    has_override = self.env.user.has_group(
                        "Monta-Odoo-Integration.group_monta_manual_receipt_override"
                    )
                    if not has_override:
                        non_lot_waiting = managed_in.filtered(lambda p: not p.monta_waiting_for_lot)
                        if non_lot_waiting:
                            raise UserError(
                                _(
                                    "Monta/IN receipt '%s' is validated automatically when Monta reports received inbounds. "
                                    "Manual validation requires the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                                )
                                % ", ".join(non_lot_waiting.mapped("name"))
                            )
                        for p in managed_in:
                            p._monta_check_inbound_manual_quantities_at_validate()
                        self.env["monta.sale.log"].sudo().log_event(
                            name=f"Manual Lot Validation on Monta/IN Receipt ({', '.join(managed_in.mapped('name'))})",
                            payload={"user": self.env.user.login, "pickings": managed_in.mapped("name")},
                            level="info",
                            picking=managed_in[:1],
                            category="manual_receipt_lot_validate",
                        )
                    else:
                        self.env["monta.sale.log"].sudo().log_event(
                            name=f"Manual Override Validation on Monta/IN Receipt ({', '.join(managed_in.mapped('name'))})",
                            payload={"user": self.env.user.login, "pickings": managed_in.mapped("name")},
                            level="info",
                            picking=managed_in[:1],
                            category="manual_receipt_override",
                        )

        pre_state = {
            p.id: {
                "was_waiting": bool(getattr(p, "monta_waiting_for_lot", False)),
                "shipped_at": getattr(p, "monta_shipped_at", False),
                "receipt_dt": getattr(p, "monta_inbound_receipt_dt", False),
            }
            for p in self
        }
        res = super(StockPicking, self).button_validate()
        for p in self:
            if p.state != "done":
                continue
            info = pre_state.get(p.id) or {}
            p._monta_record_lot_source_on_done()
            # Adjustment 4: Manual Validate of outgoing delivery that waited for a lot uses monta_shipped_at
            if (
                p.picking_type_code == "outgoing"
                and info.get("was_waiting")
                and info.get("shipped_at")
                and not self.env.context.get("monta_automated_close")
            ):
                p._monta_backdate_done_picking(info["shipped_at"])
            elif (
                p.picking_type_code == "incoming"
                and info.get("was_waiting")
                and info.get("receipt_dt")
                and not self.env.context.get("monta_automated_inbound")
            ):
                p._monta_backdate_done_picking(info["receipt_dt"])
            if info.get("was_waiting") or getattr(p, "monta_waiting_for_lot", False):
                p._monta_clear_waiting_for_lot()
        return res

    @api.model
    def action_open_stale_monta_in_receipts(self):
        """Open list of Monta/IN incoming receipts still open >14 days past scheduled_date."""
        from datetime import timedelta
        cfg = self.env["monta.config"].sudo().get_singleton()
        cutoff = fields.Datetime.now() - timedelta(days=14)
        domain = [
            ("picking_type_code", "=", "incoming"),
            ("state", "not in", ("done", "cancel")),
            ("scheduled_date", "!=", False),
            ("scheduled_date", "<", cutoff),
        ]
        or_clauses = []
        if cfg and cfg.inbound_picking_type_id:
            or_clauses.append(("picking_type_id", "=", cfg.inbound_picking_type_id.id))
        if cfg and cfg.bun_location_id:
            or_clauses.append(("location_dest_id", "child_of", cfg.bun_location_id.id))
        or_clauses.append(("picking_type_id.warehouse_id.name", "ilike", "monta"))

        if len(or_clauses) == 2:
            domain.extend(["|"] + or_clauses)
        elif len(or_clauses) == 3:
            domain.extend(["|", "|"] + or_clauses)
        else:
            domain.extend(or_clauses)

        view = self.env.ref("Monta-Odoo-Integration.view_monta_stale_receipts_list", raise_if_not_found=False)
        return {
            "type": "ir.actions.act_window",
            "name": _("Stale Open Monta/IN Receipts (>14 Days)"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": domain,
            "target": "current",
        }

    @api.model
    def action_open_shipped_open_24h_pickings(self):
        """Open list of outgoing Odoo pickings reported as Shipped in Monta but still open >24 hours."""
        from datetime import timedelta
        cutoff = fields.Datetime.now() - timedelta(hours=24)
        domain = [
            ("picking_type_code", "=", "outgoing"),
            ("state", "not in", ("done", "cancel")),
            "|",
            "&",
            ("monta_shipped_at", "!=", False),
            ("monta_shipped_at", "<=", cutoff),
            "&",
            ("monta_shipped_at", "=", False),
            "&",
            "|",
            ("monta_status", "ilike", "shipped"),
            ("monta_status", "ilike", "delivered"),
            ("write_date", "<=", cutoff),
        ]
        view = self.env.ref("Monta-Odoo-Integration.view_monta_shipped_open_24h_list", raise_if_not_found=False)
        return {
            "type": "ir.actions.act_window",
            "name": _("Shipped in Monta — Still Open in Odoo (>24h)"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": domain,
            "target": "current",
        }

    @api.model
    def _monta_get_warehouse_tz(self, cfg=None):
        tz_name = ((cfg.warehouse_tz if cfg else None) or "Europe/Amsterdam").strip() or "Europe/Amsterdam"
        if ZoneInfo is not None:
            try:
                return ZoneInfo(tz_name)
            except Exception:
                pass
        try:
            import pytz
            return pytz.timezone(tz_name)
        except Exception:
            return timezone.utc

    @api.model
    def _monta_today_in_warehouse_tz(self, cfg=None, now=None):
        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)
        tz = self._monta_get_warehouse_tz(cfg=cfg)
        utc_dt = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        return utc_dt.astimezone(tz).date()

    @api.model
    def _monta_subtract_business_days(self, now, business_days=2, cfg=None):
        """
        Subtract ``business_days`` Mon–Fri working days from UTC-naive ``now`` in the
        warehouse timezone (Europe/Amsterdam) and return a UTC-naive datetime.
        Weekends (Sat/Sun) do not count as working days: a timestamp falling on
        Saturday or Sunday is clamped to Saturday 00:00 (end of Friday) before stepping back.
        """
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)
        tz = self._monta_get_warehouse_tz(cfg=cfg)
        utc_dt = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
        local_dt = utc_dt.astimezone(tz)

        # If currently on Saturday (5) or Sunday (6), clamp to end of Friday (Saturday 00:00)
        if local_dt.weekday() == 5:
            local_dt = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        elif local_dt.weekday() == 6:
            local_dt = (local_dt - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

        remaining = max(0, int(business_days or 0))
        while remaining > 0:
            local_dt -= timedelta(days=1)
            if local_dt.weekday() < 5:
                remaining -= 1

        return local_dt.astimezone(timezone.utc).replace(tzinfo=None)

    @api.model
    def _monta_unshipped_2d_base_domain(self, now=None, use_alert_baseline=False):
        """
        Shared base domain for deliveries sent to Monta (monta_pushed=True, including 'done'
        deliveries) with no shipped/cancelled Monta status group after 2 business days from
        monta_last_push (last 30 days; alert baseline applied only when use_alert_baseline=True).
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)

        cutoff_2bd = self._monta_subtract_business_days(now, business_days=2, cfg=cfg)
        floor_dt = now - timedelta(days=30)
        if use_alert_baseline and cfg and cfg.unshipped_alert_since:
            baseline = cfg.unshipped_alert_since
            if isinstance(baseline, str):
                baseline = fields.Datetime.from_string(baseline)
            if baseline > floor_dt:
                floor_dt = baseline

        return [
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("state", "!=", "cancel"),
            ("monta_pushed", "=", True),
            ("monta_last_push", "!=", False),
            ("monta_last_push", "<=", cutoff_2bd),
            ("monta_last_push", ">=", floor_dt),
            "|",
            ("monta_status_group", "=", False),
            ("monta_status_group", "not in", ["in_transit", "pickup_ready", "delivered", "returned", "cancelled"]),
        ]

    @api.model
    def _monta_unshipped_2d_domain(self, now=None, use_alert_baseline=False, checked_only=True):
        """
        Domain for deliveries sent to Monta with no shipped/cancelled status group
        after 2 business days from monta_last_push.
        By default (checked_only=True), requires monta_last_status_check != False so
        never-checked records do not inflate the list or alert count.
        """
        domain = self._monta_unshipped_2d_base_domain(now=now, use_alert_baseline=use_alert_baseline)
        if checked_only:
            domain.append(("monta_last_status_check", "!=", False))
        return domain

    @api.model
    def _monta_unshipped_2d_unchecked_domain(self, now=None, use_alert_baseline=False):
        """Domain for deliveries sent >2 business days ago whose status was never checked."""
        return self._monta_unshipped_2d_base_domain(
            now=now, use_alert_baseline=use_alert_baseline
        ) + [("monta_last_status_check", "=", False)]

    @api.model
    def action_open_unshipped_2d_pickings(self):
        """
        Open list of deliveries sent to Monta but not shipped after 2 business days (last 30 days).
        Default search filter shows only deliveries with monta_last_status_check filled;
        a separate 'Status Never Checked' filter is available for unchecked records.
        """
        domain = self._monta_unshipped_2d_domain(use_alert_baseline=False, checked_only=False)
        view = self.env.ref("Monta-Odoo-Integration.view_monta_unshipped_2d_list", raise_if_not_found=False)
        search_view = self.env.ref("Monta-Odoo-Integration.view_monta_unshipped_2d_search", raise_if_not_found=False)
        action = {
            "type": "ir.actions.act_window",
            "name": _("Sent to Monta, Not Shipped After 2 Days"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": domain,
            "context": {"search_default_status_checked": 1},
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action

    @api.model
    def _cron_monta_alert_unshipped_2d(self, now=None):
        """
        Daily internal alert for deliveries sent to Monta that have not shipped after
        2 business days.
        - Uses cfg.unshipped_alert_since baseline so old deliveries never flood the first alert.
        - Counts ONLY checked deliveries (monta_last_status_check != False), plus one line
          reporting how many deliveries after the baseline were never checked.
        - Internal users only (never portal/customer users), NO emails added.
        - Creates ONE Odoo To-Do activity per internal user (updates yesterday's open
          activity instead of creating a second one).
        - Runs at most once per warehouse day.
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled:
            return 0

        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)
        today = self._monta_today_in_warehouse_tz(cfg=cfg, now=now)

        if cfg.unshipped_last_alert_date and cfg.unshipped_last_alert_date == today:
            return 0

        if not self._monta_try_advisory_xact_lock("monta_unshipped_daily_alert", today.isoformat()):
            return 0

        # Initialize baseline on very first run so historical open/done deliveries do not flood
        if not cfg.unshipped_alert_since:
            cfg.sudo().write({
                "unshipped_alert_since": now,
                "unshipped_last_alert_date": today,
            })
            return 0

        pickings = self.sudo().search(
            self._monta_unshipped_2d_domain(now=now, use_alert_baseline=True, checked_only=True),
            order="monta_last_push asc, id asc",
        )
        unchecked_count = self.sudo().search_count(
            self._monta_unshipped_2d_unchecked_domain(now=now, use_alert_baseline=True)
        )
        count = len(pickings)
        if count <= 0 and unchecked_count <= 0:
            return 0

        from odoo.tools import html_escape

        sample_rows = []
        for p in pickings[:20]:
            order_label = p.sale_id.name if p.sale_id else "-"
            cust_label = p.partner_id.name if p.partner_id else "-"
            sent_str = fields.Datetime.to_string(p.monta_last_push) if p.monta_last_push else "-"
            status_label = p.monta_status or "Unknown"
            sample_rows.append(
                f"<li>{html_escape(p.name)} ({html_escape(order_label)} — {html_escape(cust_label)}): "
                f"sent {html_escape(sent_str)}, status: {html_escape(status_label)}</li>"
            )
        extra_note = f"<p>… and {count - 20} more.</p>" if count > 20 else ""
        list_html = f"<ul>{''.join(sample_rows)}</ul>{extra_note}" if sample_rows else ""
        unchecked_line = (
            f"<p>{unchecked_count} deliveries sent more than 2 working days ago were never checked.</p>"
            if unchecked_count > 0
            else ""
        )
        note_html = (
            f"<p><strong>{count}</strong> delivery(ies) sent to Monta have not shipped after 2 business days "
            f"(checked {html_escape(today.isoformat())}).</p>"
            f"{unchecked_line}"
            f"<p>Open <em>Monta → Not Shipped (&gt;2 Days)</em> to review them.</p>"
            f"{list_html}"
        )

        internal_users = cfg._monta_internal_alert_users()
        Activity = self.env["mail.activity"].sudo()
        for user in internal_users:
            partner = getattr(user, "partner_id", False)
            if not partner:
                continue
            try:
                with self.env.cr.savepoint():
                    existing = Activity.search([
                        ("res_model", "=", "res.partner"),
                        ("res_id", "=", partner.id),
                        ("user_id", "=", user.id),
                        ("summary", "=", _DAILY_UNSHIPPED_ACTIVITY_SUMMARY),
                    ], limit=1)
                    if existing:
                        existing.write({
                            "note": note_html,
                            "date_deadline": today,
                        })
                    elif hasattr(partner, "activity_schedule"):
                        partner.sudo().activity_schedule(
                            "mail.mail_activity_data_todo",
                            user_id=user.id,
                            summary=_DAILY_UNSHIPPED_ACTIVITY_SUMMARY,
                            date_deadline=today,
                            note=note_html,
                        )
            except Exception:
                _logger.exception("[Monta] Failed scheduling daily unshipped activity for user %s", user.id)

        cfg.sudo().write({"unshipped_last_alert_date": today})
        if "monta.sale.log" in self.env:
            try:
                self.env["monta.sale.log"].sudo().log_event(
                    name=f"Daily Unshipped (>2 Business Days) Alert: {count} checked, {unchecked_count} never checked",
                    payload={
                        "date": today.isoformat(),
                        "count": count,
                        "unchecked_count": unchecked_count,
                        "sample_pickings": pickings[:20].mapped("name"),
                        "notified_internal_users": internal_users.mapped("login") if internal_users else [],
                    },
                    level="info",
                    category="unshipped_2d_alert",
                )
            except Exception:
                pass
        return count

    def _monta_delivery_label(self):
        """Return 'Subscription delivery' only for subscription renewals, 'Delivery' for all other orders."""
        self.ensure_one()
        return "Subscription delivery" if self._monta_is_renewal_picking() else "Delivery"

    def _monta_log_not_sent_reason(self, reason):
        """Helper to post internal-only chatter notes on picking and Sales Order when skipped/blocked."""
        self.ensure_one()
        reasons_bucket = self.env.context.get("_monta_ineligible_reasons")
        if isinstance(reasons_bucket, list):
            reasons_bucket.append(reason)
        if self.env.context.get("monta_collect_ineligible_reason"):
            return
        label = self._monta_delivery_label()
        msg = f"⚠️ Monta Integration: {label} {self.name} is not sent to Monta due to: {reason}"
        _monta_post_note_sudo(self, msg, subtype_xmlid="mail.mt_note")
        if self.sale_id:
            _monta_post_note_sudo(self.sale_id, msg, subtype_xmlid="mail.mt_note")

    def _is_monta_push_eligible(self):
        """Check if this picking should be pushed to Monta."""
        self.ensure_one()
        if self.env.context.get("monta_skip_push"):
            return False
        if self.monta_bun_import or (self.sale_id and self.sale_id.monta_bun_import):
            _logger.info("[Monta Eligible] %s: Monta-imported (BUN/Portal) order -- never push back to Monta.", self.name)
            return False
        if self.picking_type_code != 'outgoing':
            _logger.debug("[Monta Eligible] %s: NOT outgoing -- skip.", self.name)
            return False
        if self.state in ('cancel', 'done'):
            _logger.debug("[Monta Eligible] %s: state=%s -- skip.", self.name, self.state)
            return False
        if self.monta_cancel_state in ('pending', 'cancelled'):
            _logger.info("[Monta Eligible] %s: cancel state=%s -- never push.", self.name, self.monta_cancel_state)
            return False
        if getattr(self, "monta_block_auto_push_backorder", False) and not getattr(self, "monta_is_extra_delivery", False):
            _logger.info(
                "[Monta Eligible] %s: backorder created on Monta shipped/changed close -- "
                "blocked unless marked as Extra Monta Delivery (-EXTRA).",
                self.name,
            )
            return False
        if not self.sale_id:
            _logger.debug("[Monta Eligible] %s: no sale_id -- skip.", self.name)
            return False
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        if not cfg:
            _logger.info("[Monta Eligible] %s: no Monta config for company %s -- skip.", self.name, self.company_id.name)
            return False
        if cfg.bun_picking_type_id and self.picking_type_id.id == cfg.bun_picking_type_id.id:
            _logger.info("[Monta Eligible] %s: uses BUN picking type -- never push back to Monta.", self.name)
            return False
        if self.sale_id.name and self.sale_id.name.startswith("BC"):
            _logger.debug("[Monta Eligible] %s: BC order -- skip.", self.name)
            return False

        # Block native/regular deliveries of subscription Sales Orders from being sent to Monta.
        # Subscription orders must ONLY send invoice-driven deliveries (origin contains 'Subscription Renewal'),
        # unless staff explicitly marked this picking as an extra manual delivery (when Step 2 switch is ON).
        _sf = self.sale_id._fields
        _allow_manual_extra = bool(
            (cfg.use_fixed_renewal_order_id or getattr(self, "monta_block_auto_push_backorder", False))
            and self.monta_is_extra_delivery
        )
        _is_sub_so = (
            'Subscription Renewal' in (self.origin or '')
            or ('subscription_state' in _sf and getattr(self.sale_id, 'subscription_state', '') in ('2_renewal', '3_progress', '4_paused'))
            or ('is_subscription' in _sf and self.sale_id.is_subscription)
            or ('plan_id' in _sf and bool(self.sale_id.plan_id))
        )
        if _is_sub_so and not _allow_manual_extra:
            # Strict state check: Subscription state must be strictly '3_progress' (In Progress)
            # to allow pushing, unless this is a newly created delivery explicitly authorized by context.
            if 'subscription_state' in _sf:
                sub_state = getattr(self.sale_id, 'subscription_state', '')
                if sub_state != '3_progress' and not self.env.context.get('monta_create_delivery'):
                    _logger.info(
                        "[Monta Safety Guard Log] Blocked picking %s for SO %s — "
                        "subscription state is %s, not strictly '3_progress' (In Progress).",
                        self.name, self.sale_id.name, sub_state,
                    )
                    self._monta_log_not_sent_reason(f"Subscription state is {sub_state}, not strictly '3_progress' (In Progress).")
                    return False

            _is_renewal_picking = 'Subscription Renewal' in (self.origin or '')
            if not _is_renewal_picking:
                _logger.info(
                    "[Monta] SO %s: Blocking native delivery %s — "
                    "subscriptions only push invoice-driven deliveries.",
                    self.sale_id.name, self.name,
                )
                self._monta_log_not_sent_reason("Subscriptions only push invoice-driven deliveries (blocking Odoo's native delivery).")
                return False
            
            # --- Safety feature: Block existing waiting/ready pickings ---
            # Do not allow sending renewals that are in 'confirmed' (Waiting) or 'assigned' (Ready) state
            # unless explicitly authorized by context (such as creation or manual sync).
            if self.state in ('confirmed', 'assigned') and not self.env.context.get('monta_create_delivery'):
                _logger.info(
                    "[Monta Safety Guard Log] Blocked existing subscription renewal picking %s in state %s for SO %s — "
                    "already in waiting/ready state and not explicitly forced.",
                    self.name, self.state, self.sale_id.name,
                )
                self._monta_log_not_sent_reason(f"Delivery is in state {self.state} and not explicitly authorized for creation/sync.")
                return False

            # --- Safety feature: Only push the absolute newest renewal picking ---
            # Bypassed when monta_create_delivery=True (explicit creation — we know exactly which picking to push).
            if not self.env.context.get('monta_create_delivery'):
                all_renewals = self.sale_id.picking_ids.filtered(
                    lambda p: p.picking_type_code == "outgoing"
                    and p.state not in ("cancel", "done")
                    and 'Subscription Renewal' in (p.origin or '')
                )
                if all_renewals:
                    latest_renewal = all_renewals.sorted(
                        key=lambda p: (p.create_date or fields.Datetime.now(), p.id),
                        reverse=True
                    )[0]
                    if self.id != latest_renewal.id:
                        _logger.info(
                            "[Monta Safety Guard Log] Blocked older renewal picking %s for SO %s — "
                            "only the absolute most recent subscription delivery (%s) can be pushed.",
                            self.name, self.sale_id.name, latest_renewal.name,
                        )
                        self._monta_log_not_sent_reason(f"Only the absolute most recent subscription delivery ({latest_renewal.name}) can be pushed.")
                        return False
                    else:
                        _logger.info(
                            "[Monta Safety Guard Log] Allowed newest renewal picking %s for SO %s.",
                            self.name, self.sale_id.name
                        )

        # Route Filter (Delivery Product Route)
        if cfg.enable_route_filter:
            # --- Subscription bypass ---
            # Detect if this picking belongs to a subscription SO
            _f = self.sale_id._fields
            _is_sub = (
                'Subscription Renewal' in (self.origin or '')
                or ('is_subscription' in _f and self.sale_id.is_subscription)
                or ('plan_id' in _f and bool(self.sale_id.plan_id))
                or ('subscription_state' in _f and getattr(self.sale_id, 'subscription_state', '') in (
                    '2_renewal', '3_progress', '4_paused'
                ))
            )
            if _is_sub and cfg.route_filter_skip_subscriptions:
                # Subscriptions are allowed through regardless of route configuration
                _logger.info(
                    "[Monta Route] Picking %s belongs to a subscription SO — route filter bypassed "
                    "(Route Filter: Skip Subscriptions is ON).",
                    self.name,
                )
            else:
                # If enabled but no routes are selected in config, block everything (per user request)
                if not cfg.monta_route_ids:
                    _logger.info("[Monta Skip] Picking %s skipped because Route Filter is enabled but no routes are selected in Monta Configuration.", self.name)
                    self._monta_log_not_sent_reason("Route Filter is enabled but no routes are configured in Monta settings.")
                    return False

                carrier = getattr(self.sale_id, 'carrier_id', False)
                has_matching_route = False
                debug_checked_routes = []
                
                def get_all_routes_from_obj(obj):
                    routes = set()
                    if not obj:
                        return routes
                    # 1. Standard routes
                    if hasattr(obj, 'route_ids') and obj.route_ids:
                        routes.update(obj.route_ids.ids)
                    # 2. Product Template routes
                    if hasattr(obj, 'product_tmpl_id') and obj.product_tmpl_id and hasattr(obj.product_tmpl_id, 'route_ids'):
                        routes.update(obj.product_tmpl_id.route_ids.ids)
                    # 3. Custom/Studio fields (x_route_id, x_studio_route_ids, etc.)
                    for field_name in ['x_route_id', 'x_route_ids', 'x_studio_route_id', 'x_studio_route_ids', 'x_route_ids', 'x_route_id']:
                        if hasattr(obj, field_name):
                            val = getattr(obj, field_name)
                            if val:
                                routes.update(val.ids if hasattr(val, 'ids') else [val.id])
                    return routes

                # 1. Check the Delivery Method (Carrier) and its Product
                if carrier:
                    carrier_routes = get_all_routes_from_obj(carrier)
                    if carrier.product_id:
                        carrier_routes.update(get_all_routes_from_obj(carrier.product_id))
                    
                    debug_checked_routes = list(carrier_routes)
                    if set(cfg.monta_route_ids.ids).intersection(carrier_routes):
                        has_matching_route = True

                # 2. If no match yet, check all products on the Sales Order (fallback for API/Webshop orders)
                if not has_matching_route:
                    for line in self.sale_id.order_line:
                        if line.product_id:
                            p_routes = get_all_routes_from_obj(line.product_id)
                            if set(cfg.monta_route_ids.ids).intersection(p_routes):
                                has_matching_route = True
                                break
                
                if not has_matching_route:
                    _logger.info(
                        "[Monta Skip] Picking %s skipped because no delivery/order product matches configured Monta Routes. "
                        "(Carrier: %s, Checked Routes: %s, Config Routes: %s)",
                        self.name,
                        carrier.name if carrier else 'None',
                        debug_checked_routes,
                        cfg.monta_route_ids.ids
                    )
                    self._monta_log_not_sent_reason("Route Filter is enabled but no products or delivery method matched the configured Monta Routes.")
                    return False

        _logger.info(
            "[Monta Eligible] %s (SO %s): ELIGIBLE -- will push to Monta.",
            self.name, self.sale_id.name,
        )
        return True


    def _monta_is_first_delivery(self):
        """Returns True if this is the first (successful or pending) Monta push for the related Sales Order."""
        self.ensure_one()
        if not self.sale_id:
            return False
            
        # The first delivery is simply the oldest non-cancelled outgoing picking created for this SO.
        first_picking = self.search([
            ("sale_id", "=", self.sale_id.id),
            ("picking_type_code", "=", "outgoing"),
            ("state", "!=", "cancel")
        ], order="id asc", limit=1)
        
        return first_picking and first_picking.id == self.id

    @api.model
    def _monta_extract_invoice_deferred_start_date(self, invoice):
        """
        Return the earliest filled deferred_start_date across product lines of the invoice.
        No fallbacks (never invoice_date, next_invoice_date, or today).
        """
        if not invoice:
            return False
        dates = []
        for line in invoice.invoice_line_ids:
            if not getattr(line, "product_id", False):
                continue
            if "deferred_start_date" in line._fields:
                d = line.deferred_start_date
                if d:
                    if hasattr(d, "date") and callable(d.date):
                        d = d.date()
                    dates.append(d)
        return min(dates) if dates else False

    @api.model
    def _monta_is_first_posted_invoice(self, so, invoice):
        """Return True if invoice is the first posted non-reversed customer invoice of so."""
        if not so or not invoice:
            return False
        posted = so.invoice_ids.filtered(
            lambda inv: inv.move_type == "out_invoice"
            and inv.state == "posted"
            and getattr(inv, "payment_state", "") != "reversed"
            and not (hasattr(inv, "reversal_move_ids") and inv.reversal_move_ids)
        ).sorted(key=lambda inv: (inv.create_date or datetime(1970, 1, 1), inv.id))
        return bool(posted and posted[0].id == invoice.id)

    @api.model
    def _monta_is_base_webshop_id(self, webshop_id, so):
        if not webshop_id or not so:
            return False
        w = str(webshop_id).strip().lower()
        s = str(so.name or "").strip().lower()
        if not s:
            return False
        s_dash = s.replace("/", "-")
        return w in (s, f"test {s}", s_dash, f"test {s_dash}")

    def _monta_is_renewal_picking(self):
        self.ensure_one()
        return bool(self.monta_renewal_invoice_id or "Subscription Renewal" in (self.origin or ""))

    def _monta_resolve_picking_invoice(self, so=None):
        self.ensure_one()
        if self.monta_renewal_invoice_id:
            return self.monta_renewal_invoice_id
        so = so or self.sale_id
        origin = self.origin or ""
        marker = "Subscription Renewal - "
        if so and marker in origin:
            tail = origin.split(marker, 1)[1].strip()
            if tail.endswith(")"):
                tail = tail[:-1].strip()
            if tail and tail != "Renewal":
                matches = so.invoice_ids.filtered(
                    lambda inv: inv.move_type == "out_invoice" and inv.name == tail
                )
                posted = matches.filtered(lambda inv: inv.state == "posted")
                if posted:
                    return posted[:1]
                if matches:
                    return matches[:1]
        return self.env["account.move"].browse()

    def _monta_next_extra_webshop_order_id(self, so, prefix):
        self.ensure_one()
        so_name = (so.name or "").replace("/", "-")
        base_extra = f"{prefix}{so_name}-EXTRA"
        pattern = re.compile(rf"^{re.escape(base_extra)}(\d+)$", re.IGNORECASE)
        max_num = 0

        existing_pickings = self.sudo().search([
            ("sale_id", "=", so.id),
            ("monta_webshop_order_id", "!=", False),
        ])
        for p in existing_pickings:
            m = pattern.match((p.monta_webshop_order_id or "").strip())
            if m:
                max_num = max(max_num, int(m.group(1)))

        Status = self.env["monta.order.status"].sudo()
        existing_statuses = Status.search([
            ("sale_order_id", "=", so.id),
            ("order_name", "!=", False),
        ])
        for st in existing_statuses:
            m = pattern.match((st.order_name or "").strip())
            if m:
                max_num = max(max_num, int(m.group(1)))

        return f"{base_extra}{max_num + 1}"

    def _monta_find_blocking_other_picking(self, so=None, webshop_order_id=None, invoice=None, check_all_orders=False):
        """
        Return another non-extra outgoing picking that blocks this picking from using the
        same webshop_order_id or invoice.

        Rule: block ONLY when another non-extra delivery (any state, including done/cancel)
        is OLDER (lower id) OR was already sent (monta_pushed=True).
        Never blocks the original delivery because of a newer unpushed copy.
        """
        self.ensure_one()
        so = so or self.sale_id
        wid_low = (webshop_order_id or "").strip().lower()
        inv_id = invoice.id if invoice else False
        inv_name = invoice.name if invoice else False

        domain = [
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("id", "!=", self.id),
        ]
        if not check_all_orders and so:
            domain.append(("sale_id", "=", so.id))
        elif check_all_orders and webshop_order_id:
            domain.append(("monta_webshop_order_id", "=", webshop_order_id.strip()))

        candidates = self.sudo().search(domain, order="id asc")
        for other in candidates:
            if other.monta_is_extra_delivery:
                continue
            if not (other.id < self.id or other.monta_pushed):
                continue

            if wid_low and (other.monta_webshop_order_id or "").strip().lower() == wid_low:
                return other
            if inv_id and other.monta_renewal_invoice_id and other.monta_renewal_invoice_id.id == inv_id:
                return other
            if inv_name and other.origin and f"Subscription Renewal - {inv_name}" in other.origin:
                return other

        return self.browse()

    def _monta_record_push_error(
        self,
        sale_order,
        error_msg,
        webshop_order_id=None,
        is_renewal=False,
        status_code=0,
        body=None,
        record_retry=False,
        skip_chatter_notes=False,
    ):
        self.ensure_one()
        write_vals = {
            "monta_pushed": False,
            "monta_push_state": "error",
            "monta_push_error": error_msg,
            "monta_push_attempts": 0,
            "monta_push_next_retry_at": False,
            "monta_push_last_error_kind": False,
        }
        if "monta_push_first_failed_at" in self._fields:
            write_vals["monta_push_first_failed_at"] = False
        self.sudo().write(write_vals)
        if webshop_order_id and sale_order:
            Status = self.env["monta.order.status"].sudo()
            vals_err = {
                "status": "Error",
                "status_code": status_code,
                "source": "orders",
                "status_raw": json.dumps(body if body is not None else {"error": error_msg}, ensure_ascii=False),
                "last_sync": fields.Datetime.now(),
            }
            if is_renewal:
                Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_err)
            else:
                Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_err)

        if not skip_chatter_notes:
            label = self._monta_delivery_label()
            msg = f"❌ Monta Integration: {label} {self.name} not sent to Monta: {error_msg}"
            _monta_post_note_sudo(self, msg, subtype_xmlid="mail.mt_note")
            if sale_order:
                _monta_post_note_sudo(sale_order, msg, subtype_xmlid="mail.mt_note")

        if "monta.sale.log" in self.env:
            try:
                self.env["monta.sale.log"].sudo().log_event(
                    name=f"Outbound Push Error [{self.name}]",
                    payload={"picking": self.name, "webshop_order_id": webshop_order_id, "error": error_msg},
                    level="error",
                    sale_order=sale_order,
                    picking=self,
                    category="outbound_push",
                )
            except Exception:
                pass

        if record_retry and "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().record_failure(
                picking=self,
                operation_type="outbound_push",
                monta_ref=webshop_order_id or self.monta_webshop_order_id or self.name,
                error_message=error_msg,
            )
        elif not record_retry and "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")

    @api.model
    def _monta_parse_error_items(cls, body):
        """
        Parse Monta error responses in BOTH formats:
          1. OrderInvalidReasons: [{"Code": 7, "Message": "..."}]
          2. ASP.NET dict errors: {"errors": {"ConsumerDetails.InvoiceAddress.Street": ["..."]}}
             (also Errors / ModelState dicts, list errors, and top-level Message/title/detail/error/note).
        Returns list of dicts: [{"code": int|None, "field": str|None, "message": str}, ...].
        Never includes ConsumerDetails/address dict dumps.
        """
        items = []
        if not body:
            return items

        def _parse_int(val):
            if val is None or isinstance(val, bool):
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        if isinstance(body, dict):
            # Format 1: OrderInvalidReasons (and OrderDeleteInvalidReasons)
            for list_key in ("OrderInvalidReasons", "OrderDeleteInvalidReasons"):
                val = body.get(list_key)
                if isinstance(val, list):
                    for entry in val:
                        if isinstance(entry, dict):
                            code = _parse_int(entry.get("Code", entry.get("code", entry.get("ErrorCode"))))
                            msg = str(entry.get("Message") or entry.get("message") or "").strip()
                            fld = str(entry.get("Field") or entry.get("field") or "").strip() or None
                            if msg or code is not None:
                                items.append({"code": code, "field": fld, "message": msg})
                        elif entry:
                            items.append({"code": None, "field": None, "message": str(entry).strip()})

            # Format 2: ASP.NET dict errors / Errors / ModelState: {field_name: [messages]}
            for err_key in ("errors", "Errors", "ModelState", "modelState"):
                val = body.get(err_key)
                if isinstance(val, dict):
                    for field_name, msgs in val.items():
                        fname = str(field_name or "").strip() or None
                        if isinstance(msgs, list):
                            for m in msgs:
                                s = str(m or "").strip()
                                if s or fname:
                                    items.append({"code": None, "field": fname, "message": s})
                        elif msgs:
                            items.append({"code": None, "field": fname, "message": str(msgs).strip()})
                elif isinstance(val, list):
                    for entry in val:
                        if isinstance(entry, dict):
                            code = _parse_int(entry.get("Code", entry.get("code")))
                            msg = str(entry.get("Message") or entry.get("message") or entry.get("Error") or "").strip()
                            fld = str(entry.get("Field") or entry.get("field") or "").strip() or None
                            if msg or code is not None:
                                items.append({"code": code, "field": fld, "message": msg})
                        elif entry:
                            items.append({"code": None, "field": None, "message": str(entry).strip()})

            # Top-level fallback messages (only if no structured items found, or add note/error)
            if not items:
                top_code = _parse_int(body.get("Code", body.get("code")))
                for mk in ("Message", "message", "detail", "Detail", "error", "Error", "note", "title", "Title", "raw"):
                    mv = body.get(mk)
                    if mv and isinstance(mv, (str, int, float)):
                        s = str(mv).strip()
                        if s:
                            items.append({"code": top_code, "field": None, "message": s})
                            break
        elif isinstance(body, list):
            for entry in body:
                if isinstance(entry, dict):
                    code = _parse_int(entry.get("Code", entry.get("code")))
                    msg = str(entry.get("Message") or entry.get("message") or "").strip()
                    if msg or code is not None:
                        items.append({"code": code, "field": None, "message": msg})
                elif entry:
                    items.append({"code": None, "field": None, "message": str(entry).strip()})
        else:
            s = str(body).strip()
            if s:
                items.append({"code": None, "field": None, "message": s})

        return items

    @api.model
    def _monta_format_sanitized_error(cls, status, body, fallback=""):
        """Format a concise, PII-free error string from status + body."""
        items = cls._monta_parse_error_items(body)
        parts = []
        for it in items:
            code = it.get("code")
            fld = it.get("field")
            msg = (it.get("message") or "").strip()
            if code is not None and msg:
                parts.append(f"[Code {code}] {msg}")
            elif code is not None:
                parts.append(f"[Code {code}]")
            elif fld and msg:
                parts.append(f"{fld}: {msg}")
            elif msg:
                parts.append(msg)
            elif fld:
                parts.append(fld)
        text = "; ".join(parts).strip() or (fallback or "").strip()
        # Strip any accidental raw JSON PII blob (keep ASP.NET field names like ConsumerDetails.InvoiceAddress.Street)
        if any(k in text.lower() for k in ('"consumerdetails":', '"deliveryaddress":', '"invoiceaddress":')):
            text = "Monta API returned an error (details in Monta Logs)."
        if len(text) > 500:
            text = text[:497] + "..."
        if status:
            return f"HTTP {status}: {text}" if text else f"HTTP {status}"
        return text or "Unknown Monta error"

    def _monta_extract_unknown_sku(self, error_items, payload=None):
        """
        Extract the offending SKU for Correction 3 (one open ticket per unknown SKU).
        Checks:
          1. Known SKUs from payload['Lines'] (or picking moves) appearing in Monta's message.
          2. Regex extraction after 'SKU' or quoted product codes in Monta's message.
          3. Single-SKU fallback if the delivery only has one distinct SKU.
        """
        candidate_skus = []
        if isinstance(payload, dict) and isinstance(payload.get("Lines"), list):
            for ln in payload["Lines"]:
                s = str((ln or {}).get("Sku") or "").strip()
                if s and s not in candidate_skus:
                    candidate_skus.append(s)
        if not candidate_skus and self and len(self) == 1:
            try:
                from ..utils.sku import resolve_sku
                for m in self.move_ids:
                    if m.product_id:
                        s, _src = resolve_sku(m.product_id, env=self.env, allow_synthetic=False)
                        if s and s not in candidate_skus:
                            candidate_skus.append(s)
            except Exception:
                pass

        messages = [str(it.get("message") or "") for it in (error_items or []) if it.get("message")]
        combined = " ; ".join(messages)

        # 1. Exact match against one of the delivery's SKUs mentioned in Monta's error text
        if combined and candidate_skus:
            for sku in sorted(candidate_skus, key=len, reverse=True):
                if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(sku)}(?![A-Za-z0-9_.-])", combined, re.IGNORECASE):
                    return sku

        # 2. Extract SKU directly from Monta's message text
        for msg in messages:
            for pat in _SKU_EXTRACT_PATTERNS:
                m = pat.search(msg)
                if m:
                    tok = (m.group(1) or "").strip(".,;:'\"`()[]{}")
                    if tok and tok.lower() not in _SKU_STOPWORDS:
                        return tok

        # 3. Single-SKU delivery fallback
        if len(candidate_skus) == 1:
            return candidate_skus[0]
        return None

    def _monta_classify_push_error(self, status, body, payload=None):
        """
        Classify a failed POST /order (or local pre-flight error) into:
          - 'settings'  : our own config/credentials (401, 403, Code 2 origin invalid,
                          Blocked: instance URL guard, Blocked: company not allowed, Monta not configured)
                          -> ONE internal alert, NO ticket per order.
          - 'temporary' : timeout/network (0), 408, 429, 5xx -> retry with backoff.
          - 'permanent' : clear refusal -> stop at once, NO retry, create support ticket.

        Classification priority for 4xx refusals (Corrections 1 & 2):
          1. Code first (7 postcode, 9 house number, 16 unknown SKU, 36 email, 38 city==postcode, 2 origin)
          2. Field name second (from ASP.NET {"errors": {"ConsumerDetails.InvoiceAddress.Street": [...]}})
          3. Whole words in Message third (\bstate\b never matches 'status')
          4. Unknown 4xx -> permanent ('push_unknown_refusal'), stop at once + ticket.
        """
        sanitized = self._monta_format_sanitized_error(status, body)
        items = self._monta_parse_error_items(body)
        all_text_low = " ".join(
            (str(it.get("field") or "") + " " + str(it.get("message") or ""))
            for it in items
        ).lower()
        if isinstance(body, dict):
            all_text_low += " " + str(body.get("note") or "").lower() + " " + str(body.get("error") or "").lower()

        # 0. Auth / local config / guard errors (Correction 5)
        if status in (401, 403):
            return {
                "category": "settings",
                "kind": f"auth_{status}",
                "plain_reason": f"Monta refused our API login (HTTP {status}).",
                "action_hint": "Check Username and Password in Monta Configuration (this is a login issue, not an order error).",
                "sanitized_detail": sanitized,
                "sku": None,
            }
        if status == 0:
            if "blocked: instance url guard" in all_text_low:
                return {
                    "category": "settings",
                    "kind": "settings_url_guard",
                    "plain_reason": "Sending is blocked by Allowed Odoo Base URLs (instance URL guard).",
                    "action_hint": "Check 'Allowed Odoo Base URLs' in Monta Configuration (this is our setting, not an order error).",
                    "sanitized_detail": sanitized,
                    "sku": None,
                }
            if "blocked: company not allowed" in all_text_low:
                return {
                    "category": "settings",
                    "kind": "settings_company_guard",
                    "plain_reason": "Sending is blocked because the company is not in Allowed Companies.",
                    "action_hint": "Check 'Allowed Companies' in Monta Configuration.",
                    "sanitized_detail": sanitized,
                    "sku": None,
                }
            if "monta not configured" in all_text_low or "monta configuration missing" in all_text_low:
                return {
                    "category": "settings",
                    "kind": "settings_not_configured",
                    "plain_reason": "Monta is not configured or is disabled for this company.",
                    "action_hint": "Check Monta Configuration (Enabled, Base URL, Credentials, Allowed Companies).",
                    "sanitized_detail": sanitized,
                    "sku": None,
                }

        # 1. Temporary / transient errors
        if status in (0, 408, 429) or (isinstance(status, int) and status >= 500):
            return {
                "category": "temporary",
                "kind": self._monta_classify_pending_error_kind(status_code=status),
                "plain_reason": f"Temporary connection or server issue with Monta ({sanitized}).",
                "action_hint": "Odoo will retry automatically with the same order number.",
                "sanitized_detail": sanitized,
                "sku": None,
            }

        # 2. Priority 1: Monta OrderInvalidReasons Code FIRST
        for it in items:
            code = it.get("code")
            if code in _MONTA_ERROR_CODE_MAP:
                cat, kind, plain, hint = _MONTA_ERROR_CODE_MAP[code]
                sku = self._monta_extract_unknown_sku(items, payload=payload) if kind == "push_sku" else None
                return {
                    "category": cat,
                    "kind": kind,
                    "plain_reason": plain,
                    "action_hint": hint,
                    "sanitized_detail": sanitized,
                    "sku": sku,
                }

        # 3. Priority 2: Field name SECOND (ASP.NET {"errors": {"ConsumerDetails.InvoiceAddress.Street": [...]}})
        for it in items:
            fld = (it.get("field") or "").strip()
            if not fld:
                continue
            tokens = [t.lower() for t in re.split(r"[.\[\]\s]+", fld) if t]
            # Check leaf field name first (most specific, e.g. 'Street' before 'InvoiceAddress')
            for tok in reversed(tokens):
                for token_set, cat, kind, plain, hint in _MONTA_FIELD_TOKEN_RULES:
                    if tok in token_set:
                        sku = self._monta_extract_unknown_sku(items, payload=payload) if kind == "push_sku" else None
                        return {
                            "category": cat,
                            "kind": kind,
                            "plain_reason": plain,
                            "action_hint": hint,
                            "sanitized_detail": sanitized,
                            "sku": sku,
                        }

        # 4. Priority 3: Whole-word matching in Message THIRD
        msg_text = " ; ".join(str(it.get("message") or "") for it in items if it.get("message"))
        if msg_text:
            for pattern, cat, kind, plain, hint in _MONTA_MESSAGE_WORD_RULES:
                if pattern.search(msg_text):
                    sku = self._monta_extract_unknown_sku(items, payload=payload) if kind == "push_sku" else None
                    return {
                        "category": cat,
                        "kind": kind,
                        "plain_reason": plain,
                        "action_hint": hint,
                        "sanitized_detail": sanitized,
                        "sku": sku,
                    }

        # 5. Unknown 4xx refusal -> stop at once + create ticket
        return {
            "category": "permanent",
            "kind": "push_unknown_refusal",
            "plain_reason": f"Monta refused this order with an unrecognized error ({sanitized}).",
            "action_hint": "Review the Monta error message, correct the order/address/product if needed, and click 'Push to Monta' on the delivery (or contact IT/Monta).",
            "sanitized_detail": sanitized,
            "sku": None,
        }

    # ------------------------------------------------------------------
    # Support Ticket Helpers (reusable for Steps 5, 6, and 7 — no helpdesk depends)
    # ------------------------------------------------------------------
    def _monta_ticket_is_open(self, ticket):
        """Return True if ticket exists and its stage is NOT folded (note: 'Solved' may be unfolded!)."""
        if not ticket:
            return False
        try:
            if not ticket.exists():
                return False
            stage = getattr(ticket, "stage_id", False)
            if stage and bool(getattr(stage, "fold", False)):
                return False
            return True
        except Exception:
            return False

    def _monta_schedule_ticket_followup_activity(self, ticket, note_text):
        """
        Correction 6: When a new error is added to an existing open ticket (e.g. sitting in
        an unfolded 'Solved - waiting for customer' stage), schedule ONE Odoo To-Do activity
        for the assigned user — ONLY if no open activity of ours exists on that ticket.
        """
        if not ticket or "mail.activity" not in self.env:
            return False
        try:
            with self.env.cr.savepoint():
                assigned_user = getattr(ticket, "user_id", False)
                if not assigned_user:
                    return False
                if not getattr(assigned_user, "active", True) or bool(getattr(assigned_user, "share", False)):
                    return False
                if hasattr(assigned_user, "has_group") and not assigned_user.has_group("base.group_user"):
                    return False

                Activity = self.env["mail.activity"].sudo()
                existing = Activity.search([
                    ("res_model", "=", "helpdesk.ticket"),
                    ("res_id", "=", ticket.id),
                    ("summary", "=", _MONTA_TICKET_ACTIVITY_SUMMARY),
                ], limit=1)
                if existing:
                    return False

                if hasattr(ticket, "activity_schedule"):
                    ticket.sudo().with_context(
                        mail_activity_quick_update=True,
                        mail_notify_noemail=True,
                    ).activity_schedule(
                        "mail.mail_activity_data_todo",
                        user_id=assigned_user.id,
                        summary=_MONTA_TICKET_ACTIVITY_SUMMARY,
                        note=f"<p>{html_escape(note_text or '')}</p>",
                    )
                    return True
                # Fallback direct create if activity_schedule unavailable in custom harness
                model_rec = self.env["ir.model"].sudo().search([("model", "=", "helpdesk.ticket")], limit=1) if "ir.model" in self.env else False
                act_vals = {
                    "res_model": "helpdesk.ticket",
                    "res_id": ticket.id,
                    "user_id": assigned_user.id,
                    "summary": _MONTA_TICKET_ACTIVITY_SUMMARY,
                    "note": f"<p>{html_escape(note_text or '')}</p>",
                }
                if model_rec:
                    act_vals["res_model_id"] = model_rec.id
                Activity.create(act_vals)
                return True
        except Exception:
            _logger.exception("[Monta Ticket] Failed scheduling follow-up activity on ticket %s", getattr(ticket, "id", None))
            return False

    def _monta_post_ticket_internal_note(self, ticket, body_html, schedule_activity=False, activity_note=None):
        """Post an internal-only note on a helpdesk.ticket (zero customer email, zero autofollow)."""
        if not ticket:
            return False
        try:
            with self.env.cr.savepoint():
                if hasattr(ticket, "message_post"):
                    ticket.sudo().with_context(
                        mail_post_autofollow=False,
                        mail_notify_force_send=False,
                        mail_notify_noemail=True,
                    ).message_post(
                        body=body_html,
                        subtype_xmlid="mail.mt_note",
                        message_type="comment",
                        partner_ids=[],
                    )
                if schedule_activity:
                    self._monta_schedule_ticket_followup_activity(ticket, activity_note or body_html)
                return True
        except Exception:
            _logger.exception("[Monta Ticket] Failed posting internal note on ticket %s", getattr(ticket, "id", None))
            return False

    def _monta_create_raw_helpdesk_ticket(self, cfg, team, company, subject, body_html):
        """
        Create one helpdesk.ticket with ZERO possibility of emailing a customer:
          - partner_id=False, partner_email=False, partner_name=False, partner_phone=False, email_cc=False
          - NO sale_order_id passed (prevents helpdesk_sale hooks from populating partner_id)
          - Context disables tracking & auto-subscribe (suppresses first-stage email template)
          - Inspects first-stage template (logs warning if static email_to is set; never edits templates)
          - Clears any followers/partner fields populated by third-party hooks right after create()
          - Creates ticket in the delivery's company (Correction 7)
        """
        Ticket = self.env["helpdesk.ticket"].sudo()
        if company and hasattr(Ticket, "with_company"):
            Ticket = Ticket.with_company(company)

        # Inspect first stage template (read-only check; never modifies templates)
        first_stage = cfg._get_helpdesk_team_first_stage(team) if hasattr(cfg, "_get_helpdesk_team_first_stage") else None
        if first_stage and getattr(first_stage, "template_id", False):
            tmpl = first_stage.template_id
            email_to = (getattr(tmpl, "email_to", "") or "").strip()
            if email_to and "{{" not in email_to and "${" not in email_to:
                _logger.warning(
                    "[Monta Ticket] Team '%s' first stage '%s' has template '%s' with static email_to='%s' (suppressed via tracking_disable).",
                    team.name, first_stage.name, tmpl.name, email_to,
                )

        vals = {
            "name": subject[:200],
            "team_id": team.id,
            "description": body_html,
        }
        if "partner_id" in Ticket._fields:
            vals["partner_id"] = False
        for fld in ("partner_email", "partner_name", "partner_phone", "email_cc"):
            if fld in Ticket._fields:
                vals[fld] = False
        if company and "company_id" in Ticket._fields:
            vals["company_id"] = company.id
        if first_stage and "stage_id" in Ticket._fields:
            vals["stage_id"] = first_stage.id

        safe_ctx = {
            "mail_create_nosubscribe": True,
            "mail_create_nolog": True,
            "mail_notrack": True,
            "tracking_disable": True,
            "mail_auto_subscribe_no_notify": True,
            "mail_notify_noemail": True,
            "no_reset_password": True,
        }
        ticket = Ticket.with_context(**safe_ctx).create(vals)

        # Defense-in-depth post-create cleanup if any other module populated partner or followers
        cleanup_vals = {}
        if "partner_id" in ticket._fields and ticket.partner_id:
            cleanup_vals["partner_id"] = False
        for fld in ("partner_email", "partner_name", "partner_phone", "email_cc"):
            if fld in ticket._fields and getattr(ticket, fld, False):
                cleanup_vals[fld] = False
        if cleanup_vals:
            ticket.sudo().with_context(**safe_ctx).write(cleanup_vals)

        if "message_follower_ids" in ticket._fields and ticket.message_follower_ids:
            ticket.sudo().message_follower_ids.unlink()

        return ticket

    @api.model
    def _monta_ticket_display_ref(self, ticket):
        ref = getattr(ticket, "ticket_ref", False) or getattr(ticket, "name", False)
        if ref and str(ref).strip() and str(ref).strip() != str(getattr(ticket, "name", "")).strip():
            return f"#{ref}"
        return f"#{ticket.id}"

    def _monta_find_open_sku_ticket(self, sku_key, company):
        """Correction 3: Find an existing OPEN helpdesk ticket for this unknown SKU in the same company."""
        if not sku_key or "helpdesk.ticket" not in self.env or "monta_ticket_sku" not in self._fields:
            return None
        domain = [
            ("monta_ticket_sku", "=", sku_key),
            ("monta_ticket_id", ">", 0),
        ]
        if company:
            domain.append(("company_id", "=", company.id))
        candidates = self.sudo().search(domain, order="id desc", limit=20)
        Ticket = self.env["helpdesk.ticket"].sudo()
        seen_ids = set()
        for p in candidates:
            tid = int(p.monta_ticket_id or 0)
            if not tid or tid in seen_ids:
                continue
            seen_ids.add(tid)
            t = Ticket.browse(tid)
            if self._monta_ticket_is_open(t):
                return t
        return None

    def _monta_create_support_ticket(
        self,
        kind,
        reason,
        action_hint=None,
        details=None,
        sku=None,
        *,
        subject=None,
        body_html=None,
        ticket_id_field="monta_ticket_id",
        ticket_ref_field="monta_ticket_ref",
        update_step5_tracking=True,
        always_new_if_empty_field=False,
        skip_fallback_alert=False,
    ):
        """
        Create or update an internal support ticket for this delivery (reused by Steps 5, 6, 7).
        - Non-blocking: wrapped in try/except + savepoint so a failing ticket NEVER stops
          sending or an invoice.
        - Never sets customer partner/email/followers on the ticket; customer name and order
          number appear ONLY in the ticket text.
        - Correction 3: when kind == 'push_sku' and sku is known, shares ONE open ticket per SKU
          and appends an internal note (plus Correction 6 activity) for each additional delivery.
        - Address & other errors: ONE open ticket per delivery. Same reason -> no-op;
          different reason while open -> note + Correction 6 activity; closed -> new ticket.
        - Step 6 returns: pass ticket_id_field='monta_return_ticket_id',
          ticket_ref_field='monta_return_ticket_ref', update_step5_tracking=False,
          always_new_if_empty_field=True so returns always create their own ticket without
          touching Step 5's monta_ticket_id.
        - Correction 7: uses the delivery's company and team from allowed companies.
        - When Helpdesk is not installed or no team is configured: falls back to internal alert
          (unless skip_fallback_alert=True so the caller sends its own deduplicated alert).
        """
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                cfg = self.env["monta.config"].sudo().get_singleton()
                so = self.sale_id
                so_name = so.name if so else "-"
                cust_name = (self.partner_id.name if self.partner_id else "") or (so.partner_id.name if so and so.partner_id else "") or "Unknown customer"
                wid = self.monta_webshop_order_id or "-"
                company = self.company_id or (so.company_id if so else False) or self.env.company
                reason_clean = (reason or "Monta delivery issue").strip()
                hint_clean = (action_hint or "Review the delivery and order in Odoo, correct the issue, and click 'Push to Monta'.").strip()
                details_clean = (details or "").strip()

                has_helpdesk = ("helpdesk.ticket" in self.env) and ("helpdesk.team" in self.env)
                team = cfg._resolve_support_ticket_team(company=company) if (has_helpdesk and cfg and hasattr(cfg, "_resolve_support_ticket_team")) else None

                if not has_helpdesk or not team:
                    fallback_reason = "Helpdesk module is not installed" if not has_helpdesk else "No Support Ticket Team configured in Monta Configuration"
                    body_txt = (
                        f"Order: {so_name} | Delivery: {self.name} | Monta Ref: {wid}\n"
                        f"Customer: {cust_name}\n"
                        f"Reason ({kind}): {reason_clean}\n"
                        f"What to fix: {hint_clean}"
                        + (f"\nDetails: {details_clean}" if details_clean else "")
                    )
                    if cfg and not skip_fallback_alert:
                        cfg.notify_alert(
                            subject=f"Monta Support Needed ({so_name} / {self.name})",
                            body_text=body_txt,
                            target_record=self,
                        )
                    if "monta.sale.log" in self.env:
                        self.env["monta.sale.log"].sudo().log_event(
                            name=f"Support Ticket Fallback [{self.name}] ({fallback_reason})",
                            payload={
                                "picking": self.name,
                                "sale_order": so_name,
                                "kind": kind,
                                "sku": sku,
                                "reason": reason_clean,
                                "fallback_reason": fallback_reason,
                            },
                            level="error",
                            sale_order=so,
                            picking=self,
                            category="support_ticket",
                        )
                    return False

                Ticket = self.env["helpdesk.ticket"].sudo()
                sku_key = (sku or "").strip() if kind == "push_sku" else ""

                # ── Correction 3: ONE open ticket per unknown SKU ──────────────────────
                if sku_key and update_step5_tracking:
                    shared_ticket = self._monta_find_open_sku_ticket(sku_key, company=company)
                    if shared_ticket:
                        already_linked = (
                            int(getattr(self, "monta_ticket_id", 0) or 0) == shared_ticket.id
                            and (getattr(self, "monta_ticket_last_reason", "") or "").strip() == reason_clean
                        )
                        t_ref = self._monta_ticket_display_ref(shared_ticket)
                        self._monta_write_ticket_fields({
                            "monta_ticket_id": shared_ticket.id,
                            "monta_ticket_ref": t_ref,
                            "monta_ticket_kind": kind,
                            "monta_ticket_sku": sku_key,
                            "monta_ticket_last_reason": reason_clean,
                        })
                        if not already_linked:
                            note_html = Markup(
                                "<p><strong>Another delivery failed with the same unknown SKU ({}):</strong></p>"
                                "<ul>"
                                "<li><strong>Order:</strong> {}</li>"
                                "<li><strong>Delivery:</strong> {}</li>"
                                "<li><strong>Monta Ref:</strong> {}</li>"
                                "<li><strong>Customer:</strong> {}</li>"
                                "<li><strong>Details:</strong> {}</li>"
                                "</ul>"
                            ).format(sku_key, so_name, self.name, wid, cust_name, details_clean or reason_clean)
                            self._monta_post_ticket_internal_note(
                                shared_ticket,
                                note_html,
                                schedule_activity=True,
                                activity_note=f"Another delivery ({self.name}, Order {so_name}) failed with unknown SKU {sku_key}.",
                            )
                        return shared_ticket.id

                # ── Per-delivery deduplication ─────────────────────────────────────────
                prev_ticket_id = int(getattr(self, ticket_id_field, 0) or 0)
                prev_ticket_ref = (getattr(self, ticket_ref_field, "") or "").strip()

                if always_new_if_empty_field and prev_ticket_id:
                    return prev_ticket_id

                prev_ticket = Ticket.browse(prev_ticket_id) if prev_ticket_id else None

                if (
                    not always_new_if_empty_field
                    and prev_ticket
                    and self._monta_ticket_is_open(prev_ticket)
                    and not sku_key
                ):
                    prev_kind = (getattr(self, "monta_ticket_kind", "") or "").strip()
                    prev_reason = (getattr(self, "monta_ticket_last_reason", "") or "").strip()
                    if prev_kind == (kind or "") and prev_reason == reason_clean:
                        # Exact same error while ticket is still open -> no duplicate ticket or spam note
                        return prev_ticket.id

                    # Different error while ticket is open (including unfolded 'Solved' stage -> Correction 6!)
                    details_li = Markup("<li><strong>Details:</strong> {}</li>").format(details_clean) if details_clean else Markup("")
                    note_html = Markup(
                        "<p><strong>New Monta error on delivery {} (Order {}):</strong></p>"
                        "<ul>"
                        "<li><strong>Reason:</strong> {}</li>"
                        "<li><strong>What to fix:</strong> {}</li>"
                        "{}"
                        "</ul>"
                    ).format(self.name, so_name, reason_clean, hint_clean, details_li)
                    self._monta_post_ticket_internal_note(
                        prev_ticket,
                        note_html,
                        schedule_activity=True,
                        activity_note=f"New Monta error on {self.name} ({so_name}): {reason_clean}",
                    )
                    if update_step5_tracking:
                        self._monta_write_ticket_fields({
                            "monta_ticket_kind": kind,
                            "monta_ticket_sku": False,
                            "monta_ticket_last_reason": reason_clean,
                        })
                    return prev_ticket.id

                # ── Create ONE new Helpdesk ticket ─────────────────────────────────────
                prev_closed_line = ""
                if not always_new_if_empty_field and prev_ticket_id and prev_ticket_ref:
                    prev_closed_line = f"<li><strong>Previous ticket (closed):</strong> {html_escape(prev_ticket_ref)}</li>"

                if subject is not None:
                    final_subject = str(subject).strip()
                elif sku_key:
                    final_subject = f"Monta: Unknown SKU {sku_key} (Order {so_name})"
                else:
                    final_subject = f"Monta: {so_name} ({self.name}) — {reason_clean}"

                if body_html is not None:
                    final_body_html = body_html
                else:
                    final_body_html = (
                        f"<p><strong>Monta delivery could not be sent automatically.</strong></p>"
                        f"<ul>"
                        f"<li><strong>Order:</strong> {html_escape(so_name)}</li>"
                        f"<li><strong>Delivery:</strong> {html_escape(self.name)}</li>"
                        f"<li><strong>Monta Ref:</strong> {html_escape(wid)}</li>"
                        f"<li><strong>Customer:</strong> {html_escape(cust_name)}</li>"
                        + (f"<li><strong>SKU:</strong> {html_escape(sku_key)}</li>" if sku_key else "")
                        + f"<li><strong>Reason:</strong> {html_escape(reason_clean)}</li>"
                        f"<li><strong>What to correct:</strong> {html_escape(hint_clean)}</li>"
                        + (f"<li><strong>Monta details:</strong> {html_escape(details_clean)}</li>" if details_clean else "")
                        + prev_closed_line
                        + f"</ul>"
                    )

                new_ticket = self._monta_create_raw_helpdesk_ticket(
                    cfg=cfg,
                    team=team,
                    company=company,
                    subject=final_subject,
                    body_html=final_body_html,
                )
                t_ref = self._monta_ticket_display_ref(new_ticket)
                write_vals = {
                    ticket_id_field: new_ticket.id,
                    ticket_ref_field: t_ref,
                }
                if update_step5_tracking:
                    write_vals.update({
                        "monta_ticket_kind": kind,
                        "monta_ticket_sku": sku_key or False,
                        "monta_ticket_last_reason": reason_clean,
                    })
                self._monta_write_ticket_fields(write_vals)
                if "monta.sale.log" in self.env:
                    self.env["monta.sale.log"].sudo().log_event(
                        name=f"Support Ticket Created [{t_ref}] for {self.name}",
                        payload={
                            "ticket_id": new_ticket.id,
                            "ticket_ref": t_ref,
                            "team": team.name,
                            "company": company.name if company else None,
                            "picking": self.name,
                            "sale_order": so_name,
                            "kind": kind,
                            "sku": sku_key or None,
                        },
                        level="info",
                        sale_order=so,
                        picking=self,
                        category="support_ticket",
                    )
                return new_ticket.id
        except Exception:
            _logger.exception("[Monta Ticket] Non-blocking error creating support ticket for picking %s", self.name)
            return False

    def _monta_write_ticket_fields(self, vals):
        """Write only ticket tracking fields present on self._fields (safe in simulated harnesses)."""
        clean = {k: v for k, v in vals.items() if k in self._fields}
        if clean:
            self.sudo().write(clean)

    def _monta_notify_ticket_resolved(self, duplicate_outcome=None, blocked_reason=None):
        """
        After 'Push to Monta' / 'Send again' (or recovery cron) succeeds:
        write ONE internal note on the linked ticket. NEVER close it automatically.
        Non-blocking: wrapped in try/except + savepoint.
        """
        self.ensure_one()
        tid = int(getattr(self, "monta_ticket_id", 0) or 0)
        if not tid or "helpdesk.ticket" not in self.env:
            return False
        try:
            with self.env.cr.savepoint():
                ticket = self.env["helpdesk.ticket"].sudo().browse(tid)
                if not ticket.exists():
                    return False
                so_name = self.sale_id.name if self.sale_id else "-"
                wid = self.monta_webshop_order_id or "-"
                if duplicate_outcome == "sent_blocked":
                    note_html = Markup(
                        "<p>⚠️ <strong>Monta Integration:</strong> Delivery <strong>{}</strong> "
                        "(Order <strong>{}</strong>, Monta ref {}) "
                        "exists in Monta as <em>Blocked</em> ({}). "
                        "Ticket left open for review.</p>"
                    ).format(self.name, so_name, wid, blocked_reason or "Blocked")
                else:
                    note_html = Markup(
                        "<p>✅ <strong>Monta Integration:</strong> Delivery <strong>{}</strong> "
                        "(Order <strong>{}</strong>, Monta ref {}) "
                        "has now been sent to Monta successfully. Please review and close this ticket when ready.</p>"
                    ).format(self.name, so_name, wid)
                self._monta_post_ticket_internal_note(ticket, note_html, schedule_activity=False)
                return True
        except Exception:
            _logger.exception("[Monta Ticket] Non-blocking error posting solved note on ticket %s for %s", tid, self.name)
            return False

    @api.model
    def _monta_check_pending_too_long_ticket(self, now=None):
        """
        Correction 4: ONE shared open ticket 'N deliveries wait for Monta' with the list
        of all deliveries pending longer than pending_ticket_after_hours (default 4h) or
        >= 6 attempts (excluding auth/settings errors). Updated at most once per hour.
        Non-blocking: wrapped in try/except + savepoint.
        """
        try:
            with self.env.cr.savepoint():
                cfg = self.env["monta.config"].sudo().get_singleton()
                if not cfg or not cfg.enabled or not getattr(cfg, "enable_error_classification_and_tickets", False):
                    return False

                now = now or fields.Datetime.now()
                if isinstance(now, str):
                    now = fields.Datetime.from_string(now)
                hours = max(1, int(getattr(cfg, "pending_ticket_after_hours", 4) or 4))
                cutoff = now - timedelta(hours=hours)

                candidates = self.sudo().search(
                    [
                        ("picking_type_code", "=", "outgoing"),
                        ("monta_bun_import", "=", False),
                        ("monta_pushed", "=", False),
                        ("monta_push_state", "=", "pending"),
                        "|",
                        ("monta_cancel_state", "=", False),
                        ("monta_cancel_state", "=", "none"),
                        ("state", "not in", ("done", "cancel")),
                    ],
                    order="id asc",
                )

                waiting = []
                for p in candidates:
                    err_kind = (getattr(p, "monta_push_last_error_kind", "") or "").strip()
                    if err_kind.startswith("auth_") or err_kind.startswith("settings_"):
                        continue
                    first_at = getattr(p, "monta_push_first_failed_at", False) or getattr(p, "monta_push_queued_at", False)
                    attempts = int(getattr(p, "monta_push_attempts", 0) or 0)
                    if (first_at and first_at <= cutoff) or attempts >= 6:
                        waiting.append(p)

                has_helpdesk = ("helpdesk.ticket" in self.env) and ("helpdesk.team" in self.env)
                existing_tid = int(getattr(cfg, "pending_ticket_id", 0) or 0)
                existing_ticket = (
                    self.env["helpdesk.ticket"].sudo().browse(existing_tid)
                    if (has_helpdesk and existing_tid)
                    else None
                )
                existing_open = bool(existing_ticket and self._monta_ticket_is_open(existing_ticket))

                # All cleared -> post one solved note on open shared ticket (do NOT close automatically)
                if not waiting:
                    if existing_open:
                        self._monta_post_ticket_internal_note(
                            existing_ticket,
                            Markup("<p>✅ <strong>Monta Integration:</strong> All previously waiting deliveries have now been sent to Monta (or cleared). Please review and close this ticket when ready.</p>"),
                            schedule_activity=False,
                        )
                        cfg.sudo().write({
                            "pending_ticket_id": 0,
                            "pending_ticket_ref": False,
                            "pending_ticket_last_updated_at": False,
                        })
                    return False

                n = len(waiting)
                subject = f"{n} {'delivery waits' if n == 1 else 'deliveries wait'} for Monta"
                last_updated = getattr(cfg, "pending_ticket_last_updated_at", False)
                if existing_open and last_updated and (now - last_updated) < timedelta(hours=1):
                    # Correction 4: update at most once per hour
                    return existing_ticket.id

                rows_html = []
                rows_text = []
                for p in waiting[:50]:
                    so_name = p.sale_id.name if p.sale_id else "-"
                    cust_name = (p.partner_id.name if p.partner_id else "") or (p.sale_id.partner_id.name if p.sale_id and p.sale_id.partner_id else "") or "-"
                    wid = p.monta_webshop_order_id or "-"
                    first_at = getattr(p, "monta_push_first_failed_at", False) or getattr(p, "monta_push_queued_at", False)
                    since_str = fields.Datetime.to_string(first_at) if first_at else "-"
                    attempts = int(getattr(p, "monta_push_attempts", 0) or 0)
                    err = (getattr(p, "monta_push_error", "") or "")[:200]
                    rows_html.append(
                        Markup(
                            "<li><strong>{}</strong> (Order {}, {}, "
                            "Monta ref {}) — waiting since {}, "
                            "{} attempts — {}</li>"
                        ).format(p.name, so_name, cust_name, wid, since_str, attempts, err)
                    )
                    rows_text.append(
                        f"- {p.name} (Order {so_name}, {cust_name}, ref {wid}): waiting since {since_str}, {attempts} attempts — {err}"
                    )
                extra_html = Markup("<p>… and {} more waiting deliveries.</p>").format(n - 50) if n > 50 else Markup("")
                body_html = Markup(
                    "<p><strong>{}</strong> (waiting longer than {} hours).</p>"
                    "<p>Odoo continues retrying automatically every 60 minutes with the same Monta order numbers.</p>"
                    "<ul>{}</ul>"
                    "{}"
                ).format(subject, hours, Markup("").join(rows_html), extra_html)

                company = waiting[0].company_id or (cfg.allowed_company_ids[:1] if cfg.allowed_company_ids else self.env.company)
                team = cfg._resolve_support_ticket_team(company=company) if (has_helpdesk and hasattr(cfg, "_resolve_support_ticket_team")) else None

                if has_helpdesk and team:
                    if existing_open:
                        existing_ticket.sudo().with_context(
                            tracking_disable=True,
                            mail_notrack=True,
                            mail_notify_noemail=True,
                        ).write({"name": subject})
                        self._monta_post_ticket_internal_note(
                            existing_ticket,
                            body_html,
                            schedule_activity=True,
                            activity_note=f"Hourly update: {subject}.",
                        )
                        cfg.sudo().write({"pending_ticket_last_updated_at": now})
                        return existing_ticket.id

                    new_ticket = self._monta_create_raw_helpdesk_ticket(
                        cfg=cfg,
                        team=team,
                        company=company,
                        subject=subject,
                        body_html=body_html,
                    )
                    t_ref = self._monta_ticket_display_ref(new_ticket)
                    cfg.sudo().write({
                        "pending_ticket_id": new_ticket.id,
                        "pending_ticket_ref": t_ref,
                        "pending_ticket_last_updated_at": now,
                    })
                    return new_ticket.id

                # Fallback when Helpdesk is not installed or no team configured (rate-limited to 1/hour)
                if last_updated and (now - last_updated) < timedelta(hours=1):
                    return False
                cfg.notify_alert(
                    subject=subject,
                    body_text="\n".join(rows_text),
                    target_record=waiting[0],
                )
                cfg.sudo().write({"pending_ticket_last_updated_at": now})
                return False
        except Exception:
            _logger.exception("[Monta Ticket] Non-blocking error updating shared pending-too-long ticket")
            return False

    def action_open_monta_ticket(self):
        """Open the linked Helpdesk ticket from the delivery form (works without helpdesk in depends)."""
        self.ensure_one()
        tid = int(getattr(self, "monta_ticket_id", 0) or 0)
        if not tid:
            raise UserError(_("No Monta support ticket is linked to this delivery."))
        if "helpdesk.ticket" not in self.env:
            raise UserError(_("The Helpdesk app is not installed in this database."))
        ticket = self.env["helpdesk.ticket"].sudo().browse(tid)
        if not ticket.exists():
            raise UserError(_("Support ticket #%s no longer exists.") % tid)
        return {
            "type": "ir.actions.act_window",
            "name": _("Monta Support Ticket"),
            "res_model": "helpdesk.ticket",
            "res_id": ticket.id,
            "view_mode": "form",
            "target": "current",
        }

    # ------------------------------------------------------------------
    # Step 6 (Issue 7): Returned Parcels Helpers, Tickets & List Actions
    # ------------------------------------------------------------------
    @classmethod
    def _monta_translate_return_reason(cls, raw_status):
        """
        Translate known Dutch Monta return reasons into simple English + next step,
        while preserving the original Monta text. Unknown texts are kept as-is.
        Returns (simple_reason, next_step_or_none, raw_text, is_known).
        """
        raw = re.sub(r"\s+", " ", str(raw_status or "").strip())
        low = raw.lower()
        if "geweigerd" in low or "refused" in low:
            return (
                "Refused",
                "Ask the customer if they still want the parcel.",
                raw,
                True,
            )
        if "verhuisd" in low or "moved" in low:
            return (
                "Customer moved",
                "Ask for the new address.",
                raw,
                True,
            )
        if (
            "onbekend of incorrect adres" in low
            or "incorrect adres" in low
            or "onbekend adres" in low
            or "adres onbekend" in low
            or "wrong address" in low
            or "unknown address" in low
        ):
            return (
                "Address unknown or wrong",
                "Check the address with the customer.",
                raw,
                True,
            )
        return (raw or "Returned", None, raw, False)

    def _monta_get_parcel_sent_at(self, meta=None):
        """Return best available UTC-naive datetime when this parcel was sent."""
        self.ensure_one()
        meta = meta or {}
        if getattr(self, "monta_last_push", False):
            val = self.monta_last_push
            return fields.Datetime.from_string(val) if isinstance(val, str) else val
        raw_shipped = meta.get("shipped_dt")
        if raw_shipped:
            try:
                if "monta.outbound.import.service" in self.env:
                    cfg = self.env["monta.config"].sudo().get_singleton()
                    tz_name = (cfg.warehouse_tz if cfg else "Europe/Amsterdam") or "Europe/Amsterdam"
                    parsed = self.env["monta.outbound.import.service"].sudo()._parse_monta_dt_to_utc_naive(
                        raw_shipped, tz_name
                    )
                    if parsed:
                        return parsed
            except Exception:
                pass
            if isinstance(raw_shipped, str):
                try:
                    dt = datetime.fromisoformat(raw_shipped.replace("Z", "+00:00"))
                    if dt.tzinfo is not None:
                        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
                    return dt
                except Exception:
                    pass
        for fld in ("monta_shipped_at", "date_done", "create_date"):
            val = getattr(self, fld, False)
            if val:
                return fields.Datetime.from_string(val) if isinstance(val, str) else val
        return False

    def _monta_get_delivery_address_text(self, meta=None):
        """
        Return the shipping address used for this parcel: prefer Monta's actual
        DeliveryAddress from status_raw when present, otherwise Odoo's delivery partner.
        """
        self.ensure_one()
        meta = meta or {}
        raw_json = meta.get("status_raw")
        if raw_json:
            try:
                parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
                if isinstance(parsed, dict):
                    order_dict = parsed.get("order") if isinstance(parsed.get("order"), dict) else parsed
                    consumer = order_dict.get("ConsumerDetails") if isinstance(order_dict, dict) else None
                    d_addr = None
                    if isinstance(consumer, dict) and isinstance(consumer.get("DeliveryAddress"), dict):
                        d_addr = consumer.get("DeliveryAddress")
                    elif isinstance(order_dict, dict) and isinstance(order_dict.get("DeliveryAddress"), dict):
                        d_addr = order_dict.get("DeliveryAddress")
                    if d_addr:
                        name_parts = [
                            (d_addr.get("Company") or "").strip(),
                            " ".join(
                                x for x in [
                                    (d_addr.get("FirstName") or "").strip(),
                                    (d_addr.get("LastName") or "").strip(),
                                ] if x
                            ),
                        ]
                        name_str = " / ".join(x for x in name_parts if x)
                        street_str = " ".join(
                            x for x in [
                                (d_addr.get("Street") or "").strip(),
                                str(d_addr.get("HouseNumber") or "").strip(),
                                str(d_addr.get("HouseNumberAddition") or "").strip(),
                            ] if x
                        )
                        city_str = " ".join(
                            x for x in [
                                (d_addr.get("PostalCode") or "").strip(),
                                (d_addr.get("City") or "").strip(),
                            ] if x
                        )
                        country_str = (d_addr.get("CountryCode") or "").strip()
                        parts = [x for x in (name_str, street_str, city_str, country_str) if x]
                        if parts:
                            return ", ".join(parts)
            except Exception:
                pass

        so = self.sale_id
        partner = self.partner_id or (so.partner_shipping_id if so else False) or (so.partner_id if so else False)
        if not partner:
            return "Unknown address"
        street_parts = [x for x in ((getattr(partner, "street", "") or "").strip(), (getattr(partner, "street2", "") or "").strip()) if x]
        city_parts = [x for x in ((getattr(partner, "zip", "") or "").strip(), (getattr(partner, "city", "") or "").strip()) if x]
        country = getattr(partner, "country_id", False)
        country_code = (getattr(country, "code", "") or getattr(country, "name", "") or "").strip() if country else ""
        parts = [
            (partner.name or "").strip(),
            " ".join(street_parts),
            " ".join(city_parts),
            country_code,
        ]
        cleaned = [p for p in parts if p]
        return ", ".join(cleaned) if cleaned else "Unknown address"

    @classmethod
    def _monta_format_invoice_payment_state(cls, inv):
        """Format a single account.move's payment_state in plain words."""
        state = (getattr(inv, "payment_state", "") or "").strip().lower()
        inv_name = getattr(inv, "name", None) or f"Invoice #{inv.id}"
        if state == "paid":
            return f"Paid ({inv_name}, payment_state: paid)"
        if state == "in_payment":
            return f"Paid / In payment ({inv_name}, payment_state: in_payment)"
        if state == "partial":
            rem = float(getattr(inv, "amount_residual", 0.0) or 0.0)
            tot = float(getattr(inv, "amount_total", 0.0) or 0.0)
            return f"Partially paid ({inv_name}, remaining {rem:.2f} of {tot:.2f}, payment_state: partial)"
        if state == "not_paid":
            return f"Not paid ({inv_name}, payment_state: not_paid)"
        if state == "reversed":
            return f"Reversed / Credited ({inv_name}, payment_state: reversed)"
        return f"{state or 'Unknown'} ({inv_name})"

    def _monta_is_subscription_order(self, so):
        if not so:
            return False
        if "subscription_state" in so._fields and getattr(so, "subscription_state", False):
            return True
        if "is_subscription" in so._fields and getattr(so, "is_subscription", False):
            return True
        if "plan_id" in so._fields and getattr(so, "plan_id", False):
            return True
        return False

    def _monta_get_delivery_payment_summary(self):
        """
        Determine whether THIS specific delivery is paid or not using account.move.payment_state
        for the invoice of THIS delivery (never blindly the newest invoice on the order).
        """
        self.ensure_one()
        so = self.sale_id
        is_sub = self._monta_is_subscription_order(so)
        extra_bits = []
        if getattr(self, "monta_mollie_payment_id", False):
            extra_bits.append(f"Mollie ref: {self.monta_mollie_payment_id}")
        if is_sub and getattr(so, "monta_ship_without_mollie", False):
            extra_bits.append("Ship Without Mollie enabled")
        suffix = f" [{' | '.join(extra_bits)}]" if extra_bits else ""

        # 1. Subscription renewal picking -> resolve THIS renewal's exact invoice
        if self._monta_is_renewal_picking():
            inv = self._monta_resolve_picking_invoice(so=so)
            if not inv and so and getattr(self, "monta_renewal_period_start", False):
                target_start = self.monta_renewal_period_start
                for cand in so.invoice_ids.filtered(lambda m: m.move_type == "out_invoice" and m.state == "posted"):
                    if self._monta_extract_invoice_deferred_start_date(cand) == target_start:
                        inv = cand
                        break
            if inv:
                return self._monta_format_invoice_payment_state(inv) + suffix
            return "Unknown (no linked invoice found for this renewal delivery)" + suffix

        # 2. First delivery of a subscription -> direct link OR oldest posted invoice (NEVER newest renewal)
        if is_sub and self._monta_is_first_delivery():
            inv = self.monta_renewal_invoice_id if getattr(self, "monta_renewal_invoice_id", False) else False
            if not inv and so:
                posted_all = so.invoice_ids.filtered(
                    lambda m: m.move_type == "out_invoice" and m.state == "posted"
                ).sorted(key=lambda m: (m.create_date or datetime(1970, 1, 1), m.id))
                non_rev = posted_all.filtered(
                    lambda m: getattr(m, "payment_state", "") != "reversed"
                    and not (hasattr(m, "reversal_move_ids") and m.reversal_move_ids)
                )
                inv = (non_rev[:1] or posted_all[:1])
            if inv:
                return self._monta_format_invoice_payment_state(inv) + suffix

        # 3. Normal non-subscription order (or fallback for uninvoiced first sub delivery)
        invs = []
        seen_inv_ids = set()
        if getattr(self, "monta_renewal_invoice_id", False):
            invs.append(self.monta_renewal_invoice_id)
            seen_inv_ids.add(self.monta_renewal_invoice_id.id)
        else:
            for move in self.move_ids:
                sale_line = getattr(move, "sale_line_id", False)
                if not sale_line:
                    continue
                for inv_line in getattr(sale_line, "invoice_lines", ()):
                    mv = getattr(inv_line, "move_id", False)
                    if (
                        mv
                        and mv.id not in seen_inv_ids
                        and getattr(mv, "move_type", "") == "out_invoice"
                        and getattr(mv, "state", "") == "posted"
                    ):
                        seen_inv_ids.add(mv.id)
                        invs.append(mv)
            if not invs and so and not is_sub:
                posted = so.invoice_ids.filtered(
                    lambda m: m.move_type == "out_invoice" and m.state == "posted"
                ).sorted(key=lambda m: (m.create_date or datetime(1970, 1, 1), m.id))
                invs = list(posted)

        if invs:
            invs.sort(key=lambda m: (m.create_date or datetime(1970, 1, 1), m.id))
            return "; ".join(self._monta_format_invoice_payment_state(i) for i in invs) + suffix

        # Fallback: check online payment transaction on SO if no posted invoice yet
        if so and "transaction_ids" in so._fields:
            for tx in getattr(so, "transaction_ids", ()):
                st = (getattr(tx, "state", "") or "").strip().lower()
                if st in ("done", "authorized"):
                    ref = (getattr(tx, "provider_reference", "") or getattr(tx, "reference", "") or "").strip()
                    ref_part = f" ({ref})" if ref else ""
                    return f"No posted invoice yet — online payment {st}{ref_part}" + suffix

        return "Not paid / No posted invoice found" + suffix

    def _monta_find_customer_open_tickets(self, company=None):
        """
        Read-only lookup of existing OPEN Helpdesk tickets for the same customer:
          - matching partner_id (delivery, order, shipping, or invoice partner), OR
          - matching partner_email (case-insensitive), OR
          - Correction 4: order name in ticket subject (whole-word match so C7601
            never matches C76012).
        Never modifies any of these tickets.
        Returns list of (ticket_ref, ticket_name, stage_name).
        """
        self.ensure_one()
        if "helpdesk.ticket" not in self.env:
            return []

        Ticket = self.env["helpdesk.ticket"].sudo()
        so = self.sale_id
        so_name = (so.name or "").strip() if so else ""
        company = company or self.company_id or (so.company_id if so else False) or self.env.company

        partners = [
            p for p in (
                self.partner_id,
                so.partner_id if so else False,
                getattr(so, "partner_shipping_id", False) if so else False,
                getattr(so, "partner_invoice_id", False) if so else False,
            ) if p
        ]
        partner_ids = sorted({p.id for p in partners if getattr(p, "id", False)})
        emails = sorted({
            (getattr(p, "email", "") or "").strip().lower()
            for p in partners
            if (getattr(p, "email", "") or "").strip()
        })

        exclude_ids = {
            int(getattr(self, "monta_return_ticket_id", 0) or 0),
            int(getattr(self, "monta_ticket_id", 0) or 0),
        } - {0}

        company_domain = []
        if company and "company_id" in Ticket._fields:
            company_domain = [("company_id", "in", [company.id, False])]

        found_by_id = {}

        def _collect(recs):
            for t in recs:
                if t.id in exclude_ids or t.id in found_by_id:
                    continue
                if not self._monta_ticket_is_open(t):
                    continue
                found_by_id[t.id] = t

        try:
            if partner_ids and "partner_id" in Ticket._fields:
                _collect(Ticket.search(company_domain + [("partner_id", "in", partner_ids)], order="id desc", limit=30))

            if emails and "partner_email" in Ticket._fields:
                for em in emails:
                    _collect(Ticket.search(company_domain + [("partner_email", "ilike", em)], order="id desc", limit=30))

            # Correction 4: Also search open tickets with the order name in the subject (whole word only)
            if so_name and len(so_name) >= 2:
                whole_word_re = re.compile(
                    r"(?<![A-Za-z0-9])" + re.escape(so_name) + r"(?![A-Za-z0-9])",
                    re.IGNORECASE,
                )
                subj_candidates = Ticket.search(
                    company_domain + [("name", "ilike", so_name)],
                    order="id desc",
                    limit=50,
                )
                matched = [t for t in subj_candidates if whole_word_re.search(str(getattr(t, "name", "") or ""))]
                _collect(matched)
        except Exception:
            _logger.exception("[Monta Return] Non-blocking error searching customer open tickets for %s", self.name)
            return []

        ordered = sorted(
            found_by_id.values(),
            key=lambda t: (getattr(t, "create_date", False) or datetime(1970, 1, 1), t.id),
            reverse=True,
        )[:10]

        results = []
        for t in ordered:
            t_ref = self._monta_ticket_display_ref(t)
            t_name = (getattr(t, "name", "") or "").strip()
            stage = getattr(t, "stage_id", False)
            stage_name = (getattr(stage, "name", "") or "").strip() if stage else ""
            results.append((t_ref, t_name, stage_name))
        return results

    def _monta_get_step5_ticket_context(self):
        """
        Inspect any existing Step 5 push-error ticket linked to this delivery.
        Returns (ticket_rec_or_none, ticket_ref, is_open, is_shared_sku).
        """
        self.ensure_one()
        step5_tid = int(getattr(self, "monta_ticket_id", 0) or 0)
        step5_ref = (getattr(self, "monta_ticket_ref", "") or "").strip()
        is_shared_sku = (getattr(self, "monta_ticket_kind", "") or "").strip() == "push_sku"
        if not step5_tid:
            return None, step5_ref, False, is_shared_sku
        if "helpdesk.ticket" not in self.env:
            return None, step5_ref or f"#{step5_tid}", False, is_shared_sku
        t = self.env["helpdesk.ticket"].sudo().browse(step5_tid)
        if not t.exists():
            return None, step5_ref or f"#{step5_tid}", False, is_shared_sku
        return t, step5_ref or self._monta_ticket_display_ref(t), self._monta_ticket_is_open(t), is_shared_sku

    def _monta_build_and_create_return_ticket(self, raw_status=None, meta=None, skip_fallback_alert=True):
        """
        Build the structured return ticket content and create ONE new Helpdesk ticket
        using Step 5's _monta_create_support_ticket() helper.
        Returns new ticket ID on success, or False on failure.
        """
        self.ensure_one()
        meta = meta or {}
        so = self.sale_id
        so_name = so.name if so else "-"
        wid = self.monta_webshop_order_id or "-"
        cust_name = (
            (self.partner_id.name if self.partner_id else "")
            or (so.partner_id.name if so and so.partner_id else "")
            or "Unknown customer"
        )
        company = self.company_id or (so.company_id if so else False) or self.env.company
        raw_text = (raw_status or self.monta_status or "").strip()
        delivery_msg = (meta.get("delivery_message") or "").strip()
        track_trace = (meta.get("track_trace") or self.monta_track_trace or "").strip()

        # Correction 3: Simple English reason + next step + original Dutch text
        simple_reason, next_step, raw_clean, is_known = self._monta_translate_return_reason(raw_text)
        if is_known:
            subject = f"Monta Return: {so_name} ({self.name}) — {simple_reason}. {next_step}"
            reason_display = simple_reason
            next_step_display = next_step
        else:
            subject = f"Monta Return: {so_name} ({self.name}) — {raw_clean or 'Returned'}"
            reason_display = raw_clean or "Returned"
            next_step_display = "Contact the customer and decide whether to reship or refund."

        address_text = self._monta_get_delivery_address_text(meta=meta)
        payment_text = self._monta_get_delivery_payment_summary()
        open_customer_tickets = self._monta_find_customer_open_tickets(company=company)
        step5_ticket, step5_ref, step5_is_open, step5_is_sku = self._monta_get_step5_ticket_context()

        if track_trace:
            tt_html = f'<a href="{html_escape(track_trace)}">{html_escape(track_trace)}</a>'
        else:
            tt_html = "Not available"

        step5_line = ""
        if step5_ref:
            state_lbl = "still open" if step5_is_open else "closed"
            step5_line = (
                f"<li><strong>Earlier push-error ticket ({state_lbl}):</strong> "
                f"{html_escape(step5_ref)}</li>"
            )

        if open_customer_tickets:
            cust_ticket_items = "".join(
                f"<li>{html_escape(ref)} — {html_escape(name)}"
                + (f" (Stage: {html_escape(st)})" if st else "")
                + "</li>"
                for ref, name, st in open_customer_tickets
            )
            cust_tickets_html = (
                f"<p><strong>Open tickets from the same customer (not modified):</strong></p>"
                f"<ul>{cust_ticket_items}</ul>"
            )
        else:
            cust_tickets_html = "<p><strong>Open tickets from the same customer:</strong> None found.</p>"

        orig_status_line = (
            f"<li><strong>Original Monta status:</strong> {html_escape(raw_clean)}</li>"
            if raw_clean
            else ""
        )
        extra_msg_line = (
            f"<li><strong>Monta message:</strong> {html_escape(delivery_msg)}</li>"
            if delivery_msg and delivery_msg.lower() != raw_clean.lower()
            else ""
        )

        body_html = (
            f"<p><strong>Parcel returned by carrier (no stock change, refund, or replacement was made).</strong></p>"
            f"<ul>"
            f"<li><strong>Order:</strong> {html_escape(so_name)}</li>"
            f"<li><strong>Delivery:</strong> {html_escape(self.name)}</li>"
            f"<li><strong>Monta Ref:</strong> {html_escape(wid)}</li>"
            f"<li><strong>Customer:</strong> {html_escape(cust_name)}</li>"
            f"<li><strong>Reason:</strong> {html_escape(reason_display)}</li>"
            f"<li><strong>Next step:</strong> {html_escape(next_step_display)}</li>"
            f"{orig_status_line}"
            f"{extra_msg_line}"
            f"<li><strong>Address used:</strong> {html_escape(address_text)}</li>"
            f"<li><strong>Track &amp; Trace:</strong> {tt_html}</li>"
            f"<li><strong>Paid status:</strong> {html_escape(payment_text)}</li>"
            f"{step5_line}"
            f"</ul>"
            f"{cust_tickets_html}"
        )

        tid = self._monta_create_support_ticket(
            kind="parcel_returned",
            reason=reason_display,
            action_hint=next_step_display,
            details=raw_clean,
            subject=subject,
            body_html=body_html,
            ticket_id_field="monta_return_ticket_id",
            ticket_ref_field="monta_return_ticket_ref",
            update_step5_tracking=False,
            always_new_if_empty_field=True,
            skip_fallback_alert=skip_fallback_alert,
        )
        if tid:
            self._monta_write_ticket_fields({
                "monta_return_ticket_error": False,
                "monta_return_notified": True,
            })
            # If delivery already has an OPEN per-delivery Step 5 ticket, post a short internal cross-reference
            if step5_ticket and step5_is_open and not step5_is_sku:
                new_ref = (getattr(self, "monta_return_ticket_ref", "") or f"#{tid}").strip()
                self._monta_post_ticket_internal_note(
                    step5_ticket,
                    Markup(
                        "<p>ℹ️ <strong>Monta Integration:</strong> Parcel for delivery "
                        "<strong>{}</strong> (Order <strong>{}</strong>) "
                        "was returned by the carrier ({}). "
                        "A new return ticket <strong>{}</strong> has been created.</p>"
                    ).format(self.name, so_name, reason_display, new_ref),
                    schedule_activity=False,
                )
        return tid

    def _monta_handle_returned_parcel(self, was_first_check=False, raw_status=None, meta=None, now=None):
        """
        Called ONLY when monta_status_group transitions into 'returned' (prev_group != 'returned').
        - Concurrency-safe via transaction advisory lock + monta_return_ticket_id / monta_return_notified.
        - Respects own switch (enable_returned_parcel_tickets, default OFF), start-date
          first-check cutoff (NO OLD RETURNS), and 30-day safety cap.
        - Correction 6: If ticket cannot be created, sends ONE internal alert and marks
          monta_return_ticket_error = 'ticket could not be made'.
        """
        self.ensure_one()
        now = now or fields.Datetime.now()
        if isinstance(now, str):
            now = fields.Datetime.from_string(now)

        if not self._monta_try_advisory_xact_lock("monta_return_ticket", self.id):
            return False

        if int(getattr(self, "monta_return_ticket_id", 0) or 0) or bool(getattr(self, "monta_return_notified", False)):
            return False

        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled or not getattr(cfg, "enable_returned_parcel_tickets", False):
            return False

        sent_at = self._monta_get_parcel_sent_at(meta=meta)
        start_dt = getattr(cfg, "returned_parcel_tickets_since", False)
        if isinstance(start_dt, str):
            start_dt = fields.Datetime.from_string(start_dt)

        # NO OLD RETURNS (rule 1): already returned at FIRST status check and sent before start date -> list only
        if was_first_check and start_dt and sent_at and sent_at < start_dt:
            return False

        # NO OLD RETURNS (rule 2): 30-day safety cap -> list only
        if sent_at and sent_at < (now - timedelta(days=30)):
            return False

        tid = self._monta_build_and_create_return_ticket(
            raw_status=raw_status,
            meta=meta,
            skip_fallback_alert=True,
        )
        if tid:
            return tid

        # Correction 6: Ticket could not be made -> mark reason on list + send ONE internal alert
        self._monta_write_ticket_fields({
            "monta_return_ticket_error": "ticket could not be made",
            "monta_return_notified": True,
        })
        so = self.sale_id
        so_name = so.name if so else "-"
        wid = self.monta_webshop_order_id or "-"
        simple_reason, next_step, raw_clean, is_known = self._monta_translate_return_reason(raw_status or self.monta_status)
        reason_line = f"{simple_reason} — {next_step}" if is_known else (raw_clean or "Returned")
        cfg.notify_alert(
            subject=f"Returned Parcel — Ticket Could Not Be Made ({so_name} / {self.name})",
            body_text=(
                f"Order: {so_name} | Delivery: {self.name} | Monta Ref: {wid}\n"
                f"Status: {reason_line}\n"
                f"Original Monta status: {raw_clean or '-'}\n"
                f"Reason: ticket could not be made. Open the Returned Parcels list or the delivery "
                f"and use the 'Make ticket' button once Helpdesk/team settings are checked."
            ),
            target_record=self,
        )
        return False

    def _monta_handle_return_reopened_delivered(self, raw_status=None, meta=None, now=None):
        """
        Handle the rare case where a parcel's status changes from 'returned' to 'delivered'
        (e.g. via manual Sync Monta or an open delivery re-checked by cron).
        Never auto-closes the return ticket, never auto-marks handled, never touches stock/refunds.
        """
        self.ensure_one()
        if getattr(self, "monta_return_reopened_delivered", False):
            return False

        self._monta_write_ticket_fields({"monta_return_reopened_delivered": True})
        so = self.sale_id
        so_name = so.name if so else "-"
        raw_clean = (raw_status or self.monta_status or "Delivered").strip()

        chatter_body = (
            f"ℹ️ Monta status update: Delivery {self.name} (Order {so_name}) changed from "
            f"Returned to Delivered ({raw_clean}). Please review before reshipping or refunding."
        )
        try:
            self._monta_post_internal_note(chatter_body, include_so=True)
        except Exception:
            pass

        tid = int(getattr(self, "monta_return_ticket_id", 0) or 0)
        if tid and "helpdesk.ticket" in self.env:
            ticket = self.env["helpdesk.ticket"].sudo().browse(tid)
            if ticket.exists():
                note_html = Markup(
                    "<p>ℹ️ <strong>Monta status update:</strong> Parcel for delivery "
                    "<strong>{}</strong> (Order <strong>{}</strong>) "
                    "changed from <em>Returned</em> to <em>Delivered</em> "
                    "({}). Please review before reshipping or refunding, "
                    "and close this ticket if no action is needed.</p>"
                ).format(self.name, so_name, raw_clean)
                self._monta_post_ticket_internal_note(
                    ticket,
                    note_html,
                    schedule_activity=self._monta_ticket_is_open(ticket),
                    activity_note=f"Parcel {self.name} ({so_name}) changed from Returned to Delivered ({raw_clean}).",
                )
        return True

    def _monta_handle_status_group_change(
        self,
        prev_group,
        new_group,
        was_first_check=False,
        raw_status=None,
        meta=None,
        now=None,
    ):
        """
        Single entry point called by BOTH SaleOrder._monta_sync_batch and
        StockPicking._monta_sync_batch (and therefore also the clean-up button).
        Non-blocking: runs inside its own savepoint so a Helpdesk issue NEVER rolls back
        the status write or Step 1's closing of an open delivery.
        """
        self.ensure_one()
        now = now or fields.Datetime.now()
        try:
            with self.env.cr.savepoint():
                if new_group == "returned":
                    if "monta_returned_at" in self._fields and not getattr(self, "monta_returned_at", False):
                        self._monta_write_ticket_fields({"monta_returned_at": now})
                    # Correction 2: ONLY at the change to 'returned' (never if already 'returned')
                    if prev_group != "returned":
                        self._monta_handle_returned_parcel(
                            was_first_check=was_first_check,
                            raw_status=raw_status,
                            meta=meta,
                            now=now,
                        )
                elif prev_group == "returned" and new_group == "delivered":
                    self._monta_handle_return_reopened_delivered(
                        raw_status=raw_status,
                        meta=meta,
                        now=now,
                    )
        except Exception:
            _logger.exception(
                "[Monta Return] Non-blocking error handling status group change (%s -> %s) on %s",
                prev_group, new_group, self.name,
            )

    def action_open_monta_return_ticket(self):
        """Open the linked return Helpdesk ticket from the delivery form or Returned Parcels list."""
        self.ensure_one()
        tid = int(getattr(self, "monta_return_ticket_id", 0) or 0)
        if not tid:
            raise UserError(_("No return support ticket is linked to this delivery."))
        if "helpdesk.ticket" not in self.env:
            raise UserError(_("The Helpdesk app is not installed in this database."))
        ticket = self.env["helpdesk.ticket"].sudo().browse(tid)
        if not ticket.exists():
            raise UserError(_("Return support ticket #%s no longer exists.") % tid)
        return {
            "type": "ir.actions.act_window",
            "name": _("Returned Parcel Support Ticket"),
            "res_model": "helpdesk.ticket",
            "res_id": ticket.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_monta_create_return_ticket(self):
        """
        Correction 6: Manual 'Make ticket' button on a returned delivery without a ticket
        (useful both when automatic ticket creation failed and for old returns).
        """
        self.ensure_one()
        if not self._monta_user_can_handle_returns():
            raise AccessError(_("Only internal users can create a return support ticket."))
        if self.picking_type_code != "outgoing" or getattr(self, "monta_bun_import", False):
            raise UserError(_("Return tickets can only be created for outgoing Monta deliveries."))
        if getattr(self, "monta_status_group", False) != "returned" and not getattr(self, "monta_returned_at", False):
            raise UserError(_("This delivery is not marked as returned."))
        if int(getattr(self, "monta_return_ticket_id", 0) or 0):
            raise UserError(
                _("A return support ticket (%s) already exists for this delivery.")
                % (self.monta_return_ticket_ref or f"#{self.monta_return_ticket_id}")
            )
        if "helpdesk.ticket" not in self.env or "helpdesk.team" not in self.env:
            raise UserError(_("The Helpdesk app is not installed in this database."))

        cfg = self.env["monta.config"].sudo().get_singleton()
        company = self.company_id or (self.sale_id.company_id if self.sale_id else False) or self.env.company
        team = cfg._resolve_support_ticket_team(company=company) if (cfg and hasattr(cfg, "_resolve_support_ticket_team")) else None
        if not team:
            raise UserError(_("Please choose a Support Ticket Team in Monta Configuration first."))

        tid = self._monta_build_and_create_return_ticket(
            raw_status=self.monta_status,
            meta=None,
            skip_fallback_alert=True,
        )
        if not tid:
            self._monta_write_ticket_fields({"monta_return_ticket_error": "ticket could not be made"})
            raise UserError(_("Return support ticket could not be made. Check Monta Logs for details."))

        return self.action_open_monta_return_ticket()

    def action_monta_mark_return_handled(self):
        """
        Correction 5: Mark selected returned parcel(s) as handled.
        Saves who and when WITHOUT posting chatter notes on every delivery,
        and writes ONE line in monta.sale.log with the number marked.
        """
        if not self._monta_user_can_handle_returns():
            raise AccessError(_("Only internal users can mark returned parcels as handled."))

        to_mark = self.filtered(
            lambda p: (
                getattr(p, "monta_status_group", False) == "returned"
                or bool(getattr(p, "monta_return_reopened_delivered", False))
            )
            and not bool(getattr(p, "monta_return_handled", False))
        )
        now = fields.Datetime.now()
        user = getattr(self.env, "user", False)
        user_id = user.id if user else False
        user_name = (getattr(user, "name", "") or "User") if user else "User"

        if to_mark:
            to_mark.sudo().write({
                "monta_return_handled": True,
                "monta_return_handled_by": user_id,
                "monta_return_handled_at": now,
            })
            if "monta.sale.log" in self.env:
                self.env["monta.sale.log"].sudo().log_event(
                    name=f"Returned Parcels Marked Handled ({len(to_mark)})",
                    payload={
                        "action": "mark_selected_handled",
                        "count": len(to_mark),
                        "user": user_name,
                        "handled_at": fields.Datetime.to_string(now),
                    },
                    level="info",
                    category="returned_parcels",
                )

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Returned Parcels Updated"),
                "message": _(
                    "Marked %(count)d returned parcel(s) as handled.",
                    count=len(to_mark),
                ),
                "type": "success" if to_mark else "info",
                "sticky": False,
            },
        }

    def action_monta_unmark_return_handled(self):
        """Clear handled flag on selected returned parcel(s) (internal users only)."""
        if not self._monta_user_can_handle_returns():
            raise AccessError(_("Only internal users can update returned parcel handling status."))
        to_unmark = self.filtered(lambda p: bool(getattr(p, "monta_return_handled", False)))
        if to_unmark:
            to_unmark.sudo().write({
                "monta_return_handled": False,
                "monta_return_handled_by": False,
                "monta_return_handled_at": False,
            })
        return True

    @api.model
    def _monta_mark_old_returns_handled(self, cfg=None):
        """
        Correction 5: Admin bulk action to mark all old unhandled returned parcels
        (without a return ticket and without a ticket failure) as handled at once.
        Saves only who and when (ZERO chatter notes on deliveries) and writes ONE
        line in monta.sale.log with the count.
        """
        if not (
            (hasattr(self.env, "is_superuser") and self.env.is_superuser())
            or (
                getattr(self.env, "user", False)
                and hasattr(self.env.user, "has_group")
                and self.env.user.has_group("base.group_system")
            )
        ):
            raise AccessError(_("Only Monta Administrators can mark all old returns as handled."))

        cfg = cfg or self.env["monta.config"].sudo().get_singleton()
        now = fields.Datetime.now()
        start_dt = getattr(cfg, "returned_parcel_tickets_since", False) if cfg else False
        if isinstance(start_dt, str):
            start_dt = fields.Datetime.from_string(start_dt)
        cutoff = start_dt or (now - timedelta(days=30))

        candidates = self.sudo().search([
            ("picking_type_code", "=", "outgoing"),
            ("monta_bun_import", "=", False),
            ("monta_return_handled", "=", False),
            "|",
            ("monta_status_group", "=", "returned"),
            ("monta_return_reopened_delivered", "=", True),
        ])

        old_ids = []
        for p in candidates:
            if int(getattr(p, "monta_return_ticket_id", 0) or 0):
                continue
            if (getattr(p, "monta_return_ticket_error", "") or "").strip():
                continue
            sent_at = p._monta_get_parcel_sent_at()
            if sent_at and sent_at < cutoff:
                old_ids.append(p.id)

        user = getattr(self.env, "user", False)
        user_id = user.id if user else False
        user_name = (getattr(user, "name", "") or "Admin") if user else "Admin"

        if old_ids:
            self.sudo().browse(old_ids).write({
                "monta_return_handled": True,
                "monta_return_handled_by": user_id,
                "monta_return_handled_at": now,
            })

        if "monta.sale.log" in self.env:
            self.env["monta.sale.log"].sudo().log_event(
                name=f"Old Returned Parcels Marked Handled ({len(old_ids)})",
                payload={
                    "action": "mark_old_returns_handled",
                    "count": len(old_ids),
                    "cutoff": fields.Datetime.to_string(cutoff),
                    "user": user_name,
                    "handled_at": fields.Datetime.to_string(now),
                },
                level="info",
                category="returned_parcels",
            )
        return len(old_ids)

    @api.model
    def action_open_returned_parcels(self):
        """Open the 'Returned Parcels' list with 'Not Handled Yet' as default filter."""
        view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_returned_parcels_list",
            raise_if_not_found=False,
        )
        search_view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_returned_parcels_search",
            raise_if_not_found=False,
        )
        action = {
            "type": "ir.actions.act_window",
            "name": _("Returned Parcels"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": [
                ("picking_type_code", "=", "outgoing"),
                ("monta_bun_import", "=", False),
                "|",
                ("monta_status_group", "=", "returned"),
                ("monta_return_reopened_delivered", "=", True),
            ],
            "context": {"search_default_not_handled": 1},
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action

    @api.model
    def _monta_classify_pending_error_kind(self, status_code=0, is_get_verify=False):
        prefix = "get" if is_get_verify else "post"
        if status_code == 429:
            return f"{prefix}_429"
        if status_code == 408:
            return f"{prefix}_timeout"
        if isinstance(status_code, int) and status_code >= 500:
            return f"{prefix}_5xx"
        if not status_code:
            return f"{prefix}_timeout"
        return f"{prefix}_{status_code}"

    def _monta_record_push_pending(
        self,
        sale_order,
        pending_msg,
        webshop_order_id=None,
        is_renewal=False,
        status_code=0,
        body=None,
        error_kind=None,
        needs_get_check=None,
    ):
        """
        Keep delivery in 'pending' after a transient failure (timeout, network error,
        429, 5xx, or failed verification GET) or a settings/auth error (401/403/origin/guard).
        - Back-off schedule: 5 min, 15 min, then 60 min between retries.
        - Posts a chatter note ONLY on the first transient failure or when the error
          kind changes; otherwise updates monta_push_error without spamming notes.
        - Resolves any open outbound_push monta.confirmation.retry so ONLY the
          recovery cron retries this delivery.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        kind = error_kind or self._monta_classify_pending_error_kind(status_code=status_code)
        prev_kind = (self.monta_push_last_error_kind or "").strip()
        should_post_note = (not prev_kind) or (prev_kind != kind)

        attempts = int(self.monta_push_attempts or 0) + 1
        delay_mins = 5 if attempts == 1 else (15 if attempts == 2 else 60)
        next_retry_at = now + timedelta(minutes=delay_mins)

        write_vals = {
            "monta_pushed": False,
            "monta_push_state": "pending",
            "monta_push_queued_at": now,
            "monta_push_error": pending_msg,
            "monta_push_attempts": attempts,
            "monta_push_next_retry_at": next_retry_at,
            "monta_push_last_error_kind": kind,
        }
        if "monta_push_first_failed_at" in self._fields and not getattr(self, "monta_push_first_failed_at", False):
            write_vals["monta_push_first_failed_at"] = now
        if needs_get_check is not None and "monta_push_needs_get_check" in self._fields:
            write_vals["monta_push_needs_get_check"] = bool(needs_get_check)
        self.sudo().write(write_vals)
        if webshop_order_id and sale_order:
            Status = self.env["monta.order.status"].sudo()
            vals_pend = {
                "status": "Not sent",
                "status_code": status_code,
                "source": "orders",
                "status_raw": json.dumps(body if body is not None else {"pending": pending_msg}, ensure_ascii=False),
                "last_sync": now,
            }
            if is_renewal:
                Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_pend)
            else:
                Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_pend)

        # Resolve any existing outbound_push retry so only the recovery cron sends it again
        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")

        if should_post_note:
            label = self._monta_delivery_label()
            msg = f"⏳ Monta Integration: {label} {self.name} ({webshop_order_id or 'no ref'}) stays pending and will be retried: {pending_msg}"
            _monta_post_note_sudo(self, msg, subtype_xmlid="mail.mt_note")
            if sale_order:
                _monta_post_note_sudo(sale_order, msg, subtype_xmlid="mail.mt_note")

    def _monta_make_webshop_order_id(self, so, invoice=None):
        self.ensure_one()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        fixed_mode = bool(cfg and cfg.use_fixed_renewal_order_id)
        so_name = (so.name or "").replace("/", "-")
        prefix = "Test " if cfg and cfg.is_staging_mode else ""
        base_webshop_id = f"{prefix}{so.name}"

        if self.monta_webshop_order_id:
            # Exception: delivery marked as extra after an error (NEVER while pending or sent)
            if (
                fixed_mode
                and self.monta_is_extra_delivery
                and not self.monta_pushed
                and self.monta_push_state == "error"
            ):
                old_wid = self.monta_webshop_order_id
                new_wid = self._monta_next_extra_webshop_order_id(so, prefix)
                upd_vals = {"monta_webshop_order_id": new_wid}
                if "monta_push_needs_get_check" in self._fields:
                    upd_vals["monta_push_needs_get_check"] = False
                self.write(upd_vals)
                label = self._monta_delivery_label()
                note = (
                    f"ℹ️ Monta Integration: {label} {self.name} marked as extra delivery after error — "
                    f"changed Monta order number from {old_wid} to {new_wid}."
                )
                _monta_post_note_sudo(self, note, subtype_xmlid="mail.mt_note")
                if so:
                    _monta_post_note_sudo(so, note, subtype_xmlid="mail.mt_note")
                return new_wid
            return self.monta_webshop_order_id

        # Switch OFF: preserve legacy behaviour completely
        if not fixed_mode:
            if getattr(self, "monta_block_auto_push_backorder", False) and self.monta_is_extra_delivery:
                webshop_order_id = self._monta_next_extra_webshop_order_id(so, prefix)
                self.write({"monta_webshop_order_id": webshop_order_id})
                return webshop_order_id
            other_picking = self.search([
                ("sale_id", "=", so.id),
                ("id", "!=", self.id),
                "|",
                ("monta_webshop_order_id", "=", base_webshop_id),
                ("monta_webshop_order_id", "=", so.name),
            ], limit=1)

            Status = self.env["monta.order.status"].sudo()
            status_sent = Status.search([
                ("order_name", "in", [base_webshop_id, so.name]),
                ("status", "in", ["Sent", "sent"]),
                ("picking_id", "!=", False),
                ("picking_id", "!=", self.id),
            ], limit=1)

            if self._monta_is_first_delivery() and not other_picking and not status_sent:
                webshop_order_id = base_webshop_id
            else:
                webshop_order_id = f"{prefix}{so_name}-PICK{self.id}"

            self.write({"monta_webshop_order_id": webshop_order_id})
            return webshop_order_id

        # Switch ON: explicit manual extra delivery gets -EXTRA<n>
        if self.monta_is_extra_delivery:
            webshop_order_id = self._monta_next_extra_webshop_order_id(so, prefix)
            self.write({"monta_webshop_order_id": webshop_order_id})
            return webshop_order_id

        invoice = invoice or self._monta_resolve_picking_invoice(so)
        is_renewal_pick = self._monta_is_renewal_picking()

        other_picking = self.search([
            ("sale_id", "=", so.id),
            ("id", "!=", self.id),
            "|",
            ("monta_webshop_order_id", "=", base_webshop_id),
            ("monta_webshop_order_id", "=", so.name),
        ], limit=1)

        Status = self.env["monta.order.status"].sudo()
        status_sent = Status.search([
            ("order_name", "in", [base_webshop_id, so.name]),
            ("status", "in", ["Sent", "sent"]),
            ("picking_id", "!=", False),
            ("picking_id", "!=", self.id),
        ], limit=1)

        can_use_base = self._monta_is_first_delivery() and not other_picking and not status_sent
        if is_renewal_pick or invoice:
            can_use_base = can_use_base and self._monta_is_first_posted_invoice(so, invoice)

        if can_use_base:
            blocking = self._monta_find_blocking_other_picking(
                so=so,
                webshop_order_id=base_webshop_id,
                invoice=invoice,
            )
            if blocking:
                self._monta_record_push_error(
                    so,
                    f"Another delivery ({blocking.name}) already covers order {base_webshop_id} / "
                    f"invoice {invoice.name if invoice else 'initial'}. {_COPY_EXTRA_HINT}",
                )
                return False

            vals = {"monta_webshop_order_id": base_webshop_id}
            if invoice and not self.monta_renewal_invoice_id:
                vals["monta_renewal_invoice_id"] = invoice.id
            period_start = self._monta_extract_invoice_deferred_start_date(invoice) if invoice else False
            if period_start and not self.monta_renewal_period_start:
                vals["monta_renewal_period_start"] = period_start
            self.write(vals)
            return base_webshop_id

        if is_renewal_pick:
            # Copy guard by invoice first (before checking date/assigning number)
            if invoice:
                blocking_inv = self._monta_find_blocking_other_picking(so=so, invoice=invoice)
                if blocking_inv:
                    self._monta_record_push_error(
                        so,
                        f"Another delivery ({blocking_inv.name}) already exists for invoice {invoice.name}. {_COPY_EXTRA_HINT}",
                    )
                    return False

            # Period start date: strictly deferred_start_date only (no fallbacks)
            period_start = self._monta_extract_invoice_deferred_start_date(invoice)
            if not period_start:
                inv_label = invoice.name if invoice else "none"
                self._monta_record_push_error(
                    so,
                    f"Missing renewal period start date (deferred_start_date) on invoice {inv_label}. "
                    f"Delivery left open and not sent.",
                )
                return False

            webshop_order_id = f"{prefix}{so_name}-{period_start.strftime('%Y%m%d')}"
            blocking_wid = self._monta_find_blocking_other_picking(
                so=so,
                webshop_order_id=webshop_order_id,
                invoice=invoice,
            )
            if blocking_wid:
                self._monta_record_push_error(
                    so,
                    f"Another delivery ({blocking_wid.name}) already uses {webshop_order_id}. {_COPY_EXTRA_HINT}",
                )
                return False

            vals = {
                "monta_webshop_order_id": webshop_order_id,
                "monta_renewal_period_start": period_start,
            }
            if invoice and not self.monta_renewal_invoice_id:
                vals["monta_renewal_invoice_id"] = invoice.id
            self.write(vals)
            return webshop_order_id

        # Backorders and other second deliveries of normal (non-subscription) orders keep -PICK<id>
        webshop_order_id = f"{prefix}{so_name}-PICK{self.id}"
        self.write({"monta_webshop_order_id": webshop_order_id})
        return webshop_order_id

    def _prepare_monta_lines(self):
        """Build Monta lines from stock moves in the picking."""
        self.ensure_one()
        if not self.sale_id:
            return []

        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        use_uom = bool(cfg and getattr(cfg, "convert_uom_and_check_whole_qty", False))

        components = []
        # Use move_ids for better compatibility across Odoo versions/configs
        for m in self.move_ids:
            if m.product_id and m.product_uom_qty > 0:
                if use_uom and hasattr(self.sale_id, "_monta_convert_qty_to_product_uom"):
                    conv_qty = self.sale_id._monta_convert_qty_to_product_uom(
                        m.product_id, m.product_uom_qty, getattr(m, "product_uom", False)
                    )
                    components.append((m.product_id, conv_qty))
                else:
                    components.append((m.product_id, m.product_uom_qty))

        lines = self.sale_id._prepare_monta_lines_from_components(components)

        # Log the specific lines being sent
        product_summary = ", ".join([f"{l['Sku']} (qty {l['OrderedQuantity']})" for l in lines])
        _logger.info("[Monta Push] %s: Preparing payload with %s products: %s", self.name, len(lines), product_summary)

        return lines

    def _monta_post_address_warnings_once(self, warnings):
        """
        Step 7 (Rules 4c & 4g): Post ONE internal warning on the delivery when no house
        number was found and/or delivery country was empty (defaulted to NL).
        Deduplicated via monta_address_warning_flags so retries never post duplicates.
        Never writes customer names or addresses to the server log.
        """
        self.ensure_one()
        if not warnings:
            return False
        raw_prev = (getattr(self, "monta_address_warning_flags", "") or "").strip()
        posted = {w.strip() for w in raw_prev.split(",") if w.strip()}
        new_flags = [w for w in warnings if w not in posted]
        if not new_flags:
            return False

        parts = []
        if "no_house_number" in new_flags:
            parts.append(
                "No house number was found on the delivery address; sent with full street text and fallback house number 1."
            )
        if "empty_country" in new_flags:
            parts.append("Delivery country was empty; defaulted to NL.")
        if not parts:
            return False

        msg = f"⚠️ Monta Integration: Delivery {self.name} — {' '.join(parts)}"
        self._monta_post_internal_note(msg, include_so=False)

        updated = ",".join(sorted(posted.union(new_flags)))
        if "monta_address_warning_flags" in self._fields:
            self.sudo().write({"monta_address_warning_flags": updated})
        return True

    def _monta_handle_missing_delivery_address(
        self,
        sale_order,
        webshop_order_id,
        is_renewal,
        missing_fields,
        cfg,
        smart_errors,
    ):
        """
        Step 7 (Rule 4d): Stop push BEFORE calling Monta when delivery street, postal code,
        or city is empty. Sets a clear error naming the missing field(s), clears any retry,
        and creates ONE Step 5 support ticket (zero customer emails) when Step 5 is ON,
        or sends the existing internal alert with no ticket when Step 5 is OFF.
        Never logs customer names or addresses to the server log.
        """
        self.ensure_one()
        fields_str = ", ".join(missing_fields)
        plain_reason = f"Missing delivery address field(s): {fields_str}."
        action_hint = (
            f"Fill in the missing delivery address field(s) ({fields_str}) on the delivery contact, "
            f"then click 'Push to Monta' on delivery {self.name}."
        )
        err_msg = f"{plain_reason} {action_hint}"

        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")

        self._monta_record_push_error(
            sale_order,
            err_msg,
            webshop_order_id=webshop_order_id,
            is_renewal=is_renewal,
            status_code=0,
            body={"error": plain_reason, "missing_fields": list(missing_fields)},
            record_retry=False,
        )
        _logger.warning(
            "[Monta Address] %s: blocked push before API call — missing delivery field(s): %s",
            self.name,
            fields_str,
        )

        if smart_errors:
            ticket_kind = "push_postcode" if list(missing_fields) == ["postal code"] else "push_street"
            self._monta_create_support_ticket(
                kind=ticket_kind,
                reason=plain_reason,
                action_hint=action_hint,
                details=err_msg,
            )
        else:
            alert_key = ",".join(sorted(missing_fields))
            prev_key = (getattr(self, "monta_address_error_alert_key", "") or "").strip()
            if prev_key != alert_key:
                if "monta_address_error_alert_key" in self._fields:
                    self.sudo().write({"monta_address_error_alert_key": alert_key})
                if cfg and hasattr(cfg, "notify_alert"):
                    so_name = sale_order.name if sale_order else "-"
                    cfg.notify_alert(
                        subject=f"Missing Delivery Address Field(s): {self.name}",
                        body_text=f"Order: {so_name} | Delivery: {self.name}\n{err_msg}",
                        target_record=self,
                    )
        return False

    @api.model
    def _monta_qty_in_product_uom(self, product, qty, uom=None):
        """Convert qty from uom into product.uom_id without premature rounding."""
        qty_f = float(qty or 0.0)
        prod_uom = getattr(product, "uom_id", False)
        if not uom or not prod_uom:
            return qty_f
        from_id = uom if isinstance(uom, int) else getattr(uom, "id", None)
        to_id = prod_uom if isinstance(prod_uom, int) else getattr(prod_uom, "id", None)
        if not from_id or not to_id or from_id == to_id:
            return qty_f
        if isinstance(uom, int) and "uom.uom" in self.env:
            uom = self.env["uom.uom"].sudo().browse(uom)
        if isinstance(prod_uom, int) and "uom.uom" in self.env:
            prod_uom = self.env["uom.uom"].sudo().browse(prod_uom)
        compute_fn = getattr(uom, "_compute_quantity", None)
        if not callable(compute_fn):
            return qty_f
        try:
            return float(compute_fn(qty_f, prod_uom, round=False))
        except TypeError:
            return float(compute_fn(qty_f, prod_uom))

    @api.model
    def _monta_renewal_inv_line_free_paid(self, invoice, inv_line):
        """
        Return (is_free, is_paid) based on price_total rounded with the invoice currency.
        Matches SaleOrder._monta_invoice_line_free_paid.
        """
        currency = getattr(invoice, "currency_id", False) or getattr(inv_line, "currency_id", False)
        raw_total = getattr(inv_line, "price_total", None)
        if raw_total is None:
            raw_total = getattr(inv_line, "price_subtotal", None)
        if raw_total is None:
            unit = float(getattr(inv_line, "price_unit", 0.0) or 0.0)
            qty = float(getattr(inv_line, "quantity", 0.0) or 0.0)
            disc = float(getattr(inv_line, "discount", 0.0) or 0.0)
            raw_total = unit * qty * (1.0 - disc / 100.0)
        raw_total = float(raw_total or 0.0)

        if currency and callable(getattr(currency, "round", None)):
            rounded_total = float(currency.round(raw_total))
        else:
            rounded_total = round(raw_total, 2)

        if currency and callable(getattr(currency, "is_zero", None)):
            is_free = bool(currency.is_zero(rounded_total))
        else:
            is_free = abs(rounded_total) <= 1e-6

        is_paid = (not is_free) and (rounded_total > 0.0)
        return is_free, is_paid

    def _monta_check_renewal_against_invoice(self, sale_order):
        """
        1.4.01 last pre-send check for renewal deliveries only.
        Returns None when push may proceed, or a dict with mismatch details to block:
          {"invoice_name": ..., "reason": ..., "action_hint": ..., "error_msg": ..., "note_key": ...}

        Rules:
          - Only outgoing renewal deliveries NOT marked as extra (monta_is_extra_delivery).
          - Returns, extra deliveries, and normal orders are not checked.
          - If no renewal invoice is found, log a warning and do not block.
          - Checks ALL lines of the invoice (supports combined invoices across multiple SOs)
            and checks x_moyee_is_removed on each move's own sale_line_id.
          - Only storable/consumable products; compared in each product's own UoM.
          - Negative invoice lines count as 0.
          - Removed sale lines: block ONLY when their invoice line is free (price_total == 0)
            or absent; paid removed lines (price_total > 0) are allowed and count with their
            normal invoice quantity. Only free removed invoice lines count as 0.
          - Kits/bundles: compared pre-split (unexploded moves directly; Odoo-exploded phantom
            BoM moves reconstructed to parent kit qty via bom_line_id + expand_to_leaf_components).
          - Microlots: compared by sale_line_id first, then by SKU (with product_id fallback
            when a product/kit has no own SKU).
        """
        self.ensure_one()
        if self.picking_type_code != "outgoing":
            return None
        if not self._monta_is_renewal_picking():
            return None
        if getattr(self, "monta_is_extra_delivery", False):
            return None

        invoice = self._monta_resolve_picking_invoice(sale_order)
        if not invoice:
            _logger.warning(
                "[Monta Renewal Check] %s (SO %s): no renewal invoice found — skipping pre-send check.",
                self.name,
                sale_order.name if sale_order else "-",
            )
            return None

        inv_sudo = invoice.sudo()
        if not hasattr(inv_sudo, "invoice_line_ids"):
            _logger.warning(
                "[Monta Renewal Check] %s (SO %s): renewal invoice %s has no invoice_line_ids — skipping check.",
                self.name,
                sale_order.name if sale_order else "-",
                getattr(inv_sudo, "name", invoice.id),
            )
            return None

        from collections import defaultdict
        from ..utils.sku import resolve_sku
        from ..utils.pack import expand_to_leaf_components

        has_removed_field = (
            "sale.order.line" in self.env
            and "x_moyee_is_removed" in self.env["sale.order.line"]._fields
        )

        def _rec_id(val):
            if not val:
                return None
            return val if isinstance(val, int) else getattr(val, "id", None)

        def _resolve_sl(val):
            if not val:
                return False
            if isinstance(val, int):
                return self.env["sale.order.line"].sudo().browse(val) if "sale.order.line" in self.env else False
            return val.sudo() if hasattr(val, "sudo") else val

        def _sku_and_key(prod):
            sku, _src = resolve_sku(prod, env=self.env, allow_synthetic=False)
            sku_clean = (sku or "").strip()
            sku_up = sku_clean.upper()
            key = ("sku", sku_up) if sku_up else ("prod", prod.id)
            label = sku_clean or getattr(prod, "display_name", False) or getattr(prod, "name", False) or str(prod.id)
            return key, label

        # ── 1. Collect allowed quantities from ALL invoice lines ─────────────
        inv_by_sl = defaultdict(float)
        inv_sl_key = {}
        inv_sl_label = {}
        inv_by_key = defaultdict(float)
        paid_sl_ids = set()

        for inv_line in inv_sudo.invoice_line_ids:
            prod = getattr(inv_line, "product_id", False)
            if not prod or getattr(prod, "type", False) not in ("product", "consu"):
                continue
            raw_qty = float(getattr(inv_line, "quantity", 0.0) or 0.0)
            if raw_qty <= 0.0:
                continue  # Negative invoice lines count as 0

            sale_lines = getattr(inv_line, "sale_line_ids", False) or ()
            is_removed = bool(
                has_removed_field
                and sale_lines
                and all(bool(getattr(sl, "x_moyee_is_removed", False)) for sl in sale_lines)
            )
            _is_free, is_paid = StockPicking._monta_renewal_inv_line_free_paid(self, inv_sudo, inv_line)

            if is_removed and not is_paid:
                # Only free (unpaid) removed invoice lines count as 0
                continue

            inv_uom = getattr(inv_line, "product_uom_id", False) or getattr(prod, "uom_id", False)
            qty_prod = StockPicking._monta_qty_in_product_uom(self, prod, raw_qty, inv_uom)
            key, label = _sku_and_key(prod)
            inv_by_key[key] += qty_prod

            for sl in sale_lines:
                if is_paid:
                    paid_sl_ids.add(sl.id)
                inv_by_sl[sl.id] += qty_prod
                inv_sl_key.setdefault(sl.id, key)
                inv_sl_label.setdefault(sl.id, label)

        # ── 2. Collect delivery quantities (pre-split for kits) & check removed sale lines ──
        removed_violations = {}  # sl_id -> {"label": ..., "deliv_qty": ...}
        exploded_kit_groups = {}  # (sl_id_or_None, kit_prod_id) -> {"sale_line": ..., "kit_product": ..., "components": {prod_id: {"product": ..., "qty": ...}}}
        delivery_items = []

        for move in self.move_ids:
            if getattr(move, "state", "") == "cancel":
                continue
            prod = getattr(move, "product_id", False)
            if not prod or getattr(prod, "type", False) not in ("product", "consu"):
                continue
            raw_m_qty = float(getattr(move, "product_uom_qty", 0.0) or 0.0)
            if raw_m_qty <= 1e-6:
                continue

            move_uom = getattr(move, "product_uom", False) or getattr(prod, "uom_id", False)
            qty_prod = StockPicking._monta_qty_in_product_uom(self, prod, raw_m_qty, move_uom)
            sale_line = getattr(move, "sale_line_id", False)
            sl_sudo = _resolve_sl(sale_line)
            sl_id_val = _rec_id(sl_sudo) or _rec_id(sale_line)

            # Check removed sale line directly on move.sale_line_id (works across multi-SO invoices)
            if (
                has_removed_field
                and sl_sudo
                and sl_id_val
                and bool(getattr(sl_sudo, "x_moyee_is_removed", False))
                and sl_id_val not in paid_sl_ids
            ):
                rep_prod = getattr(sl_sudo, "product_id", False) or prod
                _rkey, rlabel = _sku_and_key(rep_prod)
                entry = removed_violations.setdefault(
                    sl_id_val, {"label": rlabel, "deliv_qty": 0.0, "is_kit_exploded": False}
                )
                bom_l = getattr(move, "bom_line_id", False)
                if bom_l and getattr(getattr(bom_l, "bom_id", False), "type", None) == "phantom":
                    entry["is_kit_exploded"] = True
                    # Reconstruct kit qty below or use sale_line qty as fallback display
                    entry["deliv_qty"] = max(entry["deliv_qty"], float(getattr(sl_sudo, "product_uom_qty", 0.0) or qty_prod))
                else:
                    entry["deliv_qty"] += qty_prod
                continue

            # Kit pre-split reconstruction when Odoo mrp already exploded a phantom BoM on confirm
            bom_line = getattr(move, "bom_line_id", False)
            bom = getattr(bom_line, "bom_id", False) if bom_line else False
            if bom_line and bom and getattr(bom, "type", None) == "phantom":
                kit_prod = False
                if sl_sudo and getattr(sl_sudo, "product_id", False):
                    kit_prod = sl_sudo.product_id
                else:
                    kit_prod = getattr(bom, "product_id", False) or getattr(
                        getattr(bom, "product_tmpl_id", False), "product_variant_id", False
                    )
                if kit_prod:
                    gkey = (sl_id_val, kit_prod.id)
                    grp = exploded_kit_groups.setdefault(
                        gkey,
                        {"sale_line_id": sl_id_val, "kit_product": kit_prod, "components": {}},
                    )
                    comp_entry = grp["components"].setdefault(
                        prod.id, {"product": prod, "qty": 0.0}
                    )
                    comp_entry["qty"] += qty_prod
                    continue

            delivery_items.append({
                "sale_line_id": sl_id_val,
                "product": prod,
                "qty": qty_prod,
            })

        # Collapse exploded phantom BoM component moves back into parent kit quantities
        for (_sl_id, _kit_id), grp in exploded_kit_groups.items():
            kit_prod = grp["kit_product"]
            leaves = expand_to_leaf_components(
                self.env, self.company_id.id, kit_prod, 1.0, convert_uom=True
            )
            expected_per_kit = defaultdict(float)
            for leaf_p, leaf_q in leaves:
                if leaf_p and float(leaf_q or 0.0) > 0.0:
                    expected_per_kit[leaf_p.id] += float(leaf_q)

            implied_kits = []
            for comp_prod_id, comp_entry in grp["components"].items():
                exp_q = expected_per_kit.get(comp_prod_id, 0.0)
                if exp_q > 1e-9:
                    implied_kits.append(comp_entry["qty"] / exp_q)
                else:
                    delivery_items.append({
                        "sale_line_id": None,
                        "product": comp_entry["product"],
                        "qty": comp_entry["qty"],
                    })
            if implied_kits:
                delivery_items.append({
                    "sale_line_id": grp["sale_line_id"],
                    "product": kit_prod,
                    "qty": max(implied_kits),
                })

        # ── 3. Compare delivery vs invoice: by sale_line_id first, then by SKU ──
        qty_violations = []  # list of (kind_tag, label, deliv_qty, inv_qty)

        # Pass 1: by sale_line_id (handles microlots with different product on the same SO line)
        deliv_by_sl = defaultdict(float)
        for item in delivery_items:
            sl_id_item = item["sale_line_id"]
            if sl_id_item and sl_id_item in inv_by_sl:
                deliv_by_sl[sl_id_item] += item["qty"]

        sl_violated_keys = set()
        for sl_id, d_qty in sorted(deliv_by_sl.items()):
            i_qty = inv_by_sl.get(sl_id, 0.0)
            if d_qty > i_qty + 1e-6:
                key = inv_sl_key.get(sl_id)
                label = inv_sl_label.get(sl_id) or str(sl_id)
                sl_violated_keys.add((key, round(d_qty, 4), round(i_qty, 4)))
                qty_violations.append(("qty", label, d_qty, i_qty))

        # Pass 2: total by SKU (or product_id fallback when no SKU) across the whole invoice
        deliv_by_key = defaultdict(float)
        deliv_key_label = {}
        for item in delivery_items:
            sl_id_item = item["sale_line_id"]
            prod = item["product"]
            if sl_id_item and sl_id_item in inv_sl_key:
                key = inv_sl_key[sl_id_item]
                label = inv_sl_label.get(sl_id_item) or _sku_and_key(prod)[1]
            else:
                key, label = _sku_and_key(prod)
            deliv_by_key[key] += item["qty"]
            deliv_key_label.setdefault(key, label)

        for key, d_qty in sorted(deliv_by_key.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            i_qty = float(inv_by_key.get(key, 0.0) or 0.0)
            if d_qty > i_qty + 1e-6:
                sig = (key, round(d_qty, 4), round(i_qty, 4))
                if sig in sl_violated_keys:
                    continue
                qty_violations.append(("qty", deliv_key_label[key], d_qty, i_qty))

        # Combine removed-line violations and quantity violations
        all_items = []
        for _sl_id, rv in sorted(removed_violations.items(), key=lambda kv: (kv[1]["label"], kv[0])):
            all_items.append(("removed", rv["label"], rv["deliv_qty"], 0.0))
        all_items.extend(qty_violations)

        if not all_items:
            return None

        inv_name = getattr(inv_sudo, "name", None) or str(inv_sudo.id)
        short_parts = []
        action_parts = []
        for kind_tag, label, d_qty, i_qty in all_items:
            d_str = f"{round(d_qty, 4):g}"
            i_str = f"{round(i_qty, 4):g}"
            if kind_tag == "removed":
                short_parts.append(f"SKU {label} (delivery {d_str}, invoice 0 — removed free line)")
                action_parts.append(
                    f"Remove {label} (qty {d_str}, invoice 0) from delivery {self.name} "
                    f"or set its quantity to 0, then push to Monta again."
                )
            elif i_qty <= 1e-6:
                short_parts.append(f"SKU {label} (delivery {d_str}, invoice 0)")
                action_parts.append(
                    f"Remove {label} (delivery {d_str}, invoice 0) from delivery {self.name} "
                    f"or set its quantity to 0, then push to Monta again."
                )
            else:
                short_parts.append(f"SKU {label} (delivery {d_str}, invoice {i_str})")
                action_parts.append(
                    f"Lower {label} on delivery {self.name} from {d_str} to {i_str} (or less), "
                    f"then push to Monta again."
                )

        reason_clean = f"Renewal delivery does not match invoice {inv_name}: " + "; ".join(short_parts) + "."
        action_hint = " ".join(action_parts)
        error_msg = f"{reason_clean} {action_hint}"
        note_key = hashlib.sha1(error_msg.encode("utf-8")).hexdigest()[:16]

        return {
            "invoice_name": inv_name,
            "reason": reason_clean,
            "action_hint": action_hint,
            "error_msg": error_msg,
            "note_key": note_key,
        }

    def _monta_handle_renewal_invoice_mismatch(
        self,
        sale_order,
        webshop_order_id,
        is_renewal,
        mismatch,
        smart_errors,
    ):
        """
        Block a renewal delivery that failed _monta_check_renewal_against_invoice:
          - Never retries automatically (monta_push_state='error', resolves outbound_push retry)
          - Posts internal notes at most ONCE per unique mismatch on this delivery
          - Creates ONE normal Helpdesk support ticket when Step 5 is ON (second manual push
            without correction gives NO second ticket and NO duplicate note)
        """
        self.ensure_one()
        err_msg = mismatch["error_msg"]
        reason_clean = mismatch["reason"]
        action_hint = mismatch["action_hint"]
        note_key = mismatch["note_key"]

        prev_key = (getattr(self, "monta_renewal_check_note_key", "") or "").strip()
        already_noted = bool(prev_key and prev_key == note_key)

        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")

        self._monta_record_push_error(
            sale_order,
            err_msg,
            webshop_order_id=webshop_order_id,
            is_renewal=is_renewal,
            status_code=0,
            body={"error": reason_clean, "invoice": mismatch.get("invoice_name")},
            record_retry=False,
            skip_chatter_notes=already_noted,
        )

        if "monta_renewal_check_note_key" in self._fields and prev_key != note_key:
            self.sudo().write({"monta_renewal_check_note_key": note_key})

        _logger.warning(
            "[Monta Renewal Check] %s: blocked push before API call — %s",
            self.name,
            reason_clean,
        )

        if smart_errors:
            self._monta_create_support_ticket(
                kind="push_renewal_mismatch",
                reason=reason_clean,
                action_hint=action_hint,
                details=err_msg,
            )

        return False

    def _monta_prepare_payload(self, so, webshop_order_id):
        """Reuse existing sale.order payload generator but overwrite lines with picking contents."""
        self.ensure_one()
        payload = so.with_context(monta_address_log_ref=self.name)._prepare_monta_order_payload()
        
        # Overwrite lines with what's actually in THIS picking
        payload["Lines"] = self._prepare_monta_lines()
        
        payload["WebshopOrderId"] = webshop_order_id
        payload["Reference"] = (self.name or "").strip()
        
        # Recalculate invoice amount if possible? 
        # Actually, if it's a partial shipment, we might still send the total amount?
        # Usually WMS wants the order total for the first shipment.
        # For now, keeping the SO total to avoid complexity.
        
        payload["Invoice"]["WebshopFactuurID"] = int(self.id) if self.id else 9999
        return payload

    @api.model
    def _monta_format_qty(self, qty):
        val = float(qty or 0.0)
        if abs(val - round(val)) < 1e-6:
            return str(int(round(val)))
        return f"{val:g}"

    @api.model
    def _monta_move_has_valid_lots(self, move, target_qty, allow_lot_name=False):
        """
        Return True if ``move`` does not require a lot/serial number for ``target_qty``
        OR already has valid lot/serial move lines covering ``target_qty``.
        Requires EVERY positive-quantity move line on a tracked move to carry a lot
        (for serial tracking, each line must have quantity == 1 and distinct lots).
        """
        tracking = getattr(move.product_id, "tracking", "none") or "none"
        if tracking == "none" or float(target_qty or 0.0) <= 1e-6:
            return True

        mls = getattr(move, "move_line_ids", ())
        positive_mls = [ml for ml in mls if float(getattr(ml, "quantity", 0.0) or 0.0) > 1e-6]
        if not positive_mls:
            return False

        seen_keys = set()
        total_qty = 0.0
        for ml in positive_mls:
            lot = getattr(ml, "lot_id", False)
            lot_name = (getattr(ml, "lot_name", "") or "").strip() if allow_lot_name else ""
            if not lot and not lot_name:
                return False
            q = float(getattr(ml, "quantity", 0.0) or 0.0)
            if tracking == "serial":
                if abs(q - 1.0) > 1e-6:
                    return False
                key = ("id", lot.id) if lot else ("name", lot_name.lower())
                if key in seen_keys:
                    return False
                seen_keys.add(key)
            total_qty += q

        return total_qty + 1e-6 >= float(target_qty or 0.0)

    def _monta_find_missing_lot_moves(self, moves, target_qty_by_move_id, allow_lot_name=False):
        """Return list of (move, target_qty) for tracked moves missing valid lot/serial assignment."""
        self.ensure_one()
        missing = []
        for move in moves:
            tgt = float(target_qty_by_move_id.get(move.id, getattr(move, "product_uom_qty", 0.0)) or 0.0)
            if tgt <= 1e-6:
                continue
            if not self._monta_move_has_valid_lots(move, tgt, allow_lot_name=allow_lot_name):
                missing.append((move, tgt))
        return missing

    def _monta_format_waiting_lot_message(self, missing_items, prefix="Shipped by Monta."):
        parts = []
        for move, qty in missing_items:
            parts.append(f"{move.product_id.display_name} (qty {self._monta_format_qty(qty)})")
        return f"{prefix} Add the lot number for: {', '.join(parts)}, then click Validate."

    def _monta_post_lot_note_once(self, msg):
        """Post an internal chatter note on this picking at most once for the same message."""
        self.ensure_one()
        if getattr(self, "monta_lot_note_posted", False) and (getattr(self, "monta_lot_note_last_body", "") or "") == msg:
            return False
        self._monta_post_internal_note(msg, include_so=False)
        vals = {"monta_lot_note_posted": True}
        if "monta_lot_note_last_body" in self._fields:
            vals["monta_lot_note_last_body"] = msg
        self.sudo().write(vals)
        return True

    def _monta_mark_waiting_for_lot(
        self,
        missing_items,
        prefix="Shipped by Monta.",
        operation_type="shipment_confirm",
        monta_ref=None,
        retry_payload=None,
        target_qty_map=None,
    ):
        """
        Keep picking open waiting for a person to enter lot/serial number(s).
        Posts ONE internal note per picking (even across many retries), never
        touches monta_pushed/monta_push_state, and registers a silent waiting-for-lot
        retry (1h then every 6h, skip_alert=True).
        """
        self.ensure_one()
        msg = self._monta_format_waiting_lot_message(missing_items, prefix=prefix)
        write_vals = {}
        if not getattr(self, "monta_waiting_for_lot", False):
            write_vals["monta_waiting_for_lot"] = True
        if (getattr(self, "monta_waiting_lot_message", "") or "") != msg:
            write_vals["monta_waiting_lot_message"] = msg
        if (getattr(self, "monta_confirm_error", "") or "") != msg:
            write_vals["monta_confirm_error"] = msg
        if target_qty_map is not None and "monta_waiting_target_qty_json" in self._fields:
            serialized_targets = json.dumps(
                {str(k): float(v or 0.0) for k, v in target_qty_map.items()},
                sort_keys=True,
            )
            if (getattr(self, "monta_waiting_target_qty_json", "") or "") != serialized_targets:
                write_vals["monta_waiting_target_qty_json"] = serialized_targets
        if write_vals:
            self.sudo().with_context(monta_automated_inbound=True).write(write_vals)

        self._monta_post_lot_note_once(msg)

        if "monta.confirmation.retry" in self.env:
            payload = dict(retry_payload or {})
            payload["waiting_for_lot"] = True
            self.env["monta.confirmation.retry"].sudo().record_failure(
                picking=self,
                operation_type=operation_type,
                monta_ref=monta_ref or self.monta_webshop_order_id or self.origin or self.name,
                error_message=msg,
                payload=payload,
                skip_alert=True,
                waiting_for_lot=True,
            )
        return msg

    def _monta_clear_waiting_for_lot(self):
        """Clear waiting-for-lot state and resolve confirmation retries once picking is done."""
        for p in self:
            vals = {}
            if getattr(p, "monta_waiting_for_lot", False):
                vals["monta_waiting_for_lot"] = False
            if getattr(p, "monta_waiting_lot_message", False):
                vals["monta_waiting_lot_message"] = False
            if getattr(p, "monta_lot_note_posted", False):
                vals["monta_lot_note_posted"] = False
            if "monta_lot_note_last_body" in p._fields and getattr(p, "monta_lot_note_last_body", False):
                vals["monta_lot_note_last_body"] = False
            if "monta_waiting_target_qty_json" in p._fields and getattr(p, "monta_waiting_target_qty_json", False):
                vals["monta_waiting_target_qty_json"] = False
            if "monta_inbound_expected_qty_json" in p._fields and getattr(p, "monta_inbound_expected_qty_json", False):
                vals["monta_inbound_expected_qty_json"] = False
            if "monta_inbound_receipt_dt" in p._fields and getattr(p, "monta_inbound_receipt_dt", False):
                vals["monta_inbound_receipt_dt"] = False
            if getattr(p, "monta_confirm_error", False):
                vals["monta_confirm_error"] = False
            if getattr(p, "monta_last_stock_alert_date", False):
                vals["monta_last_stock_alert_date"] = False
            if vals:
                p.sudo().with_context(monta_automated_inbound=True).write(vals)
            if "monta.confirmation.retry" in p.env:
                op = "receipt_confirm" if p.picking_type_code == "incoming" else "shipment_confirm"
                p.env["monta.confirmation.retry"].sudo().mark_resolved(p, op)
            if p.picking_type_code == "incoming" and "monta.inbound.event" in p.env:
                pending_evs = p.env["monta.inbound.event"].sudo().search([
                    ("picking_id", "=", p.id),
                    ("state", "in", ("to_book", "needs_review", "error")),
                ])
                if pending_evs:
                    pending_evs.write({"state": "booked", "note": "Validated with lot number(s)."})

    def _monta_backdate_done_picking(self, target_dt):
        """Stamp target_dt on a done picking, its done moves, done move lines, and SVLs."""
        self.ensure_one()
        if not target_dt or self.state != "done":
            return False
        self.sudo().with_context(monta_automated_inbound=True).write({"date_done": target_dt})
        done_moves = self.move_ids.filtered(lambda m: m.state == "done")
        if done_moves:
            done_moves.sudo().with_context(monta_automated_inbound=True).write({"date": target_dt})
        if self.move_line_ids:
            done_mls = self.move_line_ids.filtered(lambda ml: ml.state == "done")
            if done_mls:
                done_mls.sudo().with_context(monta_automated_inbound=True).write({"date": target_dt})
        if "stock.valuation.layer" in self.env and done_moves:
            svls = self.env["stock.valuation.layer"].sudo().search([
                ("stock_move_id", "in", done_moves.ids)
            ])
            if svls:
                self.env.cr.execute(
                    "UPDATE stock_valuation_layer SET create_date = %s WHERE id IN %s",
                    (target_dt, tuple(svls.ids)),
                )
        return True

    def _monta_record_lot_source_on_done(self):
        """
        Adjustment 1: Record monta_lot_source on a validated picking:
          - empty (False) when no done move line is for a tracked product
          - 'odoo' when Odoo auto-reserved any tracked lot without a person changing it
            (posts ONE internal note on Monta deliveries:
             "Lot chosen by Odoo, not confirmed by Monta: [product, lot].")
          - 'person' when a person added/changed the lot(s)
        """
        self.ensure_one()
        if self.state != "done":
            return False
        if "monta_lot_source" not in self._fields:
            return False

        tracked_mls = [
            ml for ml in getattr(self, "move_line_ids", ())
            if getattr(ml, "state", "") == "done"
            and float(getattr(ml, "quantity", 0.0) or 0.0) > 1e-6
            and (getattr(ml.product_id, "tracking", "none") or "none") in ("lot", "serial")
        ]
        if not tracked_mls:
            if self.monta_lot_source:
                self.sudo().with_context(monta_automated_inbound=True).write({"monta_lot_source": False})
            return False

        odoo_mls = [ml for ml in tracked_mls if not bool(getattr(ml, "monta_lot_edited_by_person", False))]
        if odoo_mls:
            self.sudo().with_context(monta_automated_inbound=True).write({"monta_lot_source": "odoo"})
            is_monta_delivery = bool(
                self.picking_type_code == "outgoing"
                and (
                    getattr(self, "monta_pushed", False)
                    or getattr(self, "monta_webshop_order_id", False)
                    or getattr(self, "monta_bun_import", False)
                )
            )
            if is_monta_delivery and not getattr(self, "monta_odoo_lot_note_posted", False):
                pairs = []
                seen = set()
                for ml in odoo_mls:
                    lot_label = (
                        (ml.lot_id.name if getattr(ml, "lot_id", False) else "")
                        or (getattr(ml, "lot_name", "") or "")
                        or "-"
                    )
                    pair = f"{ml.product_id.display_name}, {lot_label}"
                    if pair not in seen:
                        seen.add(pair)
                        pairs.append(pair)
                note = f"Lot chosen by Odoo, not confirmed by Monta: {'; '.join(pairs)}."
                self._monta_post_internal_note(note, include_so=False)
                if "monta_odoo_lot_note_posted" in self._fields:
                    self.sudo().with_context(monta_automated_inbound=True).write({"monta_odoo_lot_note_posted": True})
            return "odoo"

        self.sudo().with_context(monta_automated_inbound=True).write({"monta_lot_source": "person"})
        return "person"

    def _monta_handle_validation_not_done(
        self,
        res,
        operation_type="shipment_confirm",
        monta_ref=None,
        retry_payload=None,
    ):
        """
        Adjustment 8: When button_validate() returns a wizard (e.g. expired lot)
        and leaves the picking not 'done', NEVER auto-confirm it. Keep the picking
        open and in 'Waiting for lot number' with a clear message.
        """
        self.ensure_one()
        doc_word = "receipt" if self.picking_type_code == "incoming" else "delivery"
        res_model = res.get("res_model", "") if isinstance(res, dict) else ""
        is_expiry = "expiry" in str(res_model).lower()

        if is_expiry:
            now = fields.Datetime.now()
            expired_names = []
            all_names = []
            for ml in getattr(self, "move_line_ids", ()):
                lot = getattr(ml, "lot_id", False)
                if not lot:
                    continue
                lname = (getattr(lot, "name", "") or "").strip()
                if not lname:
                    continue
                if lname not in all_names:
                    all_names.append(lname)
                exp_dt = getattr(lot, "expiration_date", False)
                is_exp = bool(getattr(lot, "product_expiry_alert", False)) or (bool(exp_dt) and exp_dt <= now)
                if is_exp and lname not in expired_names:
                    expired_names.append(lname)
            names = expired_names or all_names
            if len(names) == 1:
                msg = f"The lot {names[0]} is expired. Open the {doc_word} and click Validate to decide."
            elif names:
                msg = f"The lots {', '.join(names)} are expired. Open the {doc_word} and click Validate to decide."
            else:
                msg = f"A selected lot is expired. Open the {doc_word} and click Validate to decide."
        else:
            wizard_hint = f" ({res_model})" if res_model else ""
            msg = (
                f"Could not close automatically — manual confirmation needed{wizard_hint}. "
                f"Open the {doc_word} and click Validate to decide."
            )

        self.sudo().with_context(monta_automated_inbound=True).write({
            "monta_waiting_for_lot": True,
            "monta_waiting_lot_message": msg,
            "monta_confirm_error": msg,
        })
        self._monta_post_lot_note_once(msg)

        if "monta.confirmation.retry" in self.env:
            payload = dict(retry_payload or {})
            payload["waiting_for_lot"] = True
            self.env["monta.confirmation.retry"].sudo().record_failure(
                picking=self,
                operation_type=operation_type,
                monta_ref=monta_ref or self.monta_webshop_order_id or self.origin or self.name,
                error_message=msg,
                payload=payload,
                skip_alert=True,
                waiting_for_lot=True,
            )
        return False

    def _monta_apply_target_quantities_preserving_lots(self, active_moves, move_target_qty, allow_lot_name=False):
        """
        Apply target quantities to active moves WITHOUT stripping or altering lot/serial
        numbers already entered by a person or reserved by Odoo.
        """
        self.ensure_one()
        for move in active_moves:
            tgt = float(move_target_qty.get(move.id, getattr(move, "product_uom_qty", 0.0)) or 0.0)
            tracking = getattr(move.product_id, "tracking", "none") or "none"
            if tracking == "none":
                move.sudo().quantity = tgt
                continue

            if tgt <= 1e-6:
                move.sudo().quantity = 0.0
                continue

            # Tracked move with valid lot lines already present: preserve them!
            mls = getattr(move, "move_line_ids", ())
            lot_mls = [
                ml for ml in mls
                if float(getattr(ml, "quantity", 0.0) or 0.0) > 1e-6
                and (getattr(ml, "lot_id", False) or (allow_lot_name and (getattr(ml, "lot_name", "") or "").strip()))
            ]
            # Remove any stray 0-qty lines with no lot so button_validate stays clean
            zero_unlot_mls = [
                ml for ml in mls
                if float(getattr(ml, "quantity", 0.0) or 0.0) <= 1e-6
                and not getattr(ml, "lot_id", False)
                and not (allow_lot_name and (getattr(ml, "lot_name", "") or "").strip())
            ]
            for zml in zero_unlot_mls:
                try:
                    zml.sudo().unlink()
                except Exception:
                    pass

            current_total = sum(float(getattr(ml, "quantity", 0.0) or 0.0) for ml in lot_mls)
            if abs(current_total - tgt) <= 1e-6:
                # Exact match: do NOT touch move.quantity or move_line_ids at all!
                continue

            if current_total > tgt + 1e-6:
                # Short shipment / over-reserved: trim excess without stripping lot_id
                excess = current_total - tgt
                for ml in reversed(lot_mls):
                    if excess <= 1e-6:
                        break
                    q = float(getattr(ml, "quantity", 0.0) or 0.0)
                    if tracking == "serial":
                        if excess + 1e-6 >= 1.0:
                            ml.sudo().with_context(monta_system_lot_write=True).write({"quantity": 0.0})
                            excess -= 1.0
                    else:
                        take = min(q, excess)
                        ml.sudo().with_context(monta_system_lot_write=True).write({"quantity": max(0.0, q - take)})
                        excess -= take

    @api.model
    def action_open_waiting_for_lot_pickings(self):
        """
        Adjustment 7: Open read-only list of ALL waiting-for-lot records:
        outgoing deliveries, Bundles / portal deliveries, and incoming receipts.
        """
        view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_waiting_for_lot_list",
            raise_if_not_found=False,
        )
        search_view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_waiting_for_lot_search",
            raise_if_not_found=False,
        )
        action = {
            "type": "ir.actions.act_window",
            "name": _("Waiting for lot number"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": [
                ("state", "not in", ("done", "cancel")),
                ("monta_waiting_for_lot", "=", True),
            ],
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action

    def action_monta_open_delivery(self):
        """Open the picking form view directly (row link button from Waiting for lot number)."""
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": self.name,
            "res_model": "stock.picking",
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
        }

    def _monta_auto_validate_immediately(self):
        """
        Step 3 switch OFF: close delivery right after sending.
        If any tracked product lacks a lot (and Odoo cannot auto-reserve one),
        sent stays sent (never raises / never rolls back monta_pushed) and the
        delivery waits with a clear message.
        """
        self.ensure_one()
        if self.state in ("done", "cancel"):
            return True

        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if not active_moves:
            return True

        move_target_qty = {m.id: float(getattr(m, "product_uom_qty", 0.0) or 0.0) for m in active_moves}
        if getattr(self, "monta_waiting_for_lot", False):
            still_missing = self._monta_find_missing_lot_moves(active_moves, move_target_qty)
            if still_missing:
                return False

        missing = self._monta_find_missing_lot_moves(active_moves, move_target_qty)
        if missing:
            try:
                self.sudo().action_assign()
            except Exception:
                pass
            missing = self._monta_find_missing_lot_moves(active_moves, move_target_qty)

        if missing:
            self._monta_mark_waiting_for_lot(
                missing,
                prefix="Sent to Monta.",
                operation_type="shipment_confirm",
                monta_ref=self.monta_webshop_order_id or (self.sale_id and self.sale_id.name) or self.name,
                retry_payload={"immediate_validate": True, "waiting_for_lot": True},
                target_qty_map=move_target_qty,
            )
            return False

        _logger.info("[Monta] Immediately auto-validating picking %s after successful push", self.name)
        try:
            with self.env.cr.savepoint():
                self._monta_apply_target_quantities_preserving_lots(active_moves, move_target_qty)
                res = self.sudo().with_context(
                    skip_backorder=True,
                    picking_label_report=False,
                    monta_skip_push=True,
                    monta_automated_close=True,
                ).button_validate()
                if self.state != "done":
                    return self._monta_handle_validation_not_done(
                        res,
                        operation_type="shipment_confirm",
                        monta_ref=self.monta_webshop_order_id or self.name,
                        retry_payload={"immediate_validate": True, "waiting_for_lot": True},
                    )
                self._monta_record_lot_source_on_done()
                self._monta_clear_waiting_for_lot()
                return True
        except Exception as exc:
            err = f"Could not auto-validate delivery {self.name} after sending: {exc}"
            _logger.warning("[Monta] %s", err)
            self.sudo().write({"monta_confirm_error": err})
            if "monta.confirmation.retry" in self.env:
                self.env["monta.confirmation.retry"].sudo().record_failure(
                    picking=self,
                    operation_type="shipment_confirm",
                    monta_ref=self.monta_webshop_order_id or self.name,
                    error_message=err,
                    payload={"immediate_validate": True},
                    skip_alert=True,
                )
            return False

    def _monta_validate_bun_waiting_for_lot(self, shipped_dt=None):
        """Close a waiting-for-lot BUN/portal picking via retry once lot(s) are added (zero Monta HTTP)."""
        self.ensure_one()
        if self.state in ("done", "cancel"):
            self._monta_clear_waiting_for_lot()
            return True

        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if not active_moves:
            return True

        move_target_qty = {m.id: float(getattr(m, "product_uom_qty", 0.0) or 0.0) for m in active_moves}
        if getattr(self, "monta_waiting_for_lot", False):
            still_missing = self._monta_find_missing_lot_moves(active_moves, move_target_qty)
            if still_missing:
                return False

        missing = self._monta_find_missing_lot_moves(active_moves, move_target_qty)
        if missing:
            # Adjustment 3: still missing lot -> stop silently, no extra note or write
            return False

        target_dt = shipped_dt or self.monta_shipped_at or fields.Datetime.now()
        try:
            with self.env.cr.savepoint():
                self._monta_apply_target_quantities_preserving_lots(active_moves, move_target_qty)
                res = self.sudo().with_context(
                    skip_backorder=True,
                    picking_label_report=False,
                    monta_skip_push=True,
                    monta_automated_close=True,
                ).button_validate()
                if self.state != "done":
                    return self._monta_handle_validation_not_done(
                        res,
                        operation_type="shipment_confirm",
                        monta_ref=self.monta_webshop_order_id or self.name,
                        retry_payload={"bun_import": True, "shipped_dt": fields.Datetime.to_string(target_dt), "waiting_for_lot": True},
                    )
                self._monta_backdate_done_picking(target_dt)
                self._monta_record_lot_source_on_done()
                self._monta_clear_waiting_for_lot()
                return True
        except Exception as exc:
            err = f"Validation error on BUN/portal picking {self.name}: {exc}"
            self.sudo().write({"monta_confirm_error": err})
            return False

    def _monta_get_cached_waiting_target_qty(self, active_moves):
        """Return cached move target quantities if stored, else move demand."""
        self.ensure_one()
        raw = (getattr(self, "monta_waiting_target_qty_json", "") or "").strip()
        cached = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    cached = {int(k): float(v or 0.0) for k, v in parsed.items()}
            except Exception:
                cached = {}
        return {
            m.id: cached.get(m.id, float(getattr(m, "product_uom_qty", 0.0) or 0.0))
            for m in active_moves
        }

    # ---------------------------------------------------------
    # Step 10: Order Change Detection, Weight Diff & Use Monta's Products
    # ---------------------------------------------------------
    @api.model
    def _monta_normalize_sku_qty_map(self, raw_data, ignored_skus=None):
        """
        Normalize a dict {sku: qty} or list of {'Sku': ..., 'OrderedQuantity'|'Quantity': ...}
        into {canonical_sku: float_qty}, ignoring empty SKUs, qty <= 0, 'DISC' (case-insensitive),
        and any SKU in ignored_skus (e.g. IsFlyer SKUs).
        """
        ignored_up = {str(s).strip().upper() for s in (ignored_skus or ()) if str(s or "").strip()}
        ignored_up.add("DISC")
        totals_by_up = {}
        display_by_up = {}

        def _add(sku_raw, qty_raw):
            sku = str(sku_raw or "").strip()
            if not sku:
                return
            up = sku.upper()
            if up in ignored_up:
                return
            try:
                q = float(qty_raw or 0.0)
            except (TypeError, ValueError):
                q = 0.0
            if q <= 1e-9:
                return
            display_by_up.setdefault(up, sku)
            totals_by_up[up] = totals_by_up.get(up, 0.0) + q

        if isinstance(raw_data, dict):
            for k, v in raw_data.items():
                _add(k, v)
        elif isinstance(raw_data, list):
            for row in raw_data:
                if not isinstance(row, dict):
                    continue
                if row.get("IsFlyer"):
                    continue
                sku = row.get("Sku") or row.get("sku")
                qty = row.get("OrderedQuantity")
                if qty is None:
                    qty = row.get("Quantity")
                if qty is None:
                    qty = row.get("ShippedQuantity")
                _add(sku, qty)

        return {display_by_up[up]: totals_by_up[up] for up in sorted(totals_by_up.keys())}

    @api.model
    def _monta_extract_order_lines_from_payload(self, order_payload):
        """
        Extract (order_lines_map, flyer_skus_upper_set) from Monta's GET /order/{ref}
        payload already present in meta['status_raw']. Returns (None, set()) when
        order_payload has no Lines list (so we never treat a minimal payload as empty).
        Ignores IsFlyer lines and DISC.
        """
        if not isinstance(order_payload, dict):
            return None, set()
        raw_lines = order_payload.get("Lines")
        if raw_lines is None:
            raw_lines = order_payload.get("OrderLines")
        if not isinstance(raw_lines, list):
            return None, set()

        flyer_skus = set()
        filtered = []
        for ln in raw_lines:
            if not isinstance(ln, dict):
                continue
            sku = str(ln.get("Sku") or ln.get("sku") or "").strip()
            if ln.get("IsFlyer"):
                if sku:
                    flyer_skus.add(sku.upper())
                continue
            filtered.append(ln)

        return self._monta_normalize_sku_qty_map(filtered, ignored_skus=flyer_skus), flyer_skus

    def _monta_parse_sent_lines_json(self):
        """
        Return normalized {sku: qty} from monta_sent_lines_json, or None when empty.
        Adjustment 3: deliveries sent before Step 10 have empty monta_sent_lines_json
        and must NOT be compared against current SKUs or flagged as changed.
        """
        self.ensure_one()
        raw = (getattr(self, "monta_sent_lines_json", "") or "").strip()
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except Exception:
            return None
        if not isinstance(parsed, (dict, list)) or not parsed:
            return None
        return self._monta_normalize_sku_qty_map(parsed)

    @api.model
    def _monta_format_sku_lines_text(self, sku_qty_map):
        if not sku_qty_map:
            return "(none)"
        parts = []
        for sku in sorted(sku_qty_map.keys(), key=lambda s: s.upper()):
            parts.append(f"{sku} x{self._monta_format_qty(sku_qty_map[sku])}")
        return ", ".join(parts)

    def _monta_find_products_for_sku(self, sku, company=None):
        """Return active storable products in company matching sku (read-only, no logs/alerts)."""
        self.ensure_one()
        from ..utils.sku import resolve_sku
        sku_clean = str(sku or "").strip()
        if not sku_clean:
            return self.env["product.product"].browse()
        Product = self.env["product.product"].sudo()
        comp = company or self.company_id or self.env.company
        comp_dom = [("active", "=", True)]
        if comp:
            comp_dom.append(("company_id", "in", [comp.id, False]))
        candidates = Product.search(comp_dom + [
            "|", "|",
            ("monta_sku", "=", sku_clean),
            ("default_code", "=", sku_clean),
            ("barcode", "=", sku_clean),
        ])
        if hasattr(Product, "_is_eligible_monta_stock_product"):
            candidates = candidates.filtered(Product._is_eligible_monta_stock_product)
        if not candidates:
            all_active = Product.search(comp_dom)
            if hasattr(Product, "_is_eligible_monta_stock_product"):
                all_active = all_active.filtered(Product._is_eligible_monta_stock_product)
            sku_up = sku_clean.upper()
            candidates = all_active.filtered(
                lambda p: (resolve_sku(p, env=self.env, allow_synthetic=False)[0] or "").upper() == sku_up
            )
        return candidates

    def _monta_product_weight_kg(self, product):
        """Return positive product weight converted to kg, or None if weight is missing/zero."""
        if not product:
            return None
        w = float(getattr(product, "weight", 0.0) or 0.0)
        if w <= 1e-9:
            return None
        try:
            kg_uom = self.env.ref("uom.product_uom_kgm", raise_if_not_found=False)
            tmpl_model = self.env["product.template"]
            if kg_uom and hasattr(tmpl_model, "_get_weight_uom_id_from_ir_config_parameter"):
                w_uom = tmpl_model._get_weight_uom_id_from_ir_config_parameter()
                if w_uom and w_uom.id != kg_uom.id:
                    return float(w_uom._compute_quantity(w, kg_uom, round=False))
        except Exception:
            pass
        return w

    def _monta_compute_weight_summary(self, sent_map, monta_map):
        """
        Compute (sent_kg, actual_kg, diff_kg, has_unknown, display_str) in kg.
        Adjustment 7: if any product has no weight in Odoo (or SKU not uniquely weighted),
        never silently count it as 0 without showing 'weight unknown' for that SKU.
        """
        self.ensure_one()
        from ..utils.sku import resolve_sku

        # Build quick map from picking's own moves first (most accurate for multi-product SKUs)
        move_prod_by_sku = {}
        for m in self.move_ids:
            if not m.product_id:
                continue
            msku, _src = resolve_sku(m.product_id, env=self.env, allow_synthetic=False)
            if msku:
                move_prod_by_sku.setdefault(msku.upper(), []).append(m.product_id)

        weight_cache = {}
        unknown_skus = set()

        def _unit_weight_kg(sku):
            up = sku.upper()
            if up in weight_cache:
                return weight_cache[up]
            # 1. Check picking's own move products for this SKU
            own_prods = move_prod_by_sku.get(up) or []
            own_weights = [self._monta_product_weight_kg(p) for p in own_prods]
            own_pos = [w for w in own_weights if w is not None]
            if own_pos and len(own_pos) == len(own_prods):
                if all(abs(w - own_pos[0]) <= 1e-6 for w in own_pos):
                    weight_cache[up] = own_pos[0]
                    return own_pos[0]

            # 2. Search active storable products matching this SKU
            cands = self._monta_find_products_for_sku(sku)
            if not cands:
                weight_cache[up] = None
                unknown_skus.add(sku)
                return None

            cand_weights = [self._monta_product_weight_kg(p) for p in cands]
            if all(w is not None for w in cand_weights) and all(abs(w - cand_weights[0]) <= 1e-6 for w in cand_weights):
                weight_cache[up] = cand_weights[0]
                return cand_weights[0]

            primaries = cands.filtered(lambda p: getattr(p, "monta_primary", False))
            if len(primaries) == 1:
                pw = self._monta_product_weight_kg(primaries[0])
                if pw is not None:
                    weight_cache[up] = pw
                    return pw

            weight_cache[up] = None
            unknown_skus.add(sku)
            return None

        sent_kg = 0.0
        for sku, qty in (sent_map or {}).items():
            uw = _unit_weight_kg(sku)
            if uw is not None:
                sent_kg += uw * float(qty or 0.0)

        actual_kg = 0.0
        for sku, qty in (monta_map or {}).items():
            uw = _unit_weight_kg(sku)
            if uw is not None:
                actual_kg += uw * float(qty or 0.0)

        sent_kg = round(sent_kg, 3)
        actual_kg = round(actual_kg, 3)
        diff_kg = round(actual_kg - sent_kg, 3)
        has_unknown = bool(unknown_skus)

        if not has_unknown:
            display = f"{diff_kg:+.3f} kg" if abs(diff_kg) >= 1e-6 else "0.000 kg"
        else:
            unk_list = ", ".join(sorted(unknown_skus, key=lambda s: s.upper()))
            if sent_kg > 0 or actual_kg > 0:
                diff_part = f"{diff_kg:+.3f} kg" if abs(diff_kg) >= 1e-6 else "0.000 kg"
                display = f"{diff_part} (weight unknown: {unk_list})"
            else:
                display = f"weight unknown: {unk_list}"

        return sent_kg, actual_kg, diff_kg, has_unknown, display

    @api.model
    def _monta_classify_line_diff(self, sent_map, monta_map, is_shipped_source=False):
        """
        Compare normalized sent_map vs monta_map (case-insensitive SKU keys):
          - 'match'      : exact same SKUs and quantities
          - 'real_short' : shipped source only, non-empty, every shipped SKU was sent
                           with qty <= sent qty, and at least one SKU is short (nothing replaced/added)
          - 'changed'    : any replaced SKU, extra SKU, higher qty, all-zero shipped,
                           or order lines modified in Monta before shipping
        """
        sent_up = {k.upper(): float(v) for k, v in (sent_map or {}).items()}
        monta_up = {k.upper(): float(v) for k, v in (monta_map or {}).items()}

        if set(sent_up.keys()) == set(monta_up.keys()) and all(
            abs(sent_up[k] - monta_up[k]) <= 1e-6 for k in sent_up
        ):
            return "match"

        if is_shipped_source and monta_up:
            all_known = set(monta_up.keys()).issubset(set(sent_up.keys()))
            if all_known:
                no_increase = all(monta_up[k] <= sent_up[k] + 1e-6 for k in monta_up)
                has_short = any(monta_up.get(k, 0.0) + 1e-6 < sent_up[k] for k in sent_up)
                if no_increase and has_short:
                    return "real_short"

        return "changed"

    def _monta_check_and_record_order_change(self, order_payload=None, shipped_by_sku=None):
        """
        Step 10 (Points 2, 3 & Adjustments 3, 5, 6, 7):
          - Only compares when monta_sent_lines_json is filled (Adjustment 3).
          - Uses shipped_by_sku (from /colli) when available, else order_payload['Lines'] (Adjustment 5).
          - Ignores IsFlyer and DISC.
          - When changed: sets monta_order_changed=True, weight diff (or 'weight unknown'),
            monta_actual_lines_json, and posts ONE deduplicated internal note (zero customer emails).
          - When Monta changes back to what we sent: removes monta_order_changed flag, posts
            ONE internal note that it changed back, and allows normal close (Adjustment 6).
        """
        self.ensure_one()
        sent_map = self._monta_parse_sent_lines_json()
        if sent_map is None:
            return {"has_sent_snapshot": False, "outcome": "no_snapshot", "effective_monta": None, "from_colli": False}

        order_lines, flyer_skus = self._monta_extract_order_lines_from_payload(order_payload)
        has_shipped_input = bool(shipped_by_sku)
        shipped_clean = (
            self._monta_normalize_sku_qty_map(shipped_by_sku, ignored_skus=flyer_skus)
            if has_shipped_input
            else None
        )

        if has_shipped_input:
            effective_monta = shipped_clean or {}
            from_colli = True
        elif order_lines is not None:
            effective_monta = order_lines
            from_colli = False
        else:
            return {"has_sent_snapshot": True, "outcome": "no_monta_lines", "effective_monta": None, "from_colli": False}

        outcome = self._monta_classify_line_diff(sent_map, effective_monta, is_shipped_source=from_colli)
        sent_txt = self._monta_format_sku_lines_text(sent_map)
        monta_txt = self._monta_format_sku_lines_text(effective_monta)

        if outcome == "match":
            if getattr(self, "monta_order_changed", False):
                vals = {
                    "monta_order_changed": False,
                    "monta_actual_lines_json": json.dumps(effective_monta, sort_keys=True, ensure_ascii=False),
                    "monta_actual_lines_from_colli": from_colli,
                    "monta_sent_weight_kg": 0.0,
                    "monta_actual_weight_kg": 0.0,
                    "monta_weight_diff_kg": 0.0,
                    "monta_weight_unknown": False,
                    "monta_weight_diff_display": False,
                    "monta_order_changed_note_sig": "reverted",
                }
                self.sudo().write(vals)
                if getattr(self, "monta_order_changed_note_sig", "") != "reverted_posted":
                    self.sudo().write({"monta_order_changed_note_sig": "reverted_posted"})
                    self._monta_post_internal_note(
                        f"ℹ️ Monta changed this order back to what we sent. Sent: {sent_txt}. Monta: {monta_txt}.",
                        include_so=False,
                    )
            return {
                "has_sent_snapshot": True,
                "outcome": "match",
                "effective_monta": effective_monta,
                "from_colli": from_colli,
            }

        if outcome == "real_short":
            return {
                "has_sent_snapshot": True,
                "outcome": "real_short",
                "effective_monta": effective_monta,
                "from_colli": from_colli,
            }

        # outcome == "changed"
        sent_kg, actual_kg, diff_kg, weight_unknown, weight_display = self._monta_compute_weight_summary(
            sent_map, effective_monta
        )
        summary = f"Sent: {sent_txt}. Monta: {monta_txt}."
        sig = json.dumps(
            {
                "sent": {k.upper(): round(float(v), 6) for k, v in sent_map.items()},
                "monta": {k.upper(): round(float(v), 6) for k, v in effective_monta.items()},
            },
            sort_keys=True,
        )
        prev_sig = getattr(self, "monta_order_changed_note_sig", "") or ""
        write_vals = {
            "monta_order_changed": True,
            "monta_order_changed_summary": summary,
            "monta_actual_lines_json": json.dumps(effective_monta, sort_keys=True, ensure_ascii=False),
            "monta_actual_lines_from_colli": from_colli,
            "monta_sent_weight_kg": sent_kg,
            "monta_actual_weight_kg": actual_kg,
            "monta_weight_diff_kg": diff_kg,
            "monta_weight_unknown": weight_unknown,
            "monta_weight_diff_display": weight_display,
        }
        if not getattr(self, "monta_order_changed_at", False):
            write_vals["monta_order_changed_at"] = fields.Datetime.now()
        if prev_sig != sig:
            write_vals["monta_order_changed_note_sig"] = sig
        self.sudo().write(write_vals)

        if prev_sig != sig:
            self._monta_post_internal_note(
                f"⚠️ Monta changed this order. {summary} Weight diff: {weight_display}.",
                include_so=False,
            )

        return {
            "has_sent_snapshot": True,
            "outcome": "changed",
            "effective_monta": effective_monta,
            "from_colli": from_colli,
        }

    def _monta_user_can_use_monta_products(self):
        if hasattr(self.env, "is_superuser") and self.env.is_superuser():
            return True
        user = getattr(self.env, "user", None)
        if not user or not hasattr(user, "has_group"):
            return True
        return bool(
            user.has_group("stock.group_stock_manager")
            or user.has_group("base.group_system")
        )

    @api.model
    def action_open_changed_in_monta_pickings(self):
        """Open read-only list 'Changed in Monta' (default filter: Still open)."""
        view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_changed_in_monta_list",
            raise_if_not_found=False,
        )
        search_view = self.env.ref(
            "Monta-Odoo-Integration.view_monta_changed_in_monta_search",
            raise_if_not_found=False,
        )
        action = {
            "type": "ir.actions.act_window",
            "name": _("Changed in Monta"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "views": [(view.id if view else False, "list"), (False, "form")],
            "domain": [
                ("picking_type_code", "=", "outgoing"),
                ("monta_bun_import", "=", False),
                ("monta_order_changed", "=", True),
            ],
            "context": {"search_default_still_open": 1},
            "target": "current",
        }
        if search_view:
            action["search_view_id"] = [search_view.id, "search"]
        return action

    def action_open_use_monta_products_wizard(self):
        """Open the 'Use Monta's products' confirmation wizard (Inventory Managers & Monta Admins only)."""
        self.ensure_one()
        if not self._monta_user_can_use_monta_products():
            raise AccessError(
                _("Only Inventory Managers and Monta Admins can use 'Use Monta's products'.")
            )
        if self.state in ("done", "cancel"):
            raise UserError(_("This delivery is already closed or cancelled."))
        if not getattr(self, "monta_order_changed", False):
            raise UserError(_("This delivery is not flagged as changed in Monta."))

        wiz = self.env["monta.use.monta.products.wizard"].create({"picking_id": self.id})
        return {
            "type": "ir.actions.act_window",
            "name": _("Use Monta's products"),
            "res_model": "monta.use.monta.products.wizard",
            "res_id": wiz.id,
            "view_mode": "form",
            "target": "new",
        }

    def _monta_close_applied_monta_products_waiting_for_lot(self):
        """Close a delivery that had 'Use Monta's products' applied and was waiting for a lot."""
        self.ensure_one()
        if self.state in ("done", "cancel"):
            self._monta_clear_waiting_for_lot()
            return True

        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if not active_moves:
            return True

        move_target_qty = self._monta_get_cached_waiting_target_qty(active_moves)
        missing = self._monta_find_missing_lot_moves(active_moves, move_target_qty)
        if missing:
            return False

        shipped_dt = self.monta_shipped_at or fields.Datetime.now()
        return self._monta_validate_without_backorder_preserving_so(
            active_moves=active_moves,
            move_target_qty=move_target_qty,
            shipped_dt=shipped_dt,
            retry_payload={"use_monta_products": True, "waiting_for_lot": True},
        )

    @api.model
    def _monta_convert_qty_between_uoms(self, qty, from_uom, to_uom):
        """
        Convert qty from from_uom into to_uom.
        When either UoM is missing or they are the same UoM, returns float(qty) unchanged.
        """
        q = float(qty or 0.0)
        if not from_uom or not to_uom:
            return q
        from_id = from_uom if isinstance(from_uom, int) else getattr(from_uom, "id", None)
        to_id = to_uom if isinstance(to_uom, int) else getattr(to_uom, "id", None)
        if not from_id or not to_id or from_id == to_id:
            return q
        if isinstance(from_uom, int) or isinstance(to_uom, int):
            if "uom.uom" not in self.env:
                return q
            Uom = self.env["uom.uom"].sudo()
            if isinstance(from_uom, int):
                from_uom = Uom.browse(from_uom)
            if isinstance(to_uom, int):
                to_uom = Uom.browse(to_uom)
        compute_fn = getattr(from_uom, "_compute_quantity", None)
        if not callable(compute_fn):
            return q
        try:
            return float(compute_fn(q, to_uom, rounding_method="HALF-UP"))
        except TypeError:
            return float(compute_fn(q, to_uom))

    @api.model
    def _monta_is_storable_product(self, product):
        """
        Return True iff product is a storable inventory product (tracked in stock.quant).
        Non-storable products (e.g. DISC with type='consu' and is_storable=False, or service)
        return False.
        """
        if not product:
            return False
        ptype = getattr(product, "type", False)
        if ptype in ("service", "combo"):
            return False
        pfields = getattr(product, "_fields", {}) or {}
        if "is_storable" in pfields and ptype == "consu":
            return bool(getattr(product, "is_storable", False))
        return ptype in ("product", "consu")

    def _monta_validate_without_backorder_preserving_so(
        self,
        active_moves,
        move_target_qty,
        shipped_dt,
        retry_payload=None,
    ):
        """
        Validate picking without creating any backorder, stamp Monta's shipped date
        (same method as Step 9), and guarantee the Sales Order lines/price/invoices
        stay completely unchanged.
        """
        self.ensure_one()
        picking_type = getattr(self, "picking_type_id", False)
        if picking_type and getattr(picking_type, "create_backorder", False) == "always":
            raise UserError(
                _(
                    "Cannot close delivery '%s' without a backorder because operation type '%s' "
                    "is set to always create backorders."
                )
                % (self.name, getattr(picking_type, "display_name", picking_type.name))
            )

        so = self.sudo().sale_id
        ref = self.monta_webshop_order_id or (so and so.name) or self.name

        with self.env.cr.savepoint():
            self._monta_apply_target_quantities_preserving_lots(active_moves, move_target_qty)
            for move in active_moves:
                if "picked" in getattr(move, "_fields", {}):
                    tgt = float(move_target_qty.get(move.id, 0.0) or 0.0)
                    move.sudo().write({"picked": tgt > 1e-6})

            res = self.sudo().with_context(
                skip_backorder=True,
                cancel_backorder=True,
                picking_ids_not_to_backorder=self.ids,
                monta_no_extra_so_line=True,
                picking_label_report=False,
                monta_skip_push=True,
                monta_automated_close=True,
                monta_mark_backorder_not_pushable=True,
            ).button_validate()

            if self.state != "done":
                return self._monta_handle_validation_not_done(
                    res,
                    operation_type="shipment_confirm",
                    monta_ref=ref,
                    retry_payload=retry_payload or {"use_monta_products": True, "waiting_for_lot": True},
                )

            self._monta_backdate_done_picking(shipped_dt)
            self._monta_record_lot_source_on_done()
            self._monta_clear_waiting_for_lot()
        return True

    def _monta_apply_monta_products_and_close(self, line_specs):
        """
        Adjustment 1 execution helper for 'Use Monta's products':
          - Inventory Managers and Monta Admins only.
          - Updates delivery moves to Monta's shipped products/quantities (adds missing
            products without linking to sale.order.line, sets unshipped moves to 0).
          - Checks stock availability and lot tracking exactly as in Step 9 (waits with
            clear message, invents nothing).
          - Closes without backorder, stamped with Monta's shipped date.
          - Never changes the sales order, price, invoice, or subscription.
          - Posts ONE internal note with who did it.
        ``line_specs`` is a list of dicts: [{"sku": str, "product": product.product, "qty_monta": float}].
        Returns dict {"closed": bool, "reason": str, "message": str}.
        """
        self.ensure_one()
        if not self._monta_user_can_use_monta_products():
            raise AccessError(
                _("Only Inventory Managers and Monta Admins can use 'Use Monta's products'.")
            )
        if self.state in ("done", "cancel"):
            raise UserError(_("This delivery is already closed or cancelled."))
        if not getattr(self, "monta_order_changed", False):
            raise UserError(_("This delivery is not flagged as changed in Monta."))

        from collections import defaultdict
        OutboundSvc = self.env["monta.outbound.import.service"].sudo()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()

        # 1. Validate every positive-qty line has a concrete product chosen
        unresolved = []
        target_by_pid = defaultdict(float)
        prod_by_pid = {}
        for spec in (line_specs or []):
            q = float(spec.get("qty_monta") or 0.0)
            sku = (spec.get("sku") or "").strip()
            prod = spec.get("product")
            if q > 1e-6:
                if not prod:
                    unresolved.append(sku or "(unknown)")
                else:
                    target_by_pid[prod.id] += q
                    prod_by_pid[prod.id] = prod

        if unresolved:
            raise UserError(
                _(
                    "Please choose a product for the following Monta SKU(s) before confirming: %s."
                )
                % ", ".join(unresolved)
            )
        if not target_by_pid:
            raise UserError(_("Monta reported no positive shipped quantities to apply."))

        # 2. Update moves on this delivery (NEVER touch sale.order / sale.order.line / invoices)
        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        remaining_by_pid = dict(target_by_pid)
        move_target_qty = {}

        moves_by_pid = defaultdict(list)
        for m in active_moves:
            moves_by_pid[m.product_id.id].append(m)

        for m in active_moves:
            pid = m.product_id.id
            if pid not in remaining_by_pid:
                if not self._monta_is_storable_product(m.product_id):
                    move_target_qty[m.id] = float(m.product_uom_qty or 0.0)
                else:
                    move_target_qty[m.id] = 0.0
            else:
                avail = remaining_by_pid[pid]
                prod_uom = getattr(m.product_id, "uom_id", False)
                move_uom = getattr(m, "product_uom", False)
                demand_prod = self._monta_convert_qty_between_uoms(m.product_uom_qty, move_uom, prod_uom)
                siblings = moves_by_pid[pid]
                if len(siblings) > 1 and m.id != siblings[-1].id:
                    alloc_prod = min(demand_prod, avail)
                else:
                    alloc_prod = avail
                alloc_prod = max(0.0, float(alloc_prod))
                remaining_by_pid[pid] = max(0.0, avail - alloc_prod)
                move_target_qty[m.id] = self._monta_convert_qty_between_uoms(alloc_prod, prod_uom, move_uom)

        # Add missing products shipped by Monta (detached from sale.order.line!)
        for pid, rem_qty in list(remaining_by_pid.items()):
            if rem_qty <= 1e-6:
                continue
            prod = prod_by_pid[pid]
            move_vals = {
                "name": prod.display_name,
                "picking_id": self.id,
                "product_id": prod.id,
                "product_uom_qty": rem_qty,
                "product_uom": prod.uom_id.id,
                "location_id": self.location_id.id,
                "location_dest_id": self.location_dest_id.id,
                "company_id": self.company_id.id,
            }
            if "sale_line_id" in self.env["stock.move"]._fields:
                move_vals["sale_line_id"] = False
            new_move = self.env["stock.move"].sudo().with_context(monta_skip_push=True).create(move_vals)
            if hasattr(new_move, "_action_confirm"):
                new_move.sudo().with_context(monta_skip_push=True)._action_confirm(merge=False)
            move_target_qty[new_move.id] = rem_qty

        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))

        # Build human summary of applied products and actor name
        actor = self.env.user.name if getattr(self.env, "user", False) else "System"
        applied_parts = [
            f"{prod_by_pid[pid].display_name} x{self._monta_format_qty(q)}"
            for pid, q in target_by_pid.items()
        ]
        applied_txt = ", ".join(applied_parts)

        # 3. Stock shortage check (same as Step 9: wait with clear message, invent nothing)
        shortages = []
        for pid, req_q in target_by_pid.items():
            prod = prod_by_pid[pid]
            if not self._monta_is_storable_product(prod):
                continue
            on_hand = OutboundSvc._get_on_hand_at_location(prod, self.location_id)
            if on_hand + 1e-6 < req_q:
                shortages.append(
                    f"{prod.display_name}: need {self._monta_format_qty(req_q)}, "
                    f"on-hand at {self.location_id.display_name} is {self._monta_format_qty(on_hand)}"
                )

        if shortages:
            err = (
                f"Cannot close delivery {self.name} with Monta's products — insufficient stock: "
                + "; ".join(shortages)
            )
            self.sudo().write({"monta_confirm_error": err})
            self._monta_post_internal_note(
                f"⚠️ {actor} used 'Use Monta's products' ({applied_txt}), but delivery stays open due to low stock: "
                f"{'; '.join(shortages)}. The sales order was not changed.",
                include_so=False,
            )
            return {"closed": False, "reason": "low_stock", "message": err}

        # 4. Lot tracking check (same as Step 9: auto-reserve if available, else wait as a whole)
        missing_lots = self._monta_find_missing_lot_moves(active_moves, move_target_qty)
        if missing_lots:
            try:
                self.sudo().action_assign()
            except Exception:
                pass
            missing_lots = self._monta_find_missing_lot_moves(active_moves, move_target_qty)

        if missing_lots:
            ref = self.monta_webshop_order_id or (self.sale_id and self.sale_id.name) or self.name
            self._monta_mark_waiting_for_lot(
                missing_lots,
                prefix="Shipped by Monta.",
                operation_type="shipment_confirm",
                monta_ref=ref,
                retry_payload={"use_monta_products": True, "waiting_for_lot": True},
                target_qty_map=move_target_qty,
            )
            self._monta_post_internal_note(
                f"ℹ️ {actor} used 'Use Monta's products' ({applied_txt}). "
                f"Delivery stays open waiting for lot number(s). The sales order was not changed.",
                include_so=False,
            )
            return {
                "closed": False,
                "reason": "waiting_for_lot",
                "message": self.monta_waiting_lot_message or "Waiting for lot number.",
            }

        # 5. Close without backorder, stamped with Monta's shipped date
        shipped_dt = self.monta_shipped_at or fields.Datetime.now()
        ok = self._monta_validate_without_backorder_preserving_so(
            active_moves=active_moves,
            move_target_qty=move_target_qty,
            shipped_dt=shipped_dt,
            retry_payload={"use_monta_products": True, "waiting_for_lot": True},
        )
        if not ok:
            self._monta_post_internal_note(
                f"ℹ️ {actor} used 'Use Monta's products' ({applied_txt}), but delivery stayed open for manual check. "
                f"The sales order was not changed.",
                include_so=False,
            )
            return {
                "closed": False,
                "reason": "not_done",
                "message": self.monta_waiting_lot_message or self.monta_confirm_error or "Delivery could not be closed.",
            }

        self.sudo().write({"monta_confirm_error": False})
        self._monta_post_internal_note(
            f"✅ {actor} used 'Use Monta's products' ({applied_txt}) and closed the delivery without a backorder. "
            f"The sales order was not changed.",
            include_so=False,
        )
        return {"closed": True, "reason": "done", "message": f"Closed with Monta's products: {applied_txt}"}

    def _monta_validate_on_shipped_confirmation(self, webshop_order_id=None, meta=None):
        """
        Validate an open Monta-pushed picking once Monta confirms it is Shipped,
        using Monta's actual shipped quantities and Monta's shipped timestamp.
        Never drives stock negative silently: if stock in source location is short,
        leaves the picking open and records the confirmation error.
        Never turns off product tracking: if tracked lines lack lots, leaves the
        whole delivery open with a clear message and waits for a lot number.
        Step 10 (Option A): When Monta replaced/changed products compared to what we
        sent (monta_sent_lines_json), flags monta_order_changed, posts ONE internal
        note, and leaves the delivery open without creating a backorder.
        """
        self.ensure_one()
        if self.state in ("done", "cancel"):
            return True

        active_moves = self.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
        if not active_moves:
            return True

        # Adjustment 3 (Step 9): When already waiting for a lot and a tracked line STILL lacks a lot,
        # stop immediately BEFORE GET /colli — do not call Monta, do not post, do not re-write.
        if getattr(self, "monta_waiting_for_lot", False):
            cached_targets = self._monta_get_cached_waiting_target_qty(active_moves)
            still_missing = self._monta_find_missing_lot_moves(active_moves, cached_targets)
            if still_missing:
                return False

        from collections import defaultdict
        from ..services.monta_client import MontaClient
        from ..utils.sku import resolve_sku

        meta = meta or {}
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        OutboundSvc = self.env["monta.outbound.import.service"].sudo()
        Log = self.env["monta.sale.log"].sudo()

        ref = (webshop_order_id or self.monta_webshop_order_id or (self.sale_id and self.sale_id.name) or "").strip()
        order_payload = {}
        if meta.get("status_raw"):
            try:
                parsed_raw = json.loads(meta["status_raw"]) if isinstance(meta["status_raw"], str) else meta["status_raw"]
                if isinstance(parsed_raw, dict):
                    order_payload = parsed_raw.get("order") or {}
            except Exception:
                order_payload = {}
        if ref and not order_payload.get("WebshopOrderId"):
            order_payload["WebshopOrderId"] = ref

        tz_name = (cfg.warehouse_tz if cfg else "Europe/Amsterdam") or "Europe/Amsterdam"
        raw_shipped_dt = (
            meta.get("shipped_dt")
            or order_payload.get("Shipped")
            or order_payload.get("ShippedDate")
        )
        shipped_dt = OutboundSvc._parse_monta_dt_to_utc_naive(raw_shipped_dt, tz_name) or self.monta_shipped_at or fields.Datetime.now()
        if not self.monta_shipped_at:
            self.sudo().write({"monta_shipped_at": shipped_dt})

        # Step 10 Option A: If already flagged as changed from /colli and waiting for human review,
        # avoid repeated GET /colli calls unless order_payload['Lines'] reverted back to sent lines.
        if (
            getattr(self, "monta_order_changed", False)
            and getattr(self, "monta_actual_lines_from_colli", False)
            and not getattr(self, "monta_waiting_for_lot", False)
        ):
            sent_map_chk = self._monta_parse_sent_lines_json()
            ord_lines_chk, _fly = self._monta_extract_order_lines_from_payload(order_payload)
            reverted_in_order = bool(
                sent_map_chk
                and ord_lines_chk is not None
                and self._monta_classify_line_diff(sent_map_chk, ord_lines_chk, is_shipped_source=False) == "match"
            )
            if not reverted_in_order:
                if "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "shipment_confirm")
                return False

        # Reuse cached shipped quantities when closing a waiting-for-lot delivery so we avoid unnecessary GET /colli
        move_target_qty = None
        if getattr(self, "monta_waiting_for_lot", False) and (getattr(self, "monta_waiting_target_qty_json", "") or "").strip():
            move_target_qty = self._monta_get_cached_waiting_target_qty(active_moves)
        else:
            client = MontaClient(self.env, company=self.company_id)
            shipped_by_sku = {}
            try:
                shipped_by_sku = OutboundSvc.extract_shipped_sku_quantities(client, order_payload)
            except Exception as exc:
                err = f"Could not read shipped quantities from Monta /colli for {self.name} ({ref}): {exc}"
                _logger.warning("[Monta] %s", err)
                self.sudo().write({"monta_confirm_error": err})
                Log.log_event(
                    name=f"Shipped Quantities Fetch Failed [{self.name}]",
                    payload={"picking": self.name, "monta_ref": ref, "error": str(exc)},
                    level="error",
                    sale_order=self.sale_id,
                    picking=self,
                    category="shipment_confirm",
                )
                if "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().record_failure(
                        picking=self,
                        operation_type="shipment_confirm",
                        monta_ref=ref,
                        error_message=err,
                        payload={"meta": meta},
                        skip_alert=True,
                    )
                return False

            # Fix 4b: When /colli (and order lines) return empty, fall back to monta_sent_lines_json
            # so reduced/removed SO lines still deduct what Monta really shipped.
            if not shipped_by_sku and (getattr(self, "monta_sent_lines_json", "") or "").strip():
                sent_fallback = self._monta_parse_sent_lines_json()
                if sent_fallback:
                    shipped_by_sku = dict(sent_fallback)

            # Step 10: Compare sent lines (monta_sent_lines_json) vs shipped_by_sku (or order lines if no /colli)
            change_res = self._monta_check_and_record_order_change(
                order_payload=order_payload,
                shipped_by_sku=shipped_by_sku if shipped_by_sku else None,
            )
            if change_res.get("outcome") == "changed":
                # Option A: keep delivery open for a person to review/close; NEVER create a backorder
                if "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "shipment_confirm")
                return False

            # Filter IsFlyer & DISC out of shipped_by_sku before allocating to moves
            _ord_l, flyer_skus = self._monta_extract_order_lines_from_payload(order_payload)
            shipped_clean = (
                self._monta_normalize_sku_qty_map(shipped_by_sku, ignored_skus=flyer_skus)
                if shipped_by_sku
                else {}
            )

            # Determine target shipped qty per move (Monta qty is in product's own unit -> convert to move.product_uom)
            remaining_sku_pool = {k.upper(): v for k, v in shipped_clean.items()}
            shipped_keys_up = set(remaining_sku_pool.keys())
            move_target_qty = {}
            for move in active_moves:
                sku, _src = resolve_sku(move.product_id, env=self.env, allow_synthetic=False)
                sku_up = (sku or "").strip().upper()
                is_storable = self._monta_is_storable_product(move.product_id)
                prod_uom = getattr(move.product_id, "uom_id", False)
                move_uom = getattr(move, "product_uom", False)
                if shipped_clean and sku_up and sku_up in remaining_sku_pool:
                    avail_shipped = remaining_sku_pool[sku_up]
                    demand_prod = self._monta_convert_qty_between_uoms(move.product_uom_qty, move_uom, prod_uom)
                    if len(active_moves.filtered(lambda m: m.product_id == move.product_id)) > 1:
                        alloc_prod = min(demand_prod, avail_shipped)
                    else:
                        alloc_prod = avail_shipped
                    alloc_prod = max(0.0, float(alloc_prod))
                    move_target_qty[move.id] = self._monta_convert_qty_between_uoms(alloc_prod, prod_uom, move_uom)
                    remaining_sku_pool[sku_up] = max(0.0, avail_shipped - alloc_prod)
                elif shipped_clean and not is_storable:
                    # Non-storable move (e.g. DISC) not reported by Monta keeps its ordered quantity
                    move_target_qty[move.id] = move.product_uom_qty
                elif shipped_clean and sku_up and sku_up not in shipped_keys_up:
                    # Storable line was not shipped by Monta
                    move_target_qty[move.id] = 0.0
                else:
                    # Fallback when no line-level breakdown was returned
                    move_target_qty[move.id] = move.product_uom_qty

            # Fix 4b: If a line was removed from the SO after sending to Monta (so Odoo cancelled its move on
            # this delivery), recreate a detached move for the shipped SKU so stock goes down by what Monta shipped.
            sent_map_up = {k.upper(): v for k, v in (self._monta_parse_sent_lines_json() or {}).items()}
            cancelled_moves = self.move_ids.filtered(lambda m: m.state == "cancel")
            for sku_up, rem_qty_prod in list(remaining_sku_pool.items()):
                if rem_qty_prod <= 1e-6 or sku_up not in sent_map_up:
                    continue
                matched_prod = False
                for cm in cancelled_moves:
                    c_sku, _c_src = resolve_sku(cm.product_id, env=self.env, allow_synthetic=False)
                    if (c_sku or "").strip().upper() == sku_up:
                        matched_prod = cm.product_id
                        break
                if not matched_prod:
                    cands = self._monta_find_products_for_sku(sku_up)
                    if len(cands) == 1:
                        matched_prod = cands[:1]
                    elif len(cands) > 1:
                        prim = cands.filtered(lambda p: getattr(p, "monta_primary", False))
                        if len(prim) == 1:
                            matched_prod = prim[:1]
                if not matched_prod or not self._monta_is_storable_product(matched_prod):
                    continue
                det_vals = {
                    "name": matched_prod.display_name,
                    "picking_id": self.id,
                    "product_id": matched_prod.id,
                    "product_uom_qty": rem_qty_prod,
                    "product_uom": matched_prod.uom_id.id,
                    "location_id": self.location_id.id,
                    "location_dest_id": self.location_dest_id.id,
                    "company_id": self.company_id.id,
                }
                if "sale_line_id" in self.env["stock.move"]._fields:
                    det_vals["sale_line_id"] = False
                det_move = self.env["stock.move"].sudo().with_context(monta_skip_push=True).create(det_vals)
                if hasattr(det_move, "_action_confirm"):
                    det_move.sudo().with_context(monta_skip_push=True)._action_confirm(merge=False)
                active_moves |= det_move
                move_target_qty[det_move.id] = rem_qty_prod
                remaining_sku_pool[sku_up] = 0.0

            # Adjustment 9: A single-line (or multi-line) order where ALL storable target quantities are 0
            # must NEVER be closed with the original quantity (Odoo would auto-fill original demand!).
            storable_moves = active_moves.filtered(lambda m: self._monta_is_storable_product(m.product_id))
            if storable_moves:
                total_storable_target_qty = sum(float(move_target_qty.get(m.id, 0.0) or 0.0) for m in storable_moves)
                if total_storable_target_qty <= 1e-6:
                    err = (
                        f"Monta reported 0 shipped units for all ordered storable products on delivery {self.name} ({ref}). "
                        f"Delivery left open so original stock is not deducted."
                    )
                    self.sudo().write({"monta_confirm_error": err})
                    return False

        # Check available on-hand stock at picking.location_id (e.g. location 224) in the PRODUCT unit
        req_by_prod = defaultdict(float)
        for move in active_moves:
            if not self._monta_is_storable_product(move.product_id):
                continue
            q_move = move_target_qty.get(move.id, 0.0)
            if q_move > 0:
                q_prod = self._monta_convert_qty_between_uoms(
                    q_move, getattr(move, "product_uom", False), getattr(move.product_id, "uom_id", False)
                )
                req_by_prod[move.product_id] += q_prod

        shortages = []
        for prod, req_q in req_by_prod.items():
            on_hand = OutboundSvc._get_on_hand_at_location(prod, self.location_id)
            if on_hand + 1e-6 < req_q:
                shortages.append(
                    f"{prod.display_name}: shipped {req_q}, on-hand at {self.location_id.display_name} is {on_hand}"
                )

        if shortages:
            err = f"Cannot auto-validate shipped picking {self.name} ({ref}) — insufficient stock: " + "; ".join(shortages)
            today_wh = self._monta_today_in_warehouse_tz(cfg=cfg)
            should_alert_today = (self.monta_last_stock_alert_date != today_wh)
            shortage_vals = {"monta_confirm_error": err}
            if should_alert_today:
                shortage_vals["monta_last_stock_alert_date"] = today_wh
            self.sudo().write(shortage_vals)
            Log.log_event(
                name=f"Shipped Picking Validation Blocked [{self.name}]",
                payload={"picking": self.name, "monta_ref": ref, "shortages": shortages},
                level="error",
                sale_order=self.sale_id,
                picking=self,
                category="shipment_confirm",
            )
            if should_alert_today and cfg:
                cfg.notify_alert(
                    subject=f"Low Stock Blocking Delivery Close: {self.name}",
                    body_text=err,
                    target_record=self,
                )
            if "monta.confirmation.retry" in self.env:
                self.env["monta.confirmation.retry"].sudo().record_failure(
                    picking=self,
                    operation_type="shipment_confirm",
                    monta_ref=ref,
                    error_message=err,
                    payload={"meta": meta},
                    skip_alert=True,
                )
            return False

        # Check tracked products: if Odoo can auto-reserve available lots, use them; otherwise wait as a whole.
        missing_lots = self._monta_find_missing_lot_moves(active_moves, move_target_qty)
        if missing_lots:
            try:
                self.sudo().action_assign()
            except Exception:
                pass
            missing_lots = self._monta_find_missing_lot_moves(active_moves, move_target_qty)

        if missing_lots:
            # Keep untracked moves' shipped qty synced if needed, leave ENTIRE delivery open
            self._monta_mark_waiting_for_lot(
                missing_lots,
                prefix="Shipped by Monta.",
                operation_type="shipment_confirm",
                monta_ref=ref,
                retry_payload={"meta": meta, "waiting_for_lot": True},
                target_qty_map=move_target_qty,
            )
            return False

        try:
            with self.env.cr.savepoint():
                is_short_shipment = False
                for move in active_moves:
                    tgt = move_target_qty.get(move.id, move.product_uom_qty)
                    if tgt + 1e-6 < move.product_uom_qty:
                        is_short_shipment = True
                self._monta_apply_target_quantities_preserving_lots(active_moves, move_target_qty)

                existing_bo_ids = set(
                    self.env["stock.picking"].sudo().search([("backorder_id", "=", self.id)]).ids
                ) if "backorder_id" in self._fields else set()

                close_ctx = {
                    "skip_backorder": not is_short_shipment,
                    "picking_label_report": False,
                    "monta_skip_push": True,
                    "monta_automated_close": True,
                    "monta_mark_backorder_not_pushable": True,
                    "monta_no_extra_so_line": True,
                }
                res = self.sudo().with_context(**close_ctx).button_validate()
                # If Odoo returned a backorder confirmation wizard dict on a short shipment, process it automatically
                if isinstance(res, dict) and res.get("res_model") == "stock.backorder.confirmation":
                    wiz_id = res.get("res_id")
                    wiz_ctx = dict(res.get("context") or {})
                    wiz_ctx.update({
                        "monta_skip_push": True,
                        "monta_automated_close": True,
                        "monta_mark_backorder_not_pushable": True,
                    })
                    wiz = (
                        self.env["stock.backorder.confirmation"].sudo().with_context(**wiz_ctx).browse(wiz_id)
                        if wiz_id
                        else self.env["stock.backorder.confirmation"].sudo().with_context(**wiz_ctx).create({
                            "pick_ids": [(4, self.id)],
                        })
                    )
                    wiz.process()

                # Mark any newly created backorder as not pushable via normal buttons/jobs
                if "backorder_id" in self._fields:
                    new_bos = self.env["stock.picking"].sudo().search([
                        ("backorder_id", "=", self.id),
                        ("id", "not in", list(existing_bo_ids)),
                    ])
                    if new_bos:
                        new_bos.sudo().write({"monta_block_auto_push_backorder": True})

                # Adjustment 8: Never auto-confirm expired lots or unexpected wizards
                if self.state != "done":
                    return self._monta_handle_validation_not_done(
                        res,
                        operation_type="shipment_confirm",
                        monta_ref=ref,
                        retry_payload={"meta": meta, "waiting_for_lot": True},
                    )

                self._monta_backdate_done_picking(shipped_dt)
                self._monta_record_lot_source_on_done()
                self._monta_clear_waiting_for_lot()
            return True
        except Exception as exc:
            err = f"Validation error on shipped picking {self.name} ({ref}): {exc}"
            self.sudo().write({"monta_confirm_error": err})
            Log.log_event(
                name=f"Shipped Picking Validation Error [{self.name}]",
                payload={"picking": self.name, "monta_ref": ref, "error": str(exc)},
                level="error",
                sale_order=self.sale_id,
                picking=self,
                category="shipment_confirm",
            )
            if "monta.confirmation.retry" in self.env:
                self.env["monta.confirmation.retry"].sudo().record_failure(
                    picking=self,
                    operation_type="shipment_confirm",
                    monta_ref=ref,
                    error_message=err,
                    payload={"meta": meta},
                )
            return False

    @api.model
    def _monta_in_test_mode(self):
        return (
            bool(getattr(threading.current_thread(), "testing", False))
            or bool(self.env.registry.in_test_mode())
            or bool(tools.config.get("test_enable"))
        )

    def _monta_acquire_picking_row_lock(self):
        """
        Acquire FOR NO KEY UPDATE NOWAIT on this picking row inside a savepoint.
        Using FOR NO KEY UPDATE preserves full mutual exclusion against concurrent
        push/cancel/updates on stock_picking without blocking FK inserts into
        monta.confirmation.retry or monta.sale.log.
        Flushes pending ORM writes BEFORE the try block so flush/serialization errors
        propagate to Odoo (allowing transaction retry) instead of being misclassified
        as "locked by another job".
        Returns (acquired_bool, fresh_state, fresh_pushed, fresh_push_state, fresh_cancel_state, fresh_wid).
        """
        self.ensure_one()
        if callable(getattr(self.env, "flush_all", None)):
            self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "SELECT state, monta_pushed, monta_push_state, monta_cancel_state, monta_webshop_order_id "
                    "FROM stock_picking WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                    (self.id,),
                )
                row = self.env.cr.fetchone()
        except Exception as exc:
            _logger.info(
                "[Monta Push Lock] Picking %s (id=%s) is locked by another job: %s",
                self.name, self.id, exc,
            )
            return False, None, None, None, None, None

        if not row:
            return False, None, None, None, None, None
        if len(row) >= 5:
            return True, row[0], bool(row[1]), row[2], row[3] or "none", row[4]
        # Fallback for 4-column legacy mock cursors
        return True, row[0], bool(row[1]), row[2], (self.monta_cancel_state or "none"), row[3]

    def _monta_try_lock_picking_skip_locked(self):
        """
        Lock this delivery row with FOR NO KEY UPDATE SKIP LOCKED inside a savepoint
        (so child rows with a foreign key to stock_picking, such as monta.confirmation.retry,
        can still be inserted while this row is locked).
        Flushes pending ORM writes BEFORE the try block so flush/serialization errors
        propagate to Odoo instead of being misclassified as "locked".
        Returns True if this transaction acquired the lock, False if another job
        already holds it (caller skips the delivery and lets the next run handle it).
        """
        self.ensure_one()
        if not callable(getattr(self.env.cr, "execute", None)):
            return True
        if callable(getattr(self.env, "flush_all", None)):
            self.env.flush_all()
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "SELECT id FROM stock_picking WHERE id = %s FOR NO KEY UPDATE SKIP LOCKED",
                    (self.id,),
                )
                return bool(self.env.cr.fetchone())
        except Exception as exc:
            _logger.info(
                "[Monta Row Lock] Picking %s (id=%s) skipped (lock error: %s)",
                self.name, self.id, exc,
            )
            return False

    def _monta_acquire_picking_cancel_lock(self, lock_timeout_ms=5000):
        """
        Try to acquire FOR NO KEY UPDATE on this picking with a bounded lock_timeout.
        Handles BOTH lock_timeout (55P03) AND REPEATABLE READ SerializationFailure
        ('could not serialize access due to concurrent update', 40001).
        Always resets lock_timeout afterwards because SET LOCAL persists for the
        entire transaction when a savepoint succeeds.
        Returns (acquired_bool, db_state, db_pushed, db_push_state, db_cancel_state, db_wid, reason).
        """
        self.ensure_one()
        prev_timeout = None
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("SHOW lock_timeout")
                r = self.env.cr.fetchone()
                if r and r[0] is not None:
                    prev_timeout = str(r[0])
        except Exception:
            prev_timeout = None

        timeout_val = f"{max(1, int(lock_timeout_ms))}ms"
        acquired = False
        row = None
        fail_reason = None
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("SET LOCAL lock_timeout = %s", (timeout_val,))
                self.env.cr.execute(
                    "SELECT state, monta_pushed, monta_push_state, monta_cancel_state, monta_webshop_order_id "
                    "FROM stock_picking WHERE id = %s FOR NO KEY UPDATE",
                    (self.id,),
                )
                row = self.env.cr.fetchone()
                acquired = True
        except Exception as exc:
            pgcode = getattr(exc, "pgcode", None)
            msg_low = str(exc).lower()
            if pgcode == "40001" or "could not serialize access" in msg_low:
                fail_reason = "concurrent_update"
            elif pgcode == "55P03" or "lock timeout" in msg_low or "could not obtain lock" in msg_low:
                fail_reason = "lock_timeout"
            else:
                fail_reason = f"lock_error: {exc}"
            _logger.info(
                "[Monta Cancel Lock] Picking %s (id=%s) could not lock (%s): %s",
                self.name, self.id, fail_reason, exc,
            )
        finally:
            try:
                with self.env.cr.savepoint():
                    if prev_timeout is not None:
                        self.env.cr.execute("SET LOCAL lock_timeout = %s", (prev_timeout,))
                    else:
                        self.env.cr.execute("SET LOCAL lock_timeout = '0'")
            except Exception:
                pass

        if not acquired or not row:
            return False, None, None, None, None, None, (fail_reason or "not_found")
        if len(row) >= 5:
            return True, row[0], bool(row[1]), row[2], row[3] or "none", row[4], None
        return True, row[0], bool(row[1]), row[2], (self.monta_cancel_state or "none"), row[3], None

    def _monta_has_open_cancel_retry(self):
        self.ensure_one()
        if "monta.confirmation.retry" not in self.env:
            return False
        return bool(
            self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", self.id),
                ("operation_type", "=", "outbound_cancel"),
                ("state", "=", "pending"),
            ], limit=1)
        )

    def _monta_try_advisory_xact_lock(self, tag, value):
        """Non-blocking transaction-scoped PostgreSQL advisory lock."""
        key = _monta_lock_key_int64(tag, value)
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,))
        row = self.env.cr.fetchone()
        return bool(row and row[0])

    @api.model
    def _monta_is_transient_push_failure(self, status, body):
        """
        Return True for transient failures where we do not know whether Monta received
        the order (timeout, network error, HTTP 429, or 5xx).
        Local config guard blocks (status=0 with note='Blocked: ...') are NOT transient.
        """
        if status == 429 or (isinstance(status, int) and status >= 500):
            return True
        if status == 0:
            if isinstance(body, dict):
                note = str(body.get("note") or "")
                err = str(body.get("error") or "").lower()
                if note.startswith("Blocked:") or "not configured" in err:
                    return False
            return True
        return False

    def _monta_verify_duplicate_exists(self, sale_order, webshop_order_id):
        """
        Verify a Monta 'already exists' response before counting it as sent:
          1. Another non-extra delivery (older or already pushed) uses this number -> error.
          2. One exact GET /order/<webshop_order_id>:
             - GET fails (network/timeout/429/5xx/non-2xx/non-404) -> pending (retry later).
             - 404 or deleted or cancelled -> error (stay open, hint to mark as extra).
             - Blocked (and not cancelled/deleted) -> sent_blocked (count as sent + warning).
             - Active -> sent (count as sent + log note).
        """
        self.ensure_one()
        from ..services.monta_status_normalizer import MontaStatusNormalizer
        from ..services.monta_status_resolver import MontaStatusResolver

        other = self._monta_find_blocking_other_picking(
            so=sale_order,
            webshop_order_id=webshop_order_id,
            check_all_orders=True,
        )
        if other:
            return (
                "error",
                f"Monta order {webshop_order_id} is already used by another delivery ({other.name}). {_COPY_EXTRA_HINT}",
                None,
                None,
            )

        try:
            get_status, get_body = sale_order._monta_request(
                "GET",
                f"/order/{quote(webshop_order_id, safe='')}",
            )
        except Exception as exc:
            return (
                "pending",
                f"Monta reported {webshop_order_id} already exists, but verification GET failed ({exc}). Will check again later.",
                None,
                None,
            )

        if get_status == 404:
            return (
                "error",
                f"Monta reported {webshop_order_id} already exists, but GET returned 404 (order deleted or not found in Monta). {_COPY_EXTRA_HINT}",
                get_body,
                None,
            )

        if not (200 <= get_status < 300):
            return (
                "pending",
                f"Monta reported {webshop_order_id} already exists, but verification GET failed (HTTP {get_status}). Will check again later.",
                {"_get_status_code": get_status, "body": get_body},
                None,
            )

        order_dict = {}
        if isinstance(get_body, dict):
            order_dict = get_body["Order"] if isinstance(get_body.get("Order"), dict) else get_body

        raw_status = (
            MontaStatusResolver._pick(
                order_dict,
                "DeliveryStatusDescription",
                "deliveryStatusDescription",
                "Status",
                "status",
                "CurrentStatus",
                "currentStatus",
            )
            or ""
        )
        raw_low = raw_status.lower()

        is_deleted = any(
            MontaStatusResolver._truthy_flag(order_dict.get(k))
            for k in ("Deleted", "IsDeleted", "deleted", "isDeleted")
        ) or ("deleted" in raw_low) or ("verwijderd" in raw_low)
        if is_deleted:
            return (
                "error",
                f"Monta order {webshop_order_id} is deleted in Monta. {_COPY_EXTRA_HINT}",
                order_dict,
                None,
            )

        is_cancelled = any(
            MontaStatusResolver._truthy_flag(order_dict.get(k))
            for k in ("Cancelled", "Canceled", "IsCancelled", "IsCanceled", "cancelled", "canceled")
        ) or (MontaStatusNormalizer.group_from_text(raw_status) == "cancelled")
        if is_cancelled:
            return (
                "error",
                f"Monta order {webshop_order_id} is cancelled in Monta. {_COPY_EXTRA_HINT}",
                order_dict,
                None,
            )

        is_blocked = (
            MontaStatusResolver._is_blocked_header(order_dict)
            or (MontaStatusNormalizer.group_from_text(raw_status) == "blocked")
        )
        if is_blocked:
            reason = (
                MontaStatusResolver._pick(
                    order_dict,
                    "BlockedMessage",
                    "blockedMessage",
                    "DeliveryMessage",
                    "Message",
                    "Reason",
                )
                or raw_status
                or "Blocked"
            )
            return (
                "sent_blocked",
                f"Order is in Monta but blocked ({webshop_order_id}): {reason}",
                order_dict,
                reason,
            )

        return (
            "sent",
            f"Order {webshop_order_id} already existed in Monta and was verified active.",
            order_dict,
            None,
        )

    def _monta_finalize_sent_picking(
        self,
        sale_order,
        webshop_order_id,
        status,
        body,
        cfg,
        is_renewal,
        is_sub,
        duplicate_outcome=None,
        duplicate_msg=None,
        blocked_reason=None,
        sent_lines=None,
    ):
        self.ensure_one()
        Status = self.env["monta.order.status"].sudo()
        now = fields.Datetime.now()
        monta_ref = self._monta_extract_monta_ref(body, webshop_order_id)

        vals_status = {
            "status": "Sent",
            "status_code": status,
            "source": "orders",
            "monta_order_ref": monta_ref,
            "status_raw": json.dumps(body or {}, ensure_ascii=False),
            "last_sync": now,
        }
        if duplicate_outcome == "sent_blocked":
            vals_status["monta_raw_status"] = f"Blocked — {blocked_reason}" if blocked_reason else "Blocked"
            vals_status["delivery_message"] = blocked_reason or "Blocked"

        if is_renewal:
            Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_status)
        else:
            Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_status)

        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")

        pick_vals = {
            "monta_pushed": True,
            "monta_push_state": "sent",
            "monta_push_error": False,
            "monta_push_attempts": 0,
            "monta_push_next_retry_at": False,
            "monta_push_last_error_kind": False,
            "monta_last_push": now,
            "monta_status": (
                (f"Blocked — {blocked_reason}" if blocked_reason else "Blocked")
                if duplicate_outcome == "sent_blocked"
                else "Sent to Monta"
            ),
        }
        if duplicate_outcome == "sent_blocked" and "monta_status_group" in self._fields:
            pick_vals["monta_status_group"] = "blocked"
        if "monta_push_first_failed_at" in self._fields:
            pick_vals["monta_push_first_failed_at"] = False
        if "monta_push_needs_get_check" in self._fields:
            pick_vals["monta_push_needs_get_check"] = False
        if "monta_address_error_alert_key" in self._fields:
            pick_vals["monta_address_error_alert_key"] = False
        if "monta_renewal_check_note_key" in self._fields:
            pick_vals["monta_renewal_check_note_key"] = False
        if sent_lines and "monta_sent_lines_json" in self._fields:
            sent_map = self._monta_normalize_sku_qty_map(sent_lines)
            if sent_map:
                pick_vals["monta_sent_lines_json"] = json.dumps(sent_map, sort_keys=True, ensure_ascii=False)
        self.write(pick_vals)

        if cfg and hasattr(cfg, "clear_settings_alert"):
            try:
                cfg.clear_settings_alert()
            except Exception:
                pass

        label = self._monta_delivery_label()
        if duplicate_outcome == "sent_blocked":
            msg_success = (
                f"⚠️ Monta Integration: {label} {self.name} ({webshop_order_id}) — "
                f"Order is in Monta but blocked. Reason: {blocked_reason or 'Blocked'}."
            )
        elif duplicate_outcome == "sent":
            msg_success = (
                f"ℹ️ Monta Integration: {label} {self.name} ({webshop_order_id}) already existed "
                f"in Monta (verified active) — marked as sent without creating a duplicate."
            )
        elif duplicate_outcome == "legacy_duplicate":
            msg_success = (
                f"ℹ️ Monta Integration: {label} {self.name} ({webshop_order_id}) already existed "
                f"in Monta — marked as sent without creating a duplicate."
            )
        else:
            speed_dict = dict(sale_order._fields["monta_delivery_type"].selection) if sale_order and "monta_delivery_type" in sale_order._fields else {}
            speed_str = speed_dict.get(sale_order.monta_delivery_type, "Standard") if sale_order and getattr(sale_order, "monta_delivery_type", False) else "Standard"
            msg_success = (
                f"✅ Monta Integration: {label} {self.name} is sent to Monta "
                f"with {speed_str}."
            )

        _monta_post_note_sudo(self, msg_success, subtype_xmlid="mail.mt_note")
        if sale_order:
            _monta_post_note_sudo(sale_order, msg_success, subtype_xmlid="mail.mt_note")

        # Write solved note on any linked support ticket without closing it (non-blocking)
        self._monta_notify_ticket_resolved(
            duplicate_outcome=duplicate_outcome,
            blocked_reason=blocked_reason,
        )

        defer_validation = bool(cfg and cfg.validate_only_on_monta_shipped)
        if defer_validation:
            _logger.info(
                "[Monta] Deferring validation of %s until Monta confirms Shipped status.",
                self.name,
            )
            try:
                self.action_assign()
            except Exception:
                pass
        else:
            self._monta_auto_validate_immediately()

    def _monta_queue_push_after_commit(self, sale_order=None):
        """
        Persist the fixed WebshopOrderId and mark the picking 'pending' inside the
        current Odoo transaction, then register a cr.postcommit callback so HTTP
        calls happen ONLY after PostgreSQL commits. Zero HTTP calls happen here.
        Returns 'queued', True (if already pushed), or False (blocked/error).
        """
        self.ensure_one()
        if not self._is_monta_push_eligible():
            return False

        if self.monta_pushed:
            return True

        if not sale_order:
            sale_order = self.sale_id

        webshop_order_id = self._monta_make_webshop_order_id(sale_order)
        if not webshop_order_id:
            return False

        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        is_renewal = not self._monta_is_base_webshop_id(webshop_order_id, sale_order)

        # Step 7 pre-push validation before queuing (zero HTTP calls; shows error immediately
        # and prevents pending cron retry loops when delivery street/postcode/city is empty).
        if (
            cfg
            and getattr(cfg, "use_improved_address_split", False)
            and not getattr(sale_order, "monta_shipper_code", False)
            and hasattr(sale_order, "_monta_check_address_before_push")
        ):
            missing_fields, _addr_warnings = sale_order._monta_check_address_before_push(
                cfg=cfg, log_ref=self.name
            )
            if missing_fields:
                smart_errors = bool(getattr(cfg, "enable_error_classification_and_tickets", False))
                self._monta_handle_missing_delivery_address(
                    sale_order=sale_order,
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    missing_fields=missing_fields,
                    cfg=cfg,
                    smart_errors=smart_errors,
                )
                return False
            if "monta_address_error_alert_key" in self._fields and self.monta_address_error_alert_key:
                self.sudo().write({"monta_address_error_alert_key": False})

        # 1.4.01 pre-send check for renewal deliveries (removed free lines & qty vs invoice)
        renewal_mismatch = StockPicking._monta_check_renewal_against_invoice(self, sale_order)
        if renewal_mismatch:
            smart_errors = bool(cfg and getattr(cfg, "enable_error_classification_and_tickets", False))
            StockPicking._monta_handle_renewal_invoice_mismatch(
                self,
                sale_order=sale_order,
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                mismatch=renewal_mismatch,
                smart_errors=smart_errors,
            )
            return False
        if "monta_renewal_check_note_key" in self._fields and self.monta_renewal_check_note_key:
            self.sudo().write({"monta_renewal_check_note_key": False})

        if not self.monta_is_extra_delivery:
            blocking = self._monta_find_blocking_other_picking(
                so=sale_order,
                webshop_order_id=webshop_order_id,
                invoice=self._monta_resolve_picking_invoice(sale_order),
            )
            if blocking:
                self._monta_record_push_error(
                    sale_order,
                    f"Another delivery ({blocking.name}) already uses {webshop_order_id}. {_COPY_EXTRA_HINT}",
                )
                return False

        Status = self.env["monta.order.status"].sudo()
        existing = Status.search(
            [
                ("order_name", "=", webshop_order_id),
                ("status", "in", ["Sent", "sent"]),
            ],
            limit=1,
        )
        if existing and existing.picking_id and existing.picking_id.id != self.id:
            other_p = existing.picking_id
            if not other_p.monta_is_extra_delivery and (other_p.id < self.id or other_p.monta_pushed):
                self._monta_record_push_error(
                    sale_order,
                    f"Monta order {webshop_order_id} was already sent for delivery {other_p.name}. {_COPY_EXTRA_HINT}",
                )
                return False

        now = fields.Datetime.now()
        was_pending = (self.monta_push_state == "pending")
        q_vals = {
            "monta_push_state": "pending",
            "monta_push_queued_at": now,
            "monta_push_error": False,
            "monta_push_attempts": 0,
            "monta_push_next_retry_at": False,
            "monta_push_last_error_kind": False,
        }
        if not was_pending and "monta_push_first_failed_at" in self._fields:
            q_vals["monta_push_first_failed_at"] = False
        self.sudo().write(q_vals)

        if is_renewal:
            Status.upsert_for_renewal(
                sale_order,
                self,
                webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Queued for post-commit push"}, ensure_ascii=False),
            )
        else:
            Status.upsert_for_order(
                sale_order,
                order_name=webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Queued for post-commit push"}, ensure_ascii=False),
            )

        postcommit = self.env.cr.postcommit
        pending_ids = postcommit.data.setdefault("monta_postcommit_picking_ids", [])
        if self.id not in pending_ids:
            pending_ids.append(self.id)

        if not postcommit.data.get("monta_postcommit_registered"):
            postcommit.data["monta_postcommit_registered"] = True
            registry = self.env.registry

            def _run_after_commit():
                ids_to_push = list(pending_ids)
                pending_ids.clear()
                self._monta_dispatch_postcommit_ids(registry, ids_to_push)

            postcommit.add(_run_after_commit)

        _logger.info(
            "[Monta Push] Queued picking %s (%s) for post-commit push.",
            self.name, webshop_order_id,
        )
        return "queued"

    @classmethod
    def _monta_dispatch_postcommit_ids(cls, registry, picking_ids, stop_on_settings_error=False):
        """
        Process queued picking IDs after commit. Each picking runs in its own
        fresh cursor and try/except so one failure never stops the other deliveries,
        and a savepoint-rolled-back picking is safely skipped.
        When stop_on_settings_error=True (cron recovery), stops the batch immediately
        on a Monta login/settings failure (401, 403, invalid origin, URL guard).
        """
        for pid in picking_ids:
            hit_settings_error = False
            try:
                with registry.cursor() as new_cr:
                    try:
                        new_env = api.Environment(
                            new_cr,
                            SUPERUSER_ID,
                            {
                                "monta_create_delivery": True,
                                "monta_push_now": True,
                                "monta_finish_pending": True,
                            },
                        )
                        picking = new_env["stock.picking"].browse(pid)
                        if not picking.exists():
                            _logger.info(
                                "[Monta Post-Commit] Picking id=%s no longer exists (rolled back) — skipping.",
                                pid,
                            )
                            continue
                        if picking.state in ("done", "cancel") or picking.monta_pushed:
                            continue
                        if picking.monta_push_state != "pending":
                            continue
                        picking._monta_execute_push_locked()
                        last_kind = (getattr(picking, "monta_push_last_error_kind", "") or "").strip()
                        if stop_on_settings_error and (
                            last_kind.startswith("auth_") or last_kind.startswith("settings_")
                        ):
                            hit_settings_error = True
                        new_cr.commit()
                    except Exception:
                        new_cr.rollback()
                        _logger.exception(
                            "[Monta Post-Commit] Unexpected error pushing picking id=%s", pid
                        )
            except Exception:
                _logger.exception(
                    "[Monta Post-Commit] Failed opening cursor for picking id=%s", pid
                )
            if hit_settings_error:
                _logger.warning(
                    "[Monta Pending Cron] Halting batch after settings/auth error on picking id=%s.",
                    pid,
                )
                break

    @api.model
    def _cron_monta_process_pending_pushes(self, limit=50):
        """
        Recovery cron (every 5 minutes):
          1. FIRST processes due outbound_cancel and outbound_cancel_verify retries so
             waiting cancels run before any pending push can send a parcel out.
          2. THEN finishes deliveries stuck in monta_push_state='pending'
             (excluding any delivery with a cancel request).
          3. FINALLY checks if deliveries have waited longer than pending_ticket_after_hours
             and creates/updates the single shared 'N deliveries wait for Monta' ticket.
        Handles at most 50 per run, and finishes pending deliveries even if
        use_fixed_renewal_order_id was turned OFF in the meantime.
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        if not cfg or not cfg.enabled:
            return 0
        if callable(getattr(cfg, "is_rate_limited", None)) and cfg.is_rate_limited():
            _logger.info("[Monta Pending Cron] Skipping run: shared HTTP 429 cooldown is active.")
            return 0

        cap = min(max(1, int(limit or 50)), 50)

        # 1. Process waiting cancels & post-timeout 404 re-checks FIRST (commit per cancel in cron)
        if "monta.confirmation.retry" in self.env:
            try:
                self.env["monta.confirmation.retry"].sudo().process_due_cancel_retries(
                    limit=cap, allow_commit=True
                )
            except Exception:
                _logger.exception("[Monta Pending Cron] Error processing due cancel retries")

        now = fields.Datetime.now()
        cutoff = now - timedelta(minutes=2)
        pending = self.sudo().search(
            [
                ("picking_type_code", "=", "outgoing"),
                ("monta_bun_import", "=", False),
                ("monta_pushed", "=", False),
                ("monta_push_state", "=", "pending"),
                "|",
                ("monta_block_auto_push_backorder", "=", False),
                ("monta_is_extra_delivery", "=", True),
                "|",
                ("monta_cancel_state", "=", False),
                ("monta_cancel_state", "=", "none"),
                ("state", "not in", ("done", "cancel")),
                "|",
                "&",
                ("monta_push_next_retry_at", "!=", False),
                ("monta_push_next_retry_at", "<=", now),
                "&",
                ("monta_push_next_retry_at", "=", False),
                "|",
                ("monta_push_queued_at", "=", False),
                ("monta_push_queued_at", "<=", cutoff),
            ],
            order="monta_push_next_retry_at asc, monta_push_queued_at asc, id asc",
            limit=cap,
        )
        if pending:
            _logger.info(
                "[Monta Pending Cron] Processing %d pending delivery push(es).",
                len(pending),
            )
            self._monta_dispatch_postcommit_ids(
                self.env.registry, pending.ids, stop_on_settings_error=True
            )

        # 3. Check shared pending-too-long ticket (Correction 4, non-blocking).
        # Run in a fresh cursor so PostgreSQL REPEATABLE READ does not still see
        # deliveries that were just pushed and committed in step 2's new cursors.
        try:
            with self.env.registry.cursor() as check_cr:
                try:
                    check_env = api.Environment(check_cr, SUPERUSER_ID, {})
                    check_env["stock.picking"]._monta_check_pending_too_long_ticket()
                    check_cr.commit()
                except Exception:
                    check_cr.rollback()
                    _logger.exception(
                        "[Monta Pending Cron] Unexpected error checking pending-too-long ticket"
                    )
        except Exception:
            _logger.exception(
                "[Monta Pending Cron] Failed opening cursor for pending-too-long ticket check"
            )
        return len(pending)

    def _monta_check_existing_before_retry_post(self, sale_order, webshop_order_id):
        """
        Step 5 item 2: After a timeout/network/5xx error, ask Monta via GET /order/<wid>
        FIRST before sending POST /order again.
        Returns (outcome, message, body, blocked_reason, status_code):
          - 'not_found'    : 404 -> safe to POST /order with the same number
          - 'sent'         : 2xx active -> mark sent with ZERO duplicate POST
          - 'sent_blocked' : 2xx blocked -> mark sent_blocked with ZERO duplicate POST
          - 'error'        : 2xx cancelled/deleted or used by another delivery -> stop
          - 'settings'     : 401/403 or local URL/config guard -> 1 internal alert, no ticket
          - 'pending'      : GET failed (timeout/408/429/5xx) -> stay pending, do not POST
        """
        self.ensure_one()
        from ..services.monta_status_normalizer import MontaStatusNormalizer
        from ..services.monta_status_resolver import MontaStatusResolver

        other = self._monta_find_blocking_other_picking(
            so=sale_order,
            webshop_order_id=webshop_order_id,
            check_all_orders=True,
        )
        if other:
            return (
                "error",
                f"Monta order {webshop_order_id} is already used by another delivery ({other.name}). {_COPY_EXTRA_HINT}",
                None,
                None,
                0,
            )

        try:
            get_status, get_body = sale_order._monta_request(
                "GET",
                f"/order/{quote(webshop_order_id, safe='')}",
            )
        except Exception as exc:
            return (
                "pending",
                f"Pre-retry GET check for {webshop_order_id} failed ({exc}). Will check again later without re-posting.",
                {"error": str(exc)},
                None,
                0,
            )

        if get_status == 404:
            return ("not_found", f"Order {webshop_order_id} not found in Monta (404).", get_body, None, 404)

        if get_status in (401, 403):
            return (
                "settings",
                f"Pre-retry GET check failed with HTTP {get_status} (auth error).",
                get_body,
                None,
                get_status,
            )

        if get_status == 0 and isinstance(get_body, dict):
            note_low = str(get_body.get("note") or "").lower()
            err_low = str(get_body.get("error") or "").lower()
            if note_low.startswith("blocked:") or "not configured" in err_low:
                return (
                    "settings",
                    self._monta_format_sanitized_error(0, get_body),
                    get_body,
                    None,
                    0,
                )

        if not (isinstance(get_status, int) and 200 <= get_status < 300):
            return (
                "pending",
                f"Pre-retry GET check for {webshop_order_id} returned HTTP {get_status}. Will check again later without re-posting.",
                {"_get_status_code": get_status, "body": get_body},
                None,
                get_status,
            )

        order_dict = {}
        if isinstance(get_body, dict):
            order_dict = get_body["Order"] if isinstance(get_body.get("Order"), dict) else get_body

        raw_status = (
            MontaStatusResolver._pick(
                order_dict,
                "DeliveryStatusDescription",
                "deliveryStatusDescription",
                "Status",
                "status",
                "CurrentStatus",
                "currentStatus",
            )
            or ""
        )
        raw_low = raw_status.lower()

        is_deleted = any(
            MontaStatusResolver._truthy_flag(order_dict.get(k))
            for k in ("Deleted", "IsDeleted", "deleted", "isDeleted")
        ) or ("deleted" in raw_low) or ("verwijderd" in raw_low)
        if is_deleted:
            return (
                "error",
                f"Monta order {webshop_order_id} is deleted in Monta. {_COPY_EXTRA_HINT}",
                order_dict,
                None,
                get_status,
            )

        is_cancelled = any(
            MontaStatusResolver._truthy_flag(order_dict.get(k))
            for k in ("Cancelled", "Canceled", "IsCancelled", "IsCanceled", "cancelled", "canceled")
        ) or (MontaStatusNormalizer.group_from_text(raw_status) == "cancelled")
        if is_cancelled:
            return (
                "error",
                f"Monta order {webshop_order_id} is cancelled in Monta. {_COPY_EXTRA_HINT}",
                order_dict,
                None,
                get_status,
            )

        is_blocked = (
            MontaStatusResolver._is_blocked_header(order_dict)
            or (MontaStatusNormalizer.group_from_text(raw_status) == "blocked")
        )
        if is_blocked:
            reason = (
                MontaStatusResolver._pick(
                    order_dict,
                    "BlockedMessage",
                    "blockedMessage",
                    "DeliveryMessage",
                    "Message",
                    "Reason",
                )
                or raw_status
                or "Blocked"
            )
            return (
                "sent_blocked",
                f"Order is in Monta but blocked ({webshop_order_id}): {reason}",
                order_dict,
                reason,
                get_status,
            )

        return (
            "sent",
            f"Order {webshop_order_id} already exists in Monta (confirmed via GET after earlier timeout).",
            order_dict,
            None,
            get_status,
        )

    def _monta_queue_locked_push_retry(self, webshop_order_id=False, reason="lock_busy"):
        """
        Queue (or defer) an outbound_push retry 5 minutes later when the picking row lock
        or monta_push_wid advisory lock is busy and use_fixed_renewal_order_id is OFF.
        NEVER writes on self (stock_picking), never alerts, and never increments attempt_count.
        """
        self.ensure_one()
        if "monta.confirmation.retry" not in self.env:
            return False
        Retry = self.env["monta.confirmation.retry"].sudo()
        now = fields.Datetime.now()
        next_dt = now + timedelta(minutes=5)
        ref = webshop_order_id or self.monta_webshop_order_id or self.name
        msg = f"Deferred: delivery push lock was busy ({reason}); will retry in 5 minutes."
        try:
            with self.env.cr.savepoint():
                existing = Retry.search([
                    ("picking_id", "=", self.id),
                    ("operation_type", "=", "outbound_push"),
                    ("state", "in", ("pending", "failed_permanent")),
                ], limit=1)
                if existing:
                    existing.write({
                        "state": "pending",
                        "next_retry_at": next_dt,
                        "monta_ref": ref or existing.monta_ref,
                        "last_error": msg,
                    })
                    return existing
                return Retry.create({
                    "picking_id": self.id,
                    "operation_type": "outbound_push",
                    "monta_ref": ref,
                    "state": "pending",
                    "attempt_count": 0,
                    "first_failed_at": now,
                    "last_attempt_at": now,
                    "next_retry_at": next_dt,
                    "last_error": msg,
                    "payload_json": json.dumps({"deferred_lock": reason}),
                    "waiting_for_lot": False,
                })
        except Exception:
            _logger.exception("[Monta Push Lock] Failed queuing locked outbound_push retry for %s", self.name)
            return False

    def _monta_execute_push_locked(self, sale_order=None):
        """
        Execute the actual HTTP POST /order to Monta under row + advisory locks.
        Returns True ONLY when actually sent (2xx or verified active/blocked duplicate,
        or already pushed); returns False on error, transient pending, or lock contention.
        """
        self.ensure_one()
        if not self.exists():
            return False

        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        use_step2_rules = (
            bool(cfg and cfg.use_fixed_renewal_order_id)
            or bool(self.env.context.get("monta_finish_pending"))
            or self.monta_push_state == "pending"
        )
        smart_errors = bool(cfg and getattr(cfg, "enable_error_classification_and_tickets", False))

        # Acquire non-blocking row lock on this picking before any HTTP call
        acquired, db_state, db_pushed, db_push_state, db_cancel_state, _db_wid = self._monta_acquire_picking_row_lock()
        if not acquired:
            if not use_step2_rules:
                self._monta_queue_locked_push_retry(
                    webshop_order_id=self.monta_webshop_order_id or False,
                    reason="row_lock_busy",
                )
            return False
        if db_pushed:
            return True
        if db_state in ("done", "cancel"):
            return False
        if db_cancel_state in ("pending", "cancelled") or self._monta_has_open_cancel_retry():
            _logger.info(
                "[Monta Push] Aborting push for %s — delivery has an active cancel request (cancel_state=%s).",
                self.name, db_cancel_state,
            )
            return False

        if db_push_state == "pending":
            ineligible_reasons = []
            eligible = self.with_context(
                monta_collect_ineligible_reason=True,
                _monta_ineligible_reasons=ineligible_reasons,
            )._is_monta_push_eligible()
            if not eligible:
                reason = (
                    ineligible_reasons[-1]
                    if ineligible_reasons
                    else "Delivery is not eligible to push to Monta."
                )
                so_ref = sale_order or self.sale_id
                wid_ref = self.monta_webshop_order_id or False
                is_ren_ref = bool(wid_ref and so_ref and not self._monta_is_base_webshop_id(wid_ref, so_ref))
                self._monta_record_push_error(
                    so_ref,
                    reason,
                    webshop_order_id=wid_ref,
                    is_renewal=is_ren_ref,
                    record_retry=False,
                )
                return False
        elif not self._is_monta_push_eligible():
            return False

        if not sale_order:
            sale_order = self.sale_id

        webshop_order_id = self._monta_make_webshop_order_id(sale_order)
        if not webshop_order_id:
            return False

        # Acquire non-blocking advisory lock on the exact WebshopOrderId
        if not self._monta_try_advisory_xact_lock("monta_push_wid", webshop_order_id.lower()):
            _logger.info(
                "[Monta Push Lock] WebshopOrderId %s is currently being pushed by another job — skipping %s.",
                webshop_order_id, self.name,
            )
            if not use_step2_rules:
                self._monta_queue_locked_push_retry(
                    webshop_order_id=webshop_order_id,
                    reason="monta_push_wid_busy",
                )
            return False

        is_renewal = not self._monta_is_base_webshop_id(webshop_order_id, sale_order)

        if use_step2_rules and not self.monta_is_extra_delivery:
            blocking = self._monta_find_blocking_other_picking(
                so=sale_order,
                webshop_order_id=webshop_order_id,
                invoice=self._monta_resolve_picking_invoice(sale_order),
            )
            if blocking:
                self._monta_record_push_error(
                    sale_order,
                    f"Another delivery ({blocking.name}) already uses {webshop_order_id}. {_COPY_EXTRA_HINT}",
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    record_retry=False,
                )
                return False

        # Idempotency guard: Monta Status check
        Status = self.env["monta.order.status"].sudo()
        existing = Status.search(
            [
                ("order_name", "=", webshop_order_id),
                ("status", "in", ["Sent", "sent"]),
            ],
            limit=1,
        )
        if existing:
            if not use_step2_rules:
                return True
            if existing.picking_id and existing.picking_id.id != self.id:
                other_p = existing.picking_id
                if not other_p.monta_is_extra_delivery and (other_p.id < self.id or other_p.monta_pushed):
                    self._monta_record_push_error(
                        sale_order,
                        f"Monta order {webshop_order_id} was already sent for delivery {other_p.name}. {_COPY_EXTRA_HINT}",
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        record_retry=False,
                    )
                    return False

        # Warning for old base subscription orders (unchanged)
        f = sale_order._fields
        is_sub = (
            ("is_subscription" in f and sale_order.is_subscription)
            or ("plan_id" in f and bool(sale_order.plan_id))
            or ("subscription_state" in f and getattr(sale_order, "subscription_state", "") in ("2_renewal", "3_progress", "4_paused"))
        )
        if is_sub and not is_renewal:
            if sale_order.create_date and (fields.Datetime.now() - sale_order.create_date).days > 60:
                _logger.warning(
                    "[Monta Push] %s: Subscription SO %s is over 60 days old — "
                    "pushing base delivery anyway (remove this warning if not intended).",
                    self.name, sale_order.name,
                )

        # Snapshot creation
        if is_renewal:
            Status.upsert_for_renewal(
                sale_order,
                self,
                webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Push initiated"}, ensure_ascii=False),
            )
        else:
            Status.upsert_for_order(
                sale_order,
                order_name=webshop_order_id,
                status="Not sent",
                status_code=0,
                source="orders",
                status_raw=json.dumps({"note": "Push initiated"}, ensure_ascii=False),
            )

        # Step 5 item 2: After a timeout/network/5xx failure, ask Monta via GET FIRST
        # before sending POST /order again. Only POST if Monta returns 404.
        if smart_errors and bool(getattr(self, "monta_push_needs_get_check", False)):
            g_out, g_msg, g_body, g_blocked, g_code = self._monta_check_existing_before_retry_post(
                sale_order, webshop_order_id
            )
            if g_out in ("sent", "sent_blocked"):
                sent_lines_snapshot = None
                if not getattr(self, "monta_sent_lines_json", False):
                    try:
                        sent_lines_snapshot = self._prepare_monta_lines()
                    except Exception:
                        sent_lines_snapshot = None
                self._monta_finalize_sent_picking(
                    sale_order=sale_order,
                    webshop_order_id=webshop_order_id,
                    status=g_code or 200,
                    body=g_body or {},
                    cfg=cfg,
                    is_renewal=is_renewal,
                    is_sub=is_sub,
                    duplicate_outcome=g_out,
                    duplicate_msg=g_msg,
                    blocked_reason=g_blocked,
                    sent_lines=sent_lines_snapshot,
                )
                return True
            if g_out == "settings":
                info = self._monta_classify_push_error(g_code, g_body)
                if cfg and hasattr(cfg, "notify_settings_alert"):
                    cfg.notify_settings_alert(
                        kind_key=info["kind"],
                        subject=f"Monta Configuration / Login Error ({info['kind']})",
                        body_text=f"{info['plain_reason']}\n{info['action_hint']}\nDetails: {info['sanitized_detail']}",
                        target_record=self,
                    )
                if use_step2_rules:
                    self._monta_record_push_pending(
                        sale_order,
                        f"{info['plain_reason']} ({info['sanitized_detail']})",
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=g_code,
                        body=g_body,
                        error_kind=info["kind"],
                        needs_get_check=True,
                    )
                else:
                    self._monta_record_push_error(
                        sale_order,
                        f"{info['plain_reason']} ({info['sanitized_detail']})",
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=g_code,
                        body=g_body,
                        record_retry=False,
                    )
                return False
            if g_out == "pending":
                if use_step2_rules:
                    self._monta_record_push_pending(
                        sale_order,
                        g_msg,
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=g_code,
                        body=g_body,
                        error_kind=self._monta_classify_pending_error_kind(status_code=g_code, is_get_verify=True),
                        needs_get_check=True,
                    )
                elif "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().record_failure(
                        picking=self,
                        operation_type="outbound_push",
                        monta_ref=webshop_order_id,
                        error_message=g_msg,
                    )
                return False
            if g_out == "error":
                self._monta_record_push_error(
                    sale_order,
                    g_msg,
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    status_code=g_code,
                    body=g_body,
                    record_retry=False,
                )
                self._monta_create_support_ticket(
                    kind="push_duplicate_conflict",
                    reason=g_msg,
                    action_hint=f"Check order {webshop_order_id} in Monta. {_COPY_EXTRA_HINT}",
                    details=g_msg,
                )
                return False
            # g_out == "not_found" (404): confirmed absent in Monta -> clear flag and proceed to POST
            if "monta_push_needs_get_check" in self._fields:
                self.sudo().write({"monta_push_needs_get_check": False})

        # Step 7 pre-push delivery address validation (also runs on manual/forced send & retry jobs)
        addr_warnings = []
        if (
            cfg
            and getattr(cfg, "use_improved_address_split", False)
            and not getattr(sale_order, "monta_shipper_code", False)
            and hasattr(sale_order, "_monta_check_address_before_push")
        ):
            missing_fields, addr_warnings = sale_order._monta_check_address_before_push(
                cfg=cfg, log_ref=self.name
            )
            if missing_fields:
                self._monta_handle_missing_delivery_address(
                    sale_order=sale_order,
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    missing_fields=missing_fields,
                    cfg=cfg,
                    smart_errors=smart_errors,
                )
                return False
            if "monta_address_error_alert_key" in self._fields and self.monta_address_error_alert_key:
                self.sudo().write({"monta_address_error_alert_key": False})

        # 1.4.01 pre-send check for renewal deliveries (removed free lines & qty vs invoice)
        renewal_mismatch = StockPicking._monta_check_renewal_against_invoice(self, sale_order)
        if renewal_mismatch:
            StockPicking._monta_handle_renewal_invoice_mismatch(
                self,
                sale_order=sale_order,
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                mismatch=renewal_mismatch,
                smart_errors=smart_errors,
            )
            return False
        if "monta_renewal_check_note_key" in self._fields and self.monta_renewal_check_note_key:
            self.sudo().write({"monta_renewal_check_note_key": False})

        try:
            payload = self._monta_prepare_payload(sale_order, webshop_order_id)
        except ValidationError as verr:
            err_txt = str(verr).strip()
            is_uom_err = ("not a whole number" in err_txt.lower()) or ("non-whole" in err_txt.lower())
            from_auto = bool(
                self.env.context.get("monta_from_action_confirm")
                or self.env.context.get("monta_finish_pending")
            )
            if not smart_errors and not is_uom_err and not from_auto:
                raise
            info = self._monta_classify_push_error(0 if "configuration missing" in err_txt.lower() else 400, {"Message": err_txt})
            if info["category"] == "settings":
                if cfg and hasattr(cfg, "notify_settings_alert"):
                    cfg.notify_settings_alert(
                        kind_key=info["kind"],
                        subject=f"Monta Configuration Error ({info['kind']})",
                        body_text=f"{info['plain_reason']}\n{info['action_hint']}\nDetails: {err_txt}",
                        target_record=self,
                    )
                self._monta_record_push_error(
                    sale_order,
                    err_txt,
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    status_code=0,
                    body={"error": err_txt},
                    record_retry=False,
                )
                return False
            # Missing SKU / unresolvable component / non-whole UoM -> permanent error, stop at once
            sku_key = None if is_uom_err else info.get("sku")
            if not is_uom_err and not sku_key and info["kind"] == "push_sku":
                # Derive deterministic key from the first missing-SKU product on this picking
                m_comp = re.search(r"'([^']+)'", err_txt)
                if m_comp:
                    sku_key = f"MISSING-SKU:{m_comp.group(1)}"
            if "monta.confirmation.retry" in self.env:
                self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")
            self._monta_record_push_error(
                sale_order,
                err_txt,
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                status_code=0,
                body={"error": err_txt},
                record_retry=False,
            )
            if smart_errors:
                self._monta_create_support_ticket(
                    kind="push_uom" if is_uom_err else info["kind"],
                    reason=info["plain_reason"],
                    action_hint=info["action_hint"],
                    details=err_txt,
                    sku=sku_key,
                )
            elif is_uom_err and cfg and hasattr(cfg, "notify_alert"):
                so_name = sale_order.name if sale_order else "-"
                cfg.notify_alert(
                    subject=f"Non-Whole Unit of Measure Quantity: {self.name}",
                    body_text=f"Order: {so_name} | Delivery: {self.name}\n{err_txt}",
                    target_record=self,
                )
            return False

        if addr_warnings:
            self._monta_post_address_warnings_once(addr_warnings)

        try:
            status, body = sale_order._monta_request("POST", "/order", payload)
        except Exception as exc:
            if use_step2_rules:
                self._monta_record_push_pending(
                    sale_order,
                    f"Transient error during POST /order ({exc}). Will retry with the same number.",
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    status_code=0,
                    body={"error": str(exc)},
                    needs_get_check=True,
                )
                return False
            if smart_errors:
                uncertain_vals = {}
                if "monta_push_needs_get_check" in self._fields:
                    uncertain_vals["monta_push_needs_get_check"] = True
                if "monta_push_last_error_kind" in self._fields:
                    uncertain_vals["monta_push_last_error_kind"] = "timeout_or_network"
                if uncertain_vals:
                    self.sudo().write(uncertain_vals)
                if "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().record_failure(
                        picking=self,
                        operation_type="outbound_push",
                        monta_ref=webshop_order_id,
                        error_message=f"Transient error during POST /order ({exc}).",
                    )
                return False
            raise

        if 200 <= status < 300:
            self._monta_finalize_sent_picking(
                sale_order=sale_order,
                webshop_order_id=webshop_order_id,
                status=status,
                body=body,
                cfg=cfg,
                is_renewal=is_renewal,
                is_sub=is_sub,
                sent_lines=payload.get("Lines"),
            )
            return True

        if self._monta_is_duplicate_exists_error(status, body):
            if use_step2_rules:
                outcome, msg, verified_body, blocked_reason = self._monta_verify_duplicate_exists(
                    sale_order, webshop_order_id
                )
                if outcome in ("sent", "sent_blocked"):
                    self._monta_finalize_sent_picking(
                        sale_order=sale_order,
                        webshop_order_id=webshop_order_id,
                        status=status,
                        body=verified_body or body,
                        cfg=cfg,
                        is_renewal=is_renewal,
                        is_sub=is_sub,
                        duplicate_outcome=outcome,
                        duplicate_msg=msg,
                        blocked_reason=blocked_reason,
                        sent_lines=payload.get("Lines"),
                    )
                    return True
                if outcome == "pending":
                    get_code = verified_body.get("_get_status_code", 0) if isinstance(verified_body, dict) else 0
                    self._monta_record_push_pending(
                        sale_order,
                        msg,
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=get_code or status,
                        body=verified_body or body,
                        error_kind=self._monta_classify_pending_error_kind(status_code=get_code, is_get_verify=True),
                        needs_get_check=True,
                    )
                    return False
                # outcome == "error" (cancelled, deleted, or used by another delivery)
                self._monta_record_push_error(
                    sale_order,
                    msg,
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    status_code=status,
                    body=verified_body or body,
                    record_retry=False,
                )
                if smart_errors:
                    self._monta_create_support_ticket(
                        kind="push_duplicate_conflict",
                        reason=msg,
                        action_hint=f"Check order {webshop_order_id} in Monta. {_COPY_EXTRA_HINT}",
                        details=msg,
                    )
                return False

            # Switch OFF: legacy duplicate counts as sent (with log note)
            self._monta_finalize_sent_picking(
                sale_order=sale_order,
                webshop_order_id=webshop_order_id,
                status=status,
                body=body,
                cfg=cfg,
                is_renewal=is_renewal,
                is_sub=is_sub,
                duplicate_outcome="legacy_duplicate",
                sent_lines=payload.get("Lines"),
            )
            return True

        # Shared HTTP 429 cooldown for background jobs (never blocks manual user sends)
        if status == 429 and cfg and callable(getattr(cfg, "set_rate_limit_until", None)):
            cfg.set_rate_limit_until()

        # ── Step 5 Smart Error Classification & Tickets (when switch is ON) ────
        if smart_errors:
            info = self._monta_classify_push_error(status, body, payload=payload)

            # Correction 5: Our own settings / auth errors -> ONE internal alert, NO ticket per order
            if info["category"] == "settings":
                if cfg and hasattr(cfg, "notify_settings_alert"):
                    cfg.notify_settings_alert(
                        kind_key=info["kind"],
                        subject=f"Monta Configuration / Login Error ({info['kind']})",
                        body_text=f"{info['plain_reason']}\n{info['action_hint']}\nDetails: {info['sanitized_detail']}",
                        target_record=self,
                    )
                if "monta.confirmation.retry" in self.env:
                    self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")
                if use_step2_rules:
                    self._monta_record_push_pending(
                        sale_order,
                        f"{info['plain_reason']} ({info['sanitized_detail']})",
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=status,
                        body=body,
                        error_kind=info["kind"],
                        needs_get_check=False,
                    )
                else:
                    self._monta_record_push_error(
                        sale_order,
                        f"{info['plain_reason']} ({info['sanitized_detail']})",
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=status,
                        body=body,
                        record_retry=False,
                    )
                return False

            # Temporary errors (timeout/network, 408, 429, 5xx)
            if info["category"] == "temporary":
                needs_get = (status in (0, 408) or (isinstance(status, int) and status >= 500))
                if use_step2_rules:
                    self._monta_record_push_pending(
                        sale_order,
                        f"Transient POST error ({info['sanitized_detail']}). Will retry with the same number.",
                        webshop_order_id=webshop_order_id,
                        is_renewal=is_renewal,
                        status_code=status,
                        body=body,
                        needs_get_check=needs_get,
                    )
                    return False
                # Step 2 switch OFF: use monta.confirmation.retry (GET-checked on next retry if timeout/5xx)
                self._monta_record_push_error(
                    sale_order,
                    info["sanitized_detail"],
                    webshop_order_id=webshop_order_id,
                    is_renewal=is_renewal,
                    status_code=status,
                    body=body,
                    record_retry=True,
                )
                if needs_get:
                    uncertain_vals = {}
                    if "monta_push_needs_get_check" in self._fields:
                        uncertain_vals["monta_push_needs_get_check"] = True
                    if "monta_push_last_error_kind" in self._fields:
                        uncertain_vals["monta_push_last_error_kind"] = self._monta_classify_pending_error_kind(
                            status_code=status
                        )
                    if uncertain_vals:
                        self.sudo().write(uncertain_vals)
                return False

            # Permanent refusal (Codes 7/9/16/36/38, ASP.NET field errors, whole-word message, unknown 4xx):
            # STOP AT ONCE -> NO monta.confirmation.retry -> create ONE support ticket (or shared SKU ticket)
            if "monta.confirmation.retry" in self.env:
                self.env["monta.confirmation.retry"].sudo().mark_resolved(self, "outbound_push")
            err_summary = f"{info['plain_reason']} ({info['sanitized_detail']})"
            self._monta_record_push_error(
                sale_order,
                err_summary,
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                status_code=status,
                body=body,
                record_retry=False,
            )
            self._monta_create_support_ticket(
                kind=info["kind"],
                reason=info["plain_reason"],
                action_hint=info["action_hint"],
                details=info["sanitized_detail"],
                sku=info.get("sku"),
            )
            return False

        # ── Step 5 switch OFF: preserve Step 2 / legacy behaviour (without leaking payload PII!) ──
        sanitized_err = self._monta_format_sanitized_error(status, body)

        # Transient POST failure when Step 2 rules are active -> stay pending, NO confirmation retry
        if use_step2_rules and self._monta_is_transient_push_failure(status, body):
            needs_get = (status in (0, 408) or (isinstance(status, int) and status >= 500))
            self._monta_record_push_pending(
                sale_order,
                f"Transient POST error ({sanitized_err}). Will retry with the same number.",
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                status_code=status,
                body=body,
                needs_get_check=needs_get,
            )
            return False

        # Clear refusal (other 4xx, local guard, or switch OFF error)
        if use_step2_rules:
            self._monta_record_push_error(
                sale_order,
                sanitized_err,
                webshop_order_id=webshop_order_id,
                is_renewal=is_renewal,
                status_code=status,
                body=body,
                record_retry=True,
            )
            return False

        # Legacy switch OFF error handling (NEVER posts Payload Sent with customer PII!)
        if status in (0, 408) or (isinstance(status, int) and status >= 500):
            uncertain_vals = {}
            if "monta_push_needs_get_check" in self._fields:
                uncertain_vals["monta_push_needs_get_check"] = True
            if "monta_push_last_error_kind" in self._fields:
                uncertain_vals["monta_push_last_error_kind"] = self._monta_classify_pending_error_kind(
                    status_code=status
                )
            if uncertain_vals:
                self.sudo().write(uncertain_vals)

        vals_err = {
            "status": "Error",
            "status_code": status,
            "source": "orders",
            "status_raw": json.dumps(body or {}, ensure_ascii=False),
            "last_sync": fields.Datetime.now(),
        }
        if is_renewal:
            Status.upsert_for_renewal(sale_order, self, webshop_order_id, **vals_err)
        else:
            Status.upsert_for_order(sale_order, order_name=webshop_order_id, **vals_err)

        label = self._monta_delivery_label()
        msg_err_post = (
            f"❌ Monta Integration: {label} {self.name} is not sent to Monta "
            f"due to API error: {sanitized_err}"
        )
        _monta_post_note_sudo(self, msg_err_post, subtype_xmlid="mail.mt_note")
        if sale_order:
            _monta_post_note_sudo(sale_order, msg_err_post, subtype_xmlid="mail.mt_note")

        if "monta.confirmation.retry" in self.env:
            self.env["monta.confirmation.retry"].sudo().record_failure(
                picking=self,
                operation_type="outbound_push",
                monta_ref=webshop_order_id,
                error_message=sanitized_err,
            )

        return False

    def action_push_to_monta(self, sale_order=None):
        """
        Pushes the picking to Monta.
        When use_fixed_renewal_order_id is ON (and monta_push_now is not set),
        queues the push to run strictly after Odoo commits via cr.postcommit
        and returns 'queued'. Otherwise executes immediately and returns True/False.
        """
        self.ensure_one()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id)
        if (
            cfg
            and cfg.use_fixed_renewal_order_id
            and not self.env.context.get("monta_push_now")
        ):
            return self._monta_queue_push_after_commit(sale_order=sale_order)
        return self._monta_execute_push_locked(sale_order=sale_order)

    def _monta_is_duplicate_exists_error(self, status, body):
        if status not in (400, 409) or not isinstance(body, dict):
            return False
        reasons = body.get("OrderInvalidReasons") or []
        for r in reasons:
            if not isinstance(r, dict):
                continue
            code = r.get("Code", r.get("code"))
            try:
                if code is not None and not isinstance(code, bool) and int(code) == 1:
                    return True
            except (TypeError, ValueError):
                pass
            msg = (r.get("Message") or r.get("message") or "").lower()
            if "already exists" in msg or "bestaat al" in msg:
                return True
        top_msg = str(body.get("Message") or body.get("message") or "").lower()
        if "already exists" in top_msg or "bestaat al" in top_msg:
            return True
        return False

    def _monta_extract_monta_ref(self, body, fallback):
        if isinstance(body, dict):
            for k in ("OrderId", "orderId", "Id", "id", "MontaOrderId", "montaOrderId", "OrderNumber", "orderNumber"):
                v = body.get(k)
                if v:
                    return str(v)
        return fallback

    def action_confirm(self):
        res = super(StockPicking, self).action_confirm()
        ctx = dict(self.env.context)
        ctx["monta_from_action_confirm"] = True
        for picking in self:
            picking_ctx = picking.with_context(**ctx)
            if (
                picking_ctx._is_monta_push_eligible()
                and not picking.monta_pushed
                and picking.monta_push_state not in ("pending", "sent")
            ):
                picking_ctx.action_push_to_monta()
        return res

    @api.model
    def _monta_classify_cancel_response(self, status, body):
        """
        Classify Monta's response to DELETE /order/{webshop_id}:
          - 'accepted'         : 2xx, or 400/409 saying already cancelled
          - 'not_found'        : 404
          - 'not_yet_verified' : 400/409/422 saying 'Order is not yet verified' or code 42
          - 'transient'        : timeout/network (status 0, not local Blocked guard), 429, 5xx, 401/403
          - 'refused'          : any other 4xx (already picked/packed/shipped/handled) or local guard
        Returns (kind, readable_reason).
        """
        if isinstance(status, int) and 200 <= status < 300:
            return "accepted", f"HTTP {status}"
        if status == 404:
            return "not_found", "Order not found in Monta (HTTP 404)."

        messages = []
        codes = set()

        def _collect_item(item):
            if isinstance(item, dict):
                for mk in ("Message", "message", "Error", "error", "Description", "description", "note", "raw"):
                    mv = item.get(mk)
                    if mv and isinstance(mv, (str, int, float)):
                        s = str(mv).strip()
                        if s and s not in messages:
                            messages.append(s)
                for ck in ("Code", "code", "ErrorCode", "errorCode"):
                    cv = item.get(ck)
                    if cv is not None and not isinstance(cv, bool):
                        try:
                            codes.add(int(cv))
                        except (TypeError, ValueError):
                            pass
            elif item and isinstance(item, (str, int, float)):
                s = str(item).strip()
                if s and s not in messages:
                    messages.append(s)

        if isinstance(body, dict):
            _collect_item(body)
            # Explicitly check known Monta reason lists first, then ANY other list value in body
            checked_keys = set()
            for list_key in ("OrderDeleteInvalidReasons", "OrderInvalidReasons", "Errors", "errors"):
                if list_key in body and isinstance(body[list_key], list):
                    checked_keys.add(list_key)
                    for item in body[list_key]:
                        _collect_item(item)
            for k, val in body.items():
                if k in checked_keys or not isinstance(val, list):
                    continue
                for item in val:
                    _collect_item(item)
        elif isinstance(body, list):
            for item in body:
                _collect_item(item)
        elif body:
            _collect_item(body)

        combined = "; ".join(messages).strip()
        low = combined.lower()
        reason = f"HTTP {status}: {combined}" if combined else f"HTTP {status}"

        if status in (400, 409, 422):
            if any(m in low for m in _CANCEL_ALREADY_CANCELLED_MARKERS):
                return "accepted", reason
            if any(m in low for m in _CANCEL_NOT_VERIFIED_MARKERS) or 42 in codes:
                return "not_yet_verified", reason

        if status in (401, 403, 429) or (isinstance(status, int) and status >= 500):
            return "transient", reason
        if not status:
            if isinstance(body, dict):
                note = str(body.get("note") or "")
                err = str(body.get("error") or "").lower()
                if note.startswith("Blocked:") or "not configured" in err:
                    return "refused", reason
            return "transient", reason or "No response / timeout from Monta"

        return "refused", reason

    def _monta_post_internal_note(self, body, include_so=True):
        """Post an internal-only Log Note (subtype_xmlid='mail.mt_note') — never emails customers."""
        self.ensure_one()
        _monta_post_note_sudo(self, body, subtype_xmlid="mail.mt_note")
        if include_so and self.sale_id:
            _monta_post_note_sudo(self.sale_id, body, subtype_xmlid="mail.mt_note")

    def _monta_had_timeout_push(self, db_pushed=False, db_push_state=None):
        self.ensure_one()
        if db_pushed:
            return False
        if getattr(self, "monta_push_needs_get_check", False):
            return True
        kind = (self.monta_push_last_error_kind or "").strip().lower()
        if (
            kind in (
                "timeout_or_network",
                "server_5xx",
                "get_verify_timeout_or_network",
                "get_verify_server_5xx",
            )
            or "timeout" in kind
            or "connection" in kind
            or "network" in kind
            or "5xx" in kind
        ):
            return True
        pstate = db_push_state if db_push_state is not None else self.monta_push_state
        if pstate != "pending":
            return False
        err = (self.monta_push_error or "").lower()
        return bool(
            int(self.monta_push_attempts or 0) > 0
            or "timeout" in err
            or "timed out" in err
        )

    def _monta_queue_cancel_retry_without_picking_write(self, webshop_id, reason):
        """
        Called when action_cancel() hits lock_timeout or REPEATABLE READ
        SerializationFailure ('could not serialize access due to concurrent update').
        NEVER writes on self (stock_picking); creates an open outbound_cancel retry
        so the cron cancels in a fresh cursor.
        """
        self.ensure_one()
        now = fields.Datetime.now()
        wid = webshop_id or self.monta_webshop_order_id or self.name
        if "monta.confirmation.retry" in self.env:
            try:
                with self.env.cr.savepoint():
                    self.env["monta.confirmation.retry"].sudo().record_failure(
                        picking=self,
                        operation_type="outbound_cancel",
                        monta_ref=wid,
                        error_message=f"Deferred cancel due to concurrent push ({reason}); will cancel in fresh cursor.",
                        payload={"webshop_order_id": wid, "reason": reason},
                        next_retry_at=now,
                        skip_alert=True,
                    )
            except Exception:
                _logger.exception("[Monta Cancel] Failed queuing outbound_cancel retry for %s", self.name)
        if "monta.sale.log" in self.env:
            try:
                with self.env.cr.savepoint():
                    self.env["monta.sale.log"].sudo().log_event(
                        name=f"Cancel Queued (Concurrent Push) [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": wid, "reason": reason},
                        level="info",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
            except Exception:
                pass
        if self.sale_id and self.sale_id.sudo().state == "cancel":
            _monta_post_note_sudo(
                self.sale_id,
                f"⏳ Monta Integration: Order is cancelled, but delivery {self.name} waits for cancel in Monta.",
                subtype_xmlid="mail.mt_note",
            )

    def _monta_send_cancel_request(self, webshop_id, note="Delivery Cancelled in Odoo"):
        self.ensure_one()
        headers = {"Content-Type": "application/json-patch+json", "Accept": "application/json"}
        path = f"/order/{quote(str(webshop_id), safe='')}"
        try:
            if self.sale_id:
                return self.sale_id._monta_request("DELETE", path, {"Note": note}, headers=headers)
            from ..services.monta_client import MontaClient
            client = MontaClient(self.env, company=self.company_id)
            return client.request(None, "DELETE", path, payload={"Note": note}, headers=headers)
        except Exception as exc:
            return 0, {"error": str(exc)}

    def _monta_apply_cancel_outcome(
        self,
        webshop_id,
        status,
        body,
        had_timeout_push=False,
        from_retry=False,
    ):
        """
        Apply the result of DELETE /order/{webshop_id}.
        Returns True if the cancel reached a final outcome (cancelled in Odoo OR refused),
        False if still waiting for cancel in Monta ('pending').
        """
        self.ensure_one()
        kind, reason = self._monta_classify_cancel_response(status, body)
        now = fields.Datetime.now()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        Log = self.env["monta.sale.log"].sudo() if "monta.sale.log" in self.env else None
        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None

        if kind in ("accepted", "not_found"):
            if self.state not in ("done", "cancel"):
                super(StockPicking, self).action_cancel()
            write_vals = {
                "monta_cancel_state": "cancelled",
                "monta_cancel_error": False,
                "monta_cancel_requested_at": self.monta_cancel_requested_at or now,
                "monta_push_needs_get_check": False,
                "monta_push_last_error_kind": False,
            }
            if self.monta_push_state == "pending":
                write_vals.update({
                    "monta_push_state": "none",
                    "monta_push_next_retry_at": False,
                })
            self.sudo().write(write_vals)

            if Retry is not None:
                Retry.mark_resolved(self, "outbound_push")
                Retry.mark_resolved(self, "outbound_cancel")

            if kind == "not_found" and had_timeout_push:
                # Correction 3: 404 after a push timeout is not final — re-check once after 5 minutes
                if Retry is not None:
                    Retry.record_failure(
                        picking=self,
                        operation_type="outbound_cancel_verify",
                        monta_ref=webshop_id,
                        error_message="DELETE returned 404 after push timeout; scheduled 5-minute re-check in Monta.",
                        payload={"webshop_order_id": webshop_id, "after_timeout_404": True},
                        next_retry_at=now + timedelta(minutes=5),
                        skip_alert=True,
                    )
                self._monta_post_internal_note(
                    f"ℹ️ Monta Integration: Delivery {self.name} ({webshop_id}) cancelled in Odoo after Monta returned 404. "
                    f"Because the earlier send ended in a timeout, Monta will be checked once more in 5 minutes and cancelled if found."
                )
            elif kind == "not_found":
                self._monta_post_internal_note(
                    f"ℹ️ Monta Integration: Delivery {self.name} ({webshop_id}) not found in Monta (404) — cancelled in Odoo."
                )
            else:
                self._monta_post_internal_note(
                    f"✅ Monta Integration: Delivery {self.name} ({webshop_id}) cancelled in Monta ({reason}) and in Odoo."
                )

            if Log is not None:
                try:
                    Log.log_event(
                        name=f"Outbound Cancel Accepted [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": webshop_id, "status": status, "kind": kind, "body": body},
                        level="info",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
                except Exception:
                    pass
            return True

        if kind in ("not_yet_verified", "transient"):
            write_vals = {
                "monta_cancel_state": "pending",
                "monta_cancel_requested_at": self.monta_cancel_requested_at or now,
                "monta_cancel_error": reason,
            }
            if self.monta_push_state == "pending":
                write_vals.update({
                    "monta_push_state": "none",
                    "monta_push_next_retry_at": False,
                })
            self.sudo().write(write_vals)

            if Retry is not None:
                Retry.mark_resolved(self, "outbound_push")
                Retry.record_failure(
                    picking=self,
                    operation_type="outbound_cancel",
                    monta_ref=webshop_id,
                    error_message=reason,
                    payload={"webshop_order_id": webshop_id, "had_timeout_push": bool(had_timeout_push)},
                )

            if not from_retry:
                cancelling_so = bool(self.env.context.get("monta_cancelling_sale_order"))
                if self.sale_id and self.sale_id.state == "cancel":
                    note_msg = (
                        f"⏳ Monta Integration: Order is cancelled, but delivery {self.name} waits for cancel in Monta "
                        f"({reason}). Odoo will keep retrying automatically."
                    )
                else:
                    note_msg = (
                        f"⏳ Monta Integration: Delivery {self.name} ({webshop_id}) is waiting for cancel in Monta "
                        f"({reason}). Odoo will keep retrying automatically."
                    )
                # When called from sale.order.action_cancel(), SaleOrder posts the single order note
                self._monta_post_internal_note(note_msg, include_so=not cancelling_so)

            if status in (401, 403) and cfg:
                cfg.notify_alert(
                    subject=f"Monta Cancel Auth Error: {self.name}",
                    body_text=f"Could not cancel {self.name} ({webshop_id}) in Monta: {reason}",
                    target_record=self,
                )

            if Log is not None:
                try:
                    Log.log_event(
                        name=f"Outbound Cancel Waiting [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": webshop_id, "status": status, "kind": kind, "reason": reason},
                        level="error",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
                except Exception:
                    pass
            return False

        # kind == "refused"
        write_vals = {
            "monta_cancel_state": "refused",
            "monta_cancel_requested_at": self.monta_cancel_requested_at or now,
            "monta_cancel_error": reason,
        }
        if self.monta_push_state == "pending":
            write_vals.update({
                "monta_push_state": "none",
                "monta_push_next_retry_at": False,
            })
        self.sudo().write(write_vals)

        if Retry is not None:
            Retry.mark_resolved(self, "outbound_cancel")

        cancelling_so = bool(self.env.context.get("monta_cancelling_sale_order"))
        if self.sale_id and self.sale_id.state == "cancel":
            note_msg = (
                f"⚠️ Monta Integration: Order is cancelled, but delivery {self.name} still goes out — "
                f"Monta refused cancel ({reason})."
            )
        else:
            note_msg = (
                f"❌ Monta Integration: Cancel refused by Monta for delivery {self.name} ({webshop_id}) — "
                f"delivery was NOT cancelled in Odoo. Reason: {reason}"
            )
        # When called from sale.order.action_cancel(), SaleOrder posts the single order note
        self._monta_post_internal_note(note_msg, include_so=not cancelling_so)

        if Log is not None:
            try:
                Log.log_event(
                    name=f"Outbound Cancel Refused [{self.name}]",
                    payload={"picking": self.name, "webshop_order_id": webshop_id, "status": status, "reason": reason, "body": body},
                    level="error",
                    sale_order=self.sale_id,
                    picking=self,
                    category="outbound_cancel",
                )
            except Exception:
                pass

        if cfg:
            cfg.notify_alert(
                subject=f"Monta Cancel Refused: {self.name}",
                body_text=note_msg,
                target_record=self,
            )
        return True

    def _monta_execute_pending_cancel_retry(self, webshop_order_id=None, retry_rec=None):
        """
        Execute one retry of a waiting outbound_cancel in a clean cursor.
        Returns True when resolved (cancelled in Monta/Odoo or final refusal/shipped),
        False when still waiting.
        """
        self.ensure_one()
        from ..services.monta_status_normalizer import MontaStatusNormalizer

        acquired, db_state, db_pushed, db_push_state, _db_cancel_state, db_wid = self._monta_acquire_picking_row_lock()
        if not acquired:
            return False

        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        if db_state == "cancel":
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel")
            return True

        wid = (db_wid or webshop_order_id or self.monta_webshop_order_id or (self.sale_id.name if (db_pushed and self.sale_id) else "") or "").strip()
        if db_state == "done" or (self.monta_status_group in MontaStatusNormalizer.WAREHOUSE_LEFT_GROUPS):
            self._monta_handle_cancel_refused_already_shipped(wid or self.name)
            return True

        if not wid:
            super(StockPicking, self).action_cancel()
            self.sudo().write({"monta_cancel_state": "cancelled", "monta_push_state": "none"})
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel")
            return True

        if not self._monta_try_advisory_xact_lock("monta_push_wid", wid.lower()):
            return False

        had_timeout_push = self._monta_had_timeout_push(db_pushed=db_pushed, db_push_state=db_push_state)
        if not had_timeout_push and retry_rec and retry_rec.payload_json:
            try:
                had_timeout_push = bool(json.loads(retry_rec.payload_json).get("had_timeout_push"))
            except Exception:
                pass

        # Ensure monta_cancel_state='pending' and push is halted even if queued via lock contention
        if self.monta_cancel_state != "pending" or self.monta_push_state == "pending":
            vals = {"monta_cancel_state": "pending", "monta_cancel_requested_at": self.monta_cancel_requested_at or fields.Datetime.now()}
            if self.monta_push_state == "pending":
                vals.update({"monta_push_state": "none", "monta_push_next_retry_at": False})
            self.sudo().write(vals)

        status, body = self._monta_send_cancel_request(wid, note="Delivery Cancelled in Odoo (Retry)")
        return self._monta_apply_cancel_outcome(
            webshop_id=wid,
            status=status,
            body=body,
            had_timeout_push=had_timeout_push,
            from_retry=True,
        )

    def _monta_execute_cancel_verify_after_timeout(self, webshop_order_id=None, retry_rec=None):
        """
        Correction 3: 5 minutes after a 404 on cancelling a timed-out push, check Monta
        once more via GET /order/{wid}. If found and active, DELETE it and write a log note.
        """
        self.ensure_one()
        from ..services.monta_status_normalizer import MontaStatusNormalizer
        from ..services.monta_status_resolver import MontaStatusResolver

        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        Log = self.env["monta.sale.log"].sudo() if "monta.sale.log" in self.env else None
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()

        wid = (webshop_order_id or self.monta_webshop_order_id or "").strip()
        if not wid:
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        path = f"/order/{quote(wid, safe='')}"
        try:
            if self.sale_id:
                get_status, get_body = self.sale_id._monta_request("GET", path)
            else:
                from ..services.monta_client import MontaClient
                get_status, get_body = MontaClient(self.env, company=self.company_id).request(None, "GET", path)
        except Exception as exc:
            get_status, get_body = 0, {"error": str(exc)}

        if get_status == 404:
            self._monta_post_internal_note(
                f"✅ Monta Integration: 5-minute re-check confirmed order {wid} (delivery {self.name}) does not exist in Monta."
            )
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        if not (isinstance(get_status, int) and 200 <= get_status < 300):
            if Retry is not None:
                Retry.record_failure(
                    picking=self,
                    operation_type="outbound_cancel_verify",
                    monta_ref=wid,
                    error_message=f"5-minute post-timeout GET check failed (HTTP {get_status}): {get_body}",
                    payload={"webshop_order_id": wid, "after_timeout_404": True},
                )
            return False

        order_dict = {}
        if isinstance(get_body, dict):
            order_dict = get_body["Order"] if isinstance(get_body.get("Order"), dict) else get_body
        raw_status = (
            MontaStatusResolver._pick(
                order_dict,
                "DeliveryStatusDescription",
                "deliveryStatusDescription",
                "Status",
                "status",
                "CurrentStatus",
                "currentStatus",
            )
            or ""
        )
        raw_low = raw_status.lower()
        is_already_dead = (
            any(MontaStatusResolver._truthy_flag(order_dict.get(k)) for k in ("Deleted", "IsDeleted", "deleted", "isDeleted", "Cancelled", "Canceled", "IsCancelled", "IsCanceled", "cancelled", "canceled"))
            or ("deleted" in raw_low)
            or ("verwijderd" in raw_low)
            or (MontaStatusNormalizer.group_from_text(raw_status) == "cancelled")
        )
        if is_already_dead:
            self._monta_post_internal_note(
                f"✅ Monta Integration: 5-minute re-check confirmed order {wid} (delivery {self.name}) is already cancelled/deleted in Monta."
            )
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        # Found active in Monta after earlier timeout + 404 -> DELETE it now!
        del_status, del_body = self._monta_send_cancel_request(wid, note="Late cancel after push timeout in Odoo")
        kind, reason = self._monta_classify_cancel_response(del_status, del_body)

        if kind in ("accepted", "not_found"):
            self.sudo().write({"monta_cancel_state": "cancelled", "monta_cancel_error": False})
            self._monta_post_internal_note(
                f"✅ Monta Integration: Late order {wid} (delivery {self.name}) appeared in Monta after earlier push timeout — cancelled in Monta automatically ({reason})."
            )
            if Log is not None:
                try:
                    Log.log_event(
                        name=f"Post-Timeout Late Order Cancelled [{self.name}]",
                        payload={"picking": self.name, "webshop_order_id": wid, "status": del_status, "body": del_body},
                        level="info",
                        sale_order=self.sale_id,
                        picking=self,
                        category="outbound_cancel",
                    )
                except Exception:
                    pass
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel_verify")
            return True

        if kind in ("not_yet_verified", "transient"):
            prev_reason = (self.monta_cancel_error or "").strip()
            new_reason = (reason or "").strip()
            self.sudo().write({"monta_cancel_error": reason})
            if (not prev_reason) or (prev_reason != new_reason):
                self._monta_post_internal_note(
                    f"⏳ Monta Integration: Late order {wid} (delivery {self.name}) found in Monta after push timeout; DELETE deferred ({reason}) — will retry automatically."
                )
            if Retry is not None:
                Retry.record_failure(
                    picking=self,
                    operation_type="outbound_cancel_verify",
                    monta_ref=wid,
                    error_message=reason,
                    payload={"webshop_order_id": wid, "after_timeout_404": True},
                )
            return False

        # Refused — parcel already being handled even though Odoo cancelled!
        self.sudo().write({"monta_cancel_state": "refused", "monta_cancel_error": reason})
        msg = (
            f"❌ Monta Integration: Late order {wid} (delivery {self.name}) appeared in Monta after push timeout, "
            f"and Monta refused cancellation ({reason})."
        )
        self._monta_post_internal_note(msg)
        if cfg:
            cfg.notify_alert(
                subject=f"Monta Late Cancel Refused: {self.name}",
                body_text=msg,
                target_record=self,
            )
        if Retry is not None:
            Retry.mark_resolved(self, "outbound_cancel_verify")
        return True

    def _monta_handle_status_cancelled_in_monta(self, ref):
        """Called by status sync when Monta reports an open delivery as Cancelled."""
        self.ensure_one()
        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        if self.monta_cancel_state == "pending" or self._monta_has_open_cancel_retry():
            self.with_context(monta_skip_cancel_api=True).action_cancel()
            write_vals = {"monta_cancel_state": "cancelled", "monta_cancel_error": False}
            if self.monta_push_state == "pending":
                write_vals.update({"monta_push_state": "none", "monta_push_next_retry_at": False})
            self.sudo().write(write_vals)
            if Retry is not None:
                Retry.mark_resolved(self, "outbound_cancel")
                Retry.mark_resolved(self, "outbound_push")
            self._monta_post_internal_note(
                f"✅ Monta Integration: Monta status sync confirmed order {ref} is cancelled — delivery {self.name} cancelled in Odoo."
            )
            return True

        # Open delivery cancelled in Monta without pending cancel in Odoo (e.g. outer rollback or Monta Portal cancel)
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        today_wh = self._monta_today_in_warehouse_tz(cfg=cfg)
        if self.monta_last_stock_alert_date != today_wh:
            self.sudo().write({"monta_last_stock_alert_date": today_wh})
            msg = (
                f"⚠️ Monta Integration: Order {ref} is Cancelled in Monta, but delivery {self.name} is still open in Odoo. "
                f"Please cancel delivery {self.name} in Odoo."
            )
            self._monta_post_internal_note(msg)
            if cfg:
                cfg.notify_alert(
                    subject=f"Cancelled in Monta, Still Open in Odoo: {self.name}",
                    body_text=msg,
                    target_record=self,
                )
        return False

    def _monta_handle_cancel_refused_already_shipped(self, ref):
        """Called when Monta already shipped a delivery that was waiting for cancel."""
        self.ensure_one()
        cfg = self.env["monta.config"].sudo().get_for_company(self.company_id) or self.env["monta.config"].sudo().get_singleton()
        Retry = self.env["monta.confirmation.retry"].sudo() if "monta.confirmation.retry" in self.env else None
        reason = f"Parcel {ref} already shipped in Monta before cancellation completed."
        self.sudo().write({
            "monta_cancel_state": "refused",
            "monta_cancel_error": reason,
        })
        if Retry is not None:
            Retry.mark_resolved(self, "outbound_cancel")
        if self.sale_id and self.sale_id.state == "cancel":
            msg = f"⚠️ Monta Integration: Order is cancelled, but delivery {self.name} still goes out ({reason})"
        else:
            msg = f"❌ Monta Integration: Waiting cancel for {self.name} ({ref}) failed — {reason}"
        self._monta_post_internal_note(msg)
        if cfg:
            cfg.notify_alert(
                subject=f"Monta Cancel Too Late (Shipped): {self.name}",
                body_text=msg,
                target_record=self,
            )
        return True

    def _monta_needs_cancel_after_uncertain_push(self):
        """
        Return True when a delivery may already exist in Monta even though monta_pushed is False:
          - has an open ('pending') outbound_push retry, OR
          - its last push try ended in a timeout, network error, or HTTP 5xx.
        """
        self.ensure_one()
        if "monta.confirmation.retry" in self.env:
            open_push_retry = self.env["monta.confirmation.retry"].sudo().search([
                ("picking_id", "=", self.id),
                ("operation_type", "=", "outbound_push"),
                ("state", "=", "pending"),
            ], limit=1)
            if open_push_retry:
                return True
        if getattr(self, "monta_push_needs_get_check", False):
            return True
        kind = (getattr(self, "monta_push_last_error_kind", "") or "").strip().lower()
        if kind in (
            "timeout_or_network",
            "server_5xx",
            "get_verify_timeout_or_network",
            "get_verify_server_5xx",
        ):
            return True
        return False

    def action_cancel(self):
        """
        Ask Monta BEFORE cancelling in Odoo for any outgoing non-BUN delivery that was
        pushed (monta_pushed=True), is pending push (monta_push_state='pending'), is
        already waiting for cancel (monta_cancel_state='pending'), has an open
        outbound_push retry, or whose last push ended in timeout/network/5xx.
        Never raises on Monta refusals/errors so scheduled jobs, invoices, and multi-picking
        cancels are never interrupted.
        """
        if self.env.context.get("monta_skip_cancel_api"):
            return super(StockPicking, self).action_cancel()

        postcommit_ids = None
        try:
            postcommit_ids = self.env.cr.postcommit.data.get("monta_postcommit_picking_ids")
        except Exception:
            postcommit_ids = None

        direct_cancel = self.browse()
        monta_pickings = self.browse()

        for picking in self:
            if (
                picking.picking_type_code != "outgoing"
                or picking.monta_bun_import
                or (picking.sale_id and picking.sale_id.monta_bun_import)
                or picking.state in ("done", "cancel")
            ):
                direct_cancel |= picking
                continue

            needs_monta = bool(
                picking.monta_pushed
                or picking.monta_push_state == "pending"
                or picking.monta_cancel_state == "pending"
                or picking._monta_needs_cancel_after_uncertain_push()
            )
            if not needs_monta:
                direct_cancel |= picking
                continue

            # Pre-commit cancel (same transaction, e.g. route filter right after action_confirm):
            # no HTTP POST has ever been sent -> dequeue from postcommit and cancel locally with 0 HTTP calls.
            if (
                not picking.monta_pushed
                and picking.monta_push_state == "pending"
                and int(picking.monta_push_attempts or 0) == 0
                and isinstance(postcommit_ids, list)
                and picking.id in postcommit_ids
            ):
                while picking.id in postcommit_ids:
                    postcommit_ids.remove(picking.id)
                picking.sudo().write({
                    "monta_push_state": "none",
                    "monta_push_queued_at": False,
                    "monta_push_next_retry_at": False,
                    "monta_cancel_state": "cancelled",
                })
                direct_cancel |= picking
                continue

            monta_pickings |= picking

        res = True
        if direct_cancel:
            res = super(StockPicking, direct_cancel).action_cancel()

        for picking in monta_pickings:
            try:
                acquired, db_state, db_pushed, db_push_state, db_cancel_state, db_wid, lock_reason = (
                    picking._monta_acquire_picking_cancel_lock(lock_timeout_ms=5000)
                )
                if not acquired:
                    # Correction 1: Lock timeout OR REPEATABLE READ concurrent update ->
                    # do NOT write on picking, queue open outbound_cancel for fresh-cursor cron.
                    picking._monta_queue_cancel_retry_without_picking_write(
                        picking.monta_webshop_order_id, lock_reason or "lock_contention"
                    )
                    continue

                if db_state in ("done", "cancel"):
                    continue

                still_needs_monta = bool(
                    db_pushed
                    or db_push_state == "pending"
                    or db_cancel_state == "pending"
                    or picking._monta_needs_cancel_after_uncertain_push()
                )
                if not still_needs_monta:
                    super(StockPicking, picking).action_cancel()
                    continue

                retry_wid = ""
                if "monta.confirmation.retry" in self.env:
                    r_push = self.env["monta.confirmation.retry"].sudo().search([
                        ("picking_id", "=", picking.id),
                        ("operation_type", "=", "outbound_push"),
                    ], order="id desc", limit=1)
                    if r_push and r_push.monta_ref:
                        retry_wid = r_push.monta_ref

                webshop_id = (
                    db_wid
                    or picking.monta_webshop_order_id
                    or retry_wid
                    or (picking.sale_id.name if (db_pushed and picking.sale_id) else "")
                    or ""
                ).strip()
                if not webshop_id:
                    picking.sudo().write({"monta_push_state": "none", "monta_cancel_state": "cancelled"})
                    super(StockPicking, picking).action_cancel()
                    continue

                if not picking._monta_try_advisory_xact_lock("monta_push_wid", webshop_id.lower()):
                    picking._monta_queue_cancel_retry_without_picking_write(webshop_id, "advisory_lock_busy")
                    continue

                had_timeout_push = picking._monta_had_timeout_push(
                    db_pushed=db_pushed, db_push_state=db_push_state
                )
                status, body = picking._monta_send_cancel_request(
                    webshop_id, note="Delivery Cancelled in Odoo"
                )
                picking._monta_apply_cancel_outcome(
                    webshop_id=webshop_id,
                    status=status,
                    body=body,
                    had_timeout_push=had_timeout_push,
                    from_retry=False,
                )
            except Exception as exc:
                _logger.exception("[Monta Cancel] Unexpected error cancelling delivery %s: %s", picking.name, exc)
                try:
                    picking._monta_queue_cancel_retry_without_picking_write(
                        picking.monta_webshop_order_id, f"exception: {exc}"
                    )
                except Exception:
                    pass

        return res

    def action_send_renewal_to_monta(self, sale_order=None):
        """Deprecated/Legacy method kept for status button compatibility if needed."""
        return self.with_context(monta_create_delivery=True).action_push_to_monta(sale_order=sale_order)

    def action_monta_bun_import_again(self):
        """Monta Admins only: re-import a cancelled BUN/Portal delivery when all related deliveries/order are cancelled."""
        self.ensure_one()
        return self.env["monta.outbound.import.service"].reimport_cancelled_order(
            source_record=self,
        )


class StockMoveMontaLotTrack(models.Model):
    _inherit = "stock.move"

    def _search_picking_for_assignation_domain(self):
        domain = super()._search_picking_for_assignation_domain()
        # Fix 4a: When validate_only_on_monta_shipped is ON, positive outgoing moves must NOT
        # merge into a delivery that is already sent or pending at Monta.
        # Negative / return moves keep Odoo's standard domain so they never create a return picking.
        if (
            self.picking_type_id
            and self.picking_type_id.code == "outgoing"
            and float(getattr(self, "product_uom_qty", 0.0) or 0.0) > 0.0
            and self.location_dest_id
            and self.location_dest_id.usage == "customer"
            and not getattr(self, "to_refund", False)
            and not getattr(self, "origin_returned_move_id", False)
        ):
            cfg = self.env["monta.config"].sudo().get_for_company(self.company_id or self.env.company)
            if cfg and cfg.validate_only_on_monta_shipped:
                domain = list(domain) + [
                    ("monta_pushed", "=", False),
                    ("monta_push_state", "!=", "pending"),
                ]
        return domain

    def _action_assign(self, force_qty=False):
        return super(
            StockMoveMontaLotTrack,
            self.with_context(monta_odoo_auto_assign=True),
        )._action_assign(force_qty=force_qty)


class StockMoveLineMontaLotTrack(models.Model):
    _inherit = "stock.move.line"

    monta_lot_edited_by_person = fields.Boolean(
        string="Lot Edited by Person",
        default=False,
        copy=False,
    )

    @api.model_create_multi
    def create(self, vals_list):
        is_auto = bool(
            self.env.context.get("monta_odoo_auto_assign")
            or self.env.context.get("monta_system_lot_write")
            or self.env.context.get("monta_automated_inbound")
        )
        if not is_auto and not self.env.is_superuser():
            cfg = self.env["monta.config"].sudo().get_singleton()
            if cfg and cfg.inbound_receipt_sync_enable and cfg.inbound_restrict_manual_edit:
                has_override = self.env.user.has_group(
                    "Monta-Odoo-Integration.group_monta_manual_receipt_override"
                )
                if not has_override:
                    Move = self.env["stock.move"].sudo()
                    Picking = self.env["stock.picking"].sudo()
                    for vals in vals_list:
                        move = Move.browse(vals.get("move_id")) if vals.get("move_id") else Move.browse()
                        pick = (
                            move.picking_id
                            if move.exists() and move.picking_id
                            else (Picking.browse(vals.get("picking_id")) if vals.get("picking_id") else Picking.browse())
                        )
                        if pick.exists() and pick.is_monta_managed_receipt and pick.state not in ("done", "cancel"):
                            if not pick.monta_waiting_for_lot:
                                raise UserError(
                                    _(
                                        "Monta/IN receipt '%s' is managed automatically from Monta warehouse receipts. "
                                        "Manual edits require the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                                    )
                                    % pick.name
                                )
                            if (
                                move.exists()
                                and vals.get("product_id")
                                and int(vals["product_id"]) != move.product_id.id
                            ):
                                raise UserError(
                                    _(
                                        "Cannot change product on Monta/IN receipt '%s'. "
                                        "Manual product changes require the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                                    )
                                    % pick.name
                                )

        if not is_auto:
            new_vals_list = []
            for vals in vals_list:
                has_lot = bool(vals.get("lot_id") or (vals.get("lot_name") or "").strip())
                if has_lot and "monta_lot_edited_by_person" not in vals:
                    vals = dict(vals, monta_lot_edited_by_person=True)
                new_vals_list.append(vals)
            vals_list = new_vals_list
        return super().create(vals_list)

    def write(self, vals):
        is_auto = bool(
            self.env.context.get("monta_odoo_auto_assign")
            or self.env.context.get("monta_system_lot_write")
            or self.env.context.get("monta_automated_inbound")
        )
        if not is_auto and not self.env.is_superuser() and "product_id" in vals:
            cfg = self.env["monta.config"].sudo().get_singleton()
            if cfg and cfg.inbound_receipt_sync_enable and cfg.inbound_restrict_manual_edit:
                restricted = self.mapped("picking_id").filtered(
                    lambda p: p.is_monta_managed_receipt and p.state not in ("done", "cancel")
                )
                if restricted and not self.env.user.has_group(
                    "Monta-Odoo-Integration.group_monta_manual_receipt_override"
                ):
                    raise UserError(
                        _(
                            "Cannot change product on Monta/IN receipt '%s'. "
                            "Manual product changes require the 'Monta: Allow Manual Monta/IN Receipt Edit & Validation' group."
                        )
                        % ", ".join(restricted.mapped("name"))
                    )

        changed_lot_lines = self.browse()
        if (
            not is_auto
            and "monta_lot_edited_by_person" not in vals
            and ("lot_id" in vals or "lot_name" in vals)
        ):
            for ml in self:
                lot_changed = False
                if "lot_id" in vals and vals.get("lot_id"):
                    cur_lot_id = ml.lot_id.id if ml.lot_id else False
                    if int(vals["lot_id"]) != cur_lot_id:
                        lot_changed = True
                if "lot_name" in vals and (vals.get("lot_name") or "").strip():
                    cur_lot_name = (ml.lot_name or "").strip()
                    if (vals.get("lot_name") or "").strip() != cur_lot_name:
                        lot_changed = True
                if lot_changed:
                    changed_lot_lines |= ml

        res = super().write(vals)
        if changed_lot_lines:
            super(
                StockMoveLineMontaLotTrack,
                changed_lot_lines.sudo().with_context(monta_system_lot_write=True),
            ).write({"monta_lot_edited_by_person": True})
        return res
