# -*- coding: utf-8 -*-
import hashlib
import json
import logging
from odoo import api, fields, models, _
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


def _monta_post_note_sudo(record, body, subtype_xmlid=None):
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


def _hash_account(base: str, user: str) -> str:
    b = (base or "").strip().lower().rstrip("/")
    u = (user or "").strip().lower()
    return hashlib.sha1(f"{b}|{u}".encode("utf-8")).hexdigest()


class MontaOrderStatus(models.Model):
    _name = "monta.order.status"
    _description = "Monta Order Status snapshot"
    _order = "id desc"

    monta_account_key = fields.Char(string="Monta Account Key", index=True)
    is_current_account = fields.Boolean(
        string="Current Monta Account",
        compute="_compute_is_current_account",
        store=True,
        index=True,
    )

    # ✅ NEW: distinguish normal SO vs subscription renewal invoice
    order_kind = fields.Selection(
        selection=[
            ("sale", "Sale Order"),
            ("renewal", "Subscription Renewal"),
        ],
        string="Kind",
        default="sale",
        required=True,
        index=True,
    )

    sale_order_id = fields.Many2one(
        "sale.order",
        string="Sales Order",
        index=True,
        ondelete="cascade",
        required=True,  # keep required, renewal row will still point to related SO
    )

    # ✅ NEW: link renewal picking (delivery)
    picking_id = fields.Many2one(
        "stock.picking",
        string="Delivery",
        index=True,
        ondelete="set null",
    )

    order_name = fields.Char(string="Order Name", index=True, required=True)
    monta_order_ref = fields.Char(string="Monta Order Ref", index=True)

    status = fields.Char(string="Order Status")
    monta_raw_status = fields.Char(
        string="Monta Raw Status",
        help="The exact status text from Monta's API (DeliveryStatusDescription).",
    )
    status_code = fields.Integer(string="Status Code")

    source = fields.Selection(
        selection=[
            ("orders", "orders"),
            ("shipments", "shipments"),
            ("orderevents", "orderevents"),
            ("events", "events"),
        ],
        string="Source",
        default="orders",
        index=True,
    )

    delivery_message = fields.Char(string="Delivery Message")
    track_trace = fields.Char(string="Track & Trace URL")
    delivery_date = fields.Date(string="Delivery Date")
    last_sync = fields.Datetime(string="Last Sync (UTC)", default=fields.Datetime.now, index=True)

    status_raw = fields.Text(string="Raw Status (JSON)")
    on_monta = fields.Boolean(string="Available on Monta", compute="_compute_on_monta", store=True, index=True)

    _sql_constraints = [
        (
            "monta_order_unique_per_account",
            "unique(order_name, monta_account_key)",
            "Monta order snapshot must be unique per account and order.",
        ),
    ]

    @api.depends("monta_account_key")
    def _compute_is_current_account(self):
        cur = self._current_account_key()
        for r in self:
            r.is_current_account = bool(cur) and (r.monta_account_key == cur)

    @api.depends("monta_order_ref")
    def _compute_on_monta(self):
        for r in self:
            r.on_monta = bool((r.monta_order_ref or "").strip())

    @api.model
    def _has_monta_account_key_column(self) -> bool:
        cache_name = "_monta_has_account_key_col"
        cached = getattr(self.env.registry, cache_name, None)
        if cached is not None:
            return cached

        self.env.cr.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s",
            (self._table, "monta_account_key"),
        )
        has_col = bool(self.env.cr.fetchone())
        setattr(self.env.registry, cache_name, has_col)
        return has_col

    @api.model
    def _current_account_key(self) -> str:
        cfg = self.env["monta.config"].sudo().get_singleton()
        base = (cfg.base_url or "").strip()
        user = (cfg.username or "").strip()
        return _hash_account(base, user) if (base and user) else ""

    @api.model
    def _base_upsert_domain_vals(self, order_name: str):
        account_key = self._current_account_key()
        if not account_key:
            raise ValidationError(_("Monta credentials are not configured."))

        domain = [("order_name", "=", order_name)]
        base_vals = {"order_name": order_name, "last_sync": fields.Datetime.now()}

        if self._has_monta_account_key_column():
            base_vals["monta_account_key"] = account_key
            domain.append(("monta_account_key", "=", account_key))

        return domain, base_vals

    @api.model
    def upsert_for_order(self, so, order_name=None, **vals):
        """Existing behavior: snapshot row for normal sale order."""
        if not so or not so.id:
            raise ValueError("upsert_for_order requires a valid sale.order")

        target_name = order_name or vals.get("order_name") or so.name
        domain, base_vals = self._base_upsert_domain_vals(target_name)

        base_vals.update(
            {
                "sale_order_id": so.id,
                "order_kind": "sale",
                "picking_id": False,
                "last_sync": vals.get("last_sync") or fields.Datetime.now(),
            }
        )

        for k in (
            "status",
            "monta_raw_status",
            "status_code",
            "source",
            "delivery_message",
            "track_trace",
            "delivery_date",
            "status_raw",
            "monta_order_ref",
        ):
            if k in vals and vals[k] is not None:
                base_vals[k] = vals[k]

        rec = self.sudo().search(domain, limit=1)
        if rec:
            rec.write(base_vals)
            return rec

        return self.sudo().create(base_vals)

    @api.model
    def upsert_for_renewal(self, so, picking, webshop_order_id: str, **vals):
        """✅ NEW: snapshot row for subscription renewal picking."""
        if not so or not so.id:
            raise ValueError("upsert_for_renewal requires a valid sale.order")
        if not picking or not picking.id:
            raise ValueError("upsert_for_renewal requires a valid stock.picking")
        if not webshop_order_id:
            raise ValueError("upsert_for_renewal requires webshop_order_id")

        domain, base_vals = self._base_upsert_domain_vals(webshop_order_id)

        base_vals.update(
            {
                "sale_order_id": so.id,
                "picking_id": picking.id,
                "order_kind": "renewal",
                "last_sync": vals.get("last_sync") or fields.Datetime.now(),
            }
        )

        for k in (
            "status",
            "monta_raw_status",
            "status_code",
            "source",
            "delivery_message",
            "track_trace",
            "delivery_date",
            "status_raw",
            "monta_order_ref",
        ):
            if k in vals and vals[k] is not None:
                base_vals[k] = vals[k]

        rec = self.sudo().search(domain, limit=1)
        if rec:
            rec.write(base_vals)
            return rec

        return self.sudo().create(base_vals)

    def action_manual_send_to_monta(self):
        """
        ✅ Updated:
        - If row is renewal (picking_id exists): send renewal picking to Monta.
        - Else: send sale order as before.
        """
        for record in self:
            sale_order = record.sale_order_id
            if not sale_order:
                continue

            try:
                if record.order_kind == "renewal" and record.picking_id:
                    # send renewal picking payload
                    res = record.picking_id.with_context(force_send_to_monta=True).action_send_renewal_to_monta(
                        sale_order=sale_order
                    )
                    if res is True:
                        _monta_post_note_sudo(sale_order, "✅ Renewal delivery sent to Monta manually from Monta Order Status.")
                    elif res == "queued":
                        _monta_post_note_sudo(sale_order, "⏳ Renewal delivery queued to send to Monta after save.")
                    else:
                        _monta_post_note_sudo(sale_order, "❌ Renewal delivery was not sent to Monta (check delivery error/chatter).")
                else:
                    # normal sale order send
                    res = sale_order.with_context(force_send_to_monta=True)._action_send_to_monta()
                    if res is True:
                        _monta_post_note_sudo(sale_order, "✅ Order sent to Monta manually from Monta Order Status.")
                    elif res == "queued":
                        _monta_post_note_sudo(sale_order, "⏳ Order queued to send to Monta after save.")
                    else:
                        _monta_post_note_sudo(sale_order, "❌ Order was not sent to Monta (check delivery error/chatter).")

            except Exception as e:
                _monta_post_note_sudo(sale_order, f"❌ Failed to send to Monta manually: {e}")

        return True

    def action_manual_sync_status(self):
        """Manually query WMS API to sync status for this specific snapshot record."""
        self.ensure_one()
        try:
            from ..services.monta_status_resolver import MontaStatusResolver
            company = (self.sale_order_id and self.sale_order_id.company_id) or self.env.company
            resolver = MontaStatusResolver(self.env, company=company)
            order_ref = self.order_name
            status, meta = resolver.resolve(order_ref)
            if status:
                meta = meta or {}
                raw_status = meta.get("monta_raw_status") or status
                self.write({
                    "status": status,
                    "monta_raw_status": raw_status,
                    "status_code": meta.get("status_code"),
                    "track_trace": meta.get("track_trace"),
                    "delivery_date": meta.get("delivery_date"),
                    "delivery_message": meta.get("delivery_message"),
                    "monta_order_ref": meta.get("monta_order_ref") or order_ref,
                    "last_sync": fields.Datetime.now(),
                })
                # Propagate to linked picking — use raw status for display
                if self.picking_id:
                    self.picking_id.write({
                        "monta_status": raw_status,
                        "monta_status_code": str(meta.get("status_code") or "") or False,
                        "monta_track_trace": meta.get("track_trace"),
                        "monta_delivery_date": meta.get("delivery_date"),
                    })
        except Exception:
            pass
        return True

    @api.model_create_multi
    def create(self, vals_list):
        records = super(MontaOrderStatus, self).create(vals_list)
        for rec in records:
            rec._trigger_picking_recompute()
        return records

    def write(self, vals):
        res = super(MontaOrderStatus, self).write(vals)
        for rec in self:
            rec._trigger_picking_recompute()
        return res

    def _trigger_picking_recompute(self):
        self._trigger_picking_recompute_batch()

    def _trigger_picking_recompute_batch(self):
        for rec in self:
            try:
                pickings = self.env["stock.picking"]
                if rec.picking_id:
                    # Direct link — most accurate
                    pickings = rec.picking_id
                elif rec.sale_order_id and rec.order_name:
                    # Match only pickings whose webshop ID or name exactly matches the snapshot ref
                    pickings = rec.sale_order_id.picking_ids.filtered(
                        lambda p: p.picking_type_code == "outgoing"
                        and (p.monta_webshop_order_id == rec.order_name or p.name == rec.order_name)
                    )
                if pickings and rec.status:
                    # Prefer raw Monta status for display accuracy
                    display_status = rec.monta_raw_status or rec.status
                    vals = {
                        "monta_status": display_status,
                        "monta_status_code": str(rec.status_code) if rec.status_code else False,
                        "monta_track_trace": rec.track_trace,
                        "monta_delivery_date": rec.delivery_date,
                    }
                    pickings.write(vals)
            except Exception:
                pass

