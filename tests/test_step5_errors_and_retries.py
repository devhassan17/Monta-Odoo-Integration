# -*- coding: utf-8 -*-
"""
Step 5 (Issue 6) Comprehensive Verification Suite
==================================================

Tests BOTH:
  1. Simulated local unit tests (`python3 -m unittest tests/test_step5_errors_and_retries.py`)
  2. Real Odoo 18 TransactionCase tests (`odoo-bin --test-enable --test-tags monta_step5`)

Covers all Step 5 requirements and all 7 review corrections:
  - Correction 1: Use Codes first (7 postcode, 9 house number, 16 unknown SKU,
    36 email, 38 city==postcode, 2 origin invalid), then field name, then whole words
    in Message ('state' never matches 'status').
  - Correction 2: ASP.NET dict format {"errors": {"ConsumerDetails.InvoiceAddress.Street":
    ["The Street field is required."]}}.
  - Correction 3: One open ticket per unknown SKU (6 deliveries -> 1 ticket + notes
    with order numbers); address errors stay one ticket per delivery.
  - Correction 4: Pending too long -> ONE shared open ticket "N deliveries wait for Monta"
    updated at most once per hour; solved note when all clear (not auto-closed).
  - Correction 5: Own settings errors (401, 403, Code 2 origin invalid,
    "Blocked: instance URL guard", "Monta not configured") -> ONE internal alert,
    NO ticket per order, cron halts batch.
  - Correction 6: Unfolded "Solved - waiting for customer" stage is not closed ->
    new error appends note AND creates ONE Odoo activity for assigned user (deduped).
  - Correction 7: Team selection shows "Name (Company)" for allowed companies only;
    tickets created with delivery's company.
  - After timeout: GET /order/<id> FIRST before re-POSTing (if exists -> sent with 0
    duplicate POST; if 404 -> POST with same number).
  - When solved ("Send again"): posts internal note on ticket, NEVER auto-closes.
  - No customer email: no partner_id/partner_email/sale_order_id/followers, stage
    template suppressed, customer name & order number only in text.
  - Helpdesk not installed -> fallback internal alert; broken ticket creation ->
    non-blocking savepoint rollback, never stops push or invoice.
  - Personal data audit: ZERO payload/address in picking chatter, order chatter,
    or MontaClient server logs; full payload kept ONLY in monta.sale.log.
  - Switch OFF (default False) and Step 2 switch OFF + Step 5 switch ON.
"""
import copy
import importlib
import logging
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

try:
    import odoo as _real_odoo  # noqa: F401
    HAS_ODOO = hasattr(_real_odoo, "release")
except ImportError:
    HAS_ODOO = False


# ==============================================================================
# Simulated Odoo Runtime (only used when running outside real Odoo)
# ==============================================================================
if not HAS_ODOO:
    from tests import test_step2_no_double_renewals as _s2

    _SimRecordSet = _s2._SimRecordSet
    _SimDB = _s2._SimDB
    _SimCursor = _s2._SimCursor
    _SimRegistry = _s2._SimRegistry

    RealStockPicking = importlib.import_module("monta_pkg.models.stock_picking").StockPicking
    RealConfig = importlib.import_module("monta_pkg.models.monta_config").MontaConfig
    RealRetry = importlib.import_module("monta_pkg.models.monta_confirmation_retry").MontaConfirmationRetry
    MontaClient = importlib.import_module("monta_pkg.services.monta_client").MontaClient

    class _SimMailMail(_SimRecordSet):
        _name = "mail.mail"
        _fields = {"subject": True, "email_to": True, "body_html": True}

    class _SimMailTemplate(_SimRecordSet):
        _name = "mail.template"
        _fields = {"name": True, "email_to": True}

    class _SimFollower(_SimRecordSet):
        _name = "mail.followers"
        _fields = {"res_model": True, "res_id": True, "partner_id": True}

        def unlink(self):
            for rec in self:
                self.env.cr._state.setdefault(self._name, {}).pop(rec.id, None)
            return True

    class _SimActivity(_SimRecordSet):
        _name = "mail.activity"
        _fields = {"res_model": True, "res_id": True, "user_id": True, "summary": True, "note": True}

    class _SimUser(_SimRecordSet):
        _name = "res.users"
        _fields = {"name": True, "login": True, "email": True, "active": True, "share": True, "partner_id": True}

        def _defaults(self):
            return {"active": True, "share": False}

        def has_group(self, xmlid):
            return not bool(self.share)

    class _SimHelpdeskStage(_SimRecordSet):
        _name = "helpdesk.stage"
        _fields = {"name": True, "sequence": True, "fold": True, "template_id": True, "team_ids": True}

        def _defaults(self):
            return {"sequence": 1, "fold": False, "template_id": False, "team_ids": []}

        @property
        def template_id(self):
            tid = self._raw().get("template_id")
            return self.env["mail.template"].browse(tid) if tid else self.env["mail.template"].browse()

    class _SimHelpdeskTeam(_SimRecordSet):
        _name = "helpdesk.team"
        _fields = {"name": True, "company_id": True, "stage_ids": True}

        def _defaults(self):
            return {"company_id": False, "stage_ids": []}

        @property
        def company_id(self):
            cid = self._raw().get("company_id")
            return self.env["res.company"].browse(cid) if cid else self.env["res.company"].browse()

        @property
        def stage_ids(self):
            return self.env["helpdesk.stage"].browse(self._raw().get("stage_ids") or [])

    class _SimHelpdeskTicket(_SimRecordSet):
        _name = "helpdesk.ticket"
        _fields = {
            "name": True,
            "ticket_ref": True,
            "team_id": True,
            "stage_id": True,
            "company_id": True,
            "user_id": True,
            "partner_id": True,
            "partner_email": True,
            "partner_name": True,
            "partner_phone": True,
            "email_cc": True,
            "description": True,
            "message_follower_ids": True,
        }

        def _defaults(self):
            return {
                "ticket_ref": False,
                "team_id": False,
                "stage_id": False,
                "company_id": False,
                "user_id": False,
                "partner_id": False,
                "partner_email": False,
                "partner_name": False,
                "partner_phone": False,
                "email_cc": False,
                "description": "",
            }

        @property
        def stage_id(self):
            sid = self._raw().get("stage_id")
            return self.env["helpdesk.stage"].browse(sid) if sid else self.env["helpdesk.stage"].browse()

        @property
        def team_id(self):
            tid = self._raw().get("team_id")
            return self.env["helpdesk.team"].browse(tid) if tid else self.env["helpdesk.team"].browse()

        @property
        def company_id(self):
            cid = self._raw().get("company_id")
            return self.env["res.company"].browse(cid) if cid else self.env["res.company"].browse()

        @property
        def user_id(self):
            uid = self._raw().get("user_id")
            return self.env["res.users"].browse(uid) if uid else self.env["res.users"].browse()

        @property
        def partner_id(self):
            pid = self._raw().get("partner_id")
            return self.env["res.partner"].browse(pid) if pid else self.env["res.partner"].browse()

        @property
        def message_follower_ids(self):
            return self.env["mail.followers"].search([("res_model", "=", "helpdesk.ticket"), ("res_id", "=", self.id)])

        def with_company(self, company):
            return self

        def create(self, vals):
            # Simulate real Odoo Helpdesk behaviour:
            # - If tracking_disable is NOT set and first stage has template_id AND partner_email is set -> sends mail.mail!
            # - If mail_create_nosubscribe is NOT set and partner_id is set -> adds follower!
            rec = super().create(vals)
            ctx = self.env.context or {}
            if not ctx.get("mail_create_nosubscribe") and rec._raw().get("partner_id"):
                self.env["mail.followers"].create({
                    "res_model": "helpdesk.ticket",
                    "res_id": rec.id,
                    "partner_id": rec._raw()["partner_id"],
                })
            # Even simulate a rogue hook that adds an unwanted follower on create to verify post-create cleanup!
            if self.env.registry.simulate_rogue_follower:
                self.env["mail.followers"].create({
                    "res_model": "helpdesk.ticket",
                    "res_id": rec.id,
                    "partner_id": self.env.registry.simulate_rogue_follower,
                })
            stage = rec.stage_id
            if not ctx.get("tracking_disable") and not ctx.get("mail_notrack") and stage and stage.template_id:
                email_target = rec._raw().get("partner_email") or (rec.partner_id.email if rec.partner_id else False)
                if email_target:
                    self.env["mail.mail"].create({
                        "subject": f"Template {stage.template_id.name}",
                        "email_to": email_target,
                        "body_html": "Auto reply to customer",
                    })
            return rec

        def message_post(self, body="", **kwargs):
            self.ensure_one()
            raw = self._raw()
            raw.setdefault("_messages_meta", []).append({"body": body, "kwargs": dict(kwargs)})
            raw.setdefault("_messages", []).append(str(body))
            if kwargs.get("subtype_xmlid") != "mail.mt_note" and (self.partner_id or self.partner_email):
                self.env["mail.mail"].create({
                    "subject": f"Re: {self.name}",
                    "email_to": self.partner_email or self.partner_id.email,
                    "body_html": str(body),
                })
            return True

        def activity_schedule(self, act_type, user_id=None, summary="", note="", **kwargs):
            self.ensure_one()
            return self.env["mail.activity"].create({
                "res_model": "helpdesk.ticket",
                "res_id": self.id,
                "user_id": user_id,
                "summary": summary,
                "note": note,
            })

    class _Step5Config(_s2._SimConfig):
        _fields = dict(_s2._SimConfig._fields, **{
            "enable_error_classification_and_tickets": True,
            "support_ticket_team_ref": True,
            "support_ticket_helpdesk_available": True,
            "support_ticket_stage_template_warning": True,
            "pending_ticket_after_hours": True,
            "pending_ticket_id": True,
            "pending_ticket_ref": True,
            "pending_ticket_last_updated_at": True,
            "last_auth_alert_at": True,
            "last_auth_alert_kind": True,
            "allowed_company_ids": True,
            "alert_user_ids": True,
            "alert_emails": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "enable_error_classification_and_tickets": False,
                "support_ticket_team_ref": False,
                "pending_ticket_after_hours": 4,
                "pending_ticket_id": 0,
                "pending_ticket_ref": False,
                "pending_ticket_last_updated_at": False,
                "last_auth_alert_at": False,
                "last_auth_alert_kind": False,
                "allowed_company_ids": [],
                "alert_user_ids": [],
                "alert_emails": "",
            })
            return d

        @property
        def allowed_company_ids(self):
            return self.env["res.company"].browse(self._raw().get("allowed_company_ids") or [])

        @property
        def alert_user_ids(self):
            return self.env["res.users"].browse(self._raw().get("alert_user_ids") or [])

        _selection_helpdesk_teams = RealConfig._selection_helpdesk_teams
        _get_helpdesk_team_first_stage = RealConfig._get_helpdesk_team_first_stage
        _resolve_support_ticket_team = RealConfig._resolve_support_ticket_team
        _compute_support_ticket_team_warnings = RealConfig._compute_support_ticket_team_warnings
        notify_settings_alert = RealConfig.notify_settings_alert
        clear_settings_alert = RealConfig.clear_settings_alert
        _monta_internal_alert_users = RealConfig._monta_internal_alert_users

        def notify_alert(self, subject, body_text, target_record=None):
            self.env.registry.alerts.append({
                "subject": subject,
                "body_text": body_text,
                "target": target_record.name if target_record else None,
            })
            return True

    class _Step5Picking(_s2._SimStockPicking):
        _fields = dict(_s2._SimStockPicking._fields, **{
            "monta_push_first_failed_at": True,
            "monta_push_needs_get_check": True,
            "monta_ticket_id": True,
            "monta_ticket_ref": True,
            "monta_ticket_kind": True,
            "monta_ticket_sku": True,
            "monta_ticket_last_reason": True,
        })

        def _defaults(self):
            d = super()._defaults()
            d.update({
                "monta_push_first_failed_at": False,
                "monta_push_needs_get_check": False,
                "monta_ticket_id": 0,
                "monta_ticket_ref": False,
                "monta_ticket_kind": False,
                "monta_ticket_sku": False,
                "monta_ticket_last_reason": False,
            })
            return d

        _monta_parse_error_items = RealStockPicking._monta_parse_error_items
        _monta_format_sanitized_error = RealStockPicking._monta_format_sanitized_error
        _monta_extract_unknown_sku = RealStockPicking._monta_extract_unknown_sku
        _monta_classify_push_error = RealStockPicking._monta_classify_push_error
        _monta_ticket_is_open = RealStockPicking._monta_ticket_is_open
        _monta_schedule_ticket_followup_activity = RealStockPicking._monta_schedule_ticket_followup_activity
        _monta_post_ticket_internal_note = RealStockPicking._monta_post_ticket_internal_note
        _monta_create_raw_helpdesk_ticket = RealStockPicking._monta_create_raw_helpdesk_ticket
        _monta_ticket_display_ref = RealStockPicking._monta_ticket_display_ref
        _monta_find_open_sku_ticket = RealStockPicking._monta_find_open_sku_ticket
        _monta_create_support_ticket = RealStockPicking._monta_create_support_ticket
        _monta_write_ticket_fields = RealStockPicking._monta_write_ticket_fields
        _monta_notify_ticket_resolved = RealStockPicking._monta_notify_ticket_resolved
        _monta_check_pending_too_long_ticket = RealStockPicking._monta_check_pending_too_long_ticket
        _monta_check_existing_before_retry_post = RealStockPicking._monta_check_existing_before_retry_post
        action_open_monta_ticket = RealStockPicking.action_open_monta_ticket

    class _Step5Partner(_s2._SimPartner):
        _fields = dict(_s2._SimPartner._fields, **{
            "street": True,
            "zip": True,
            "city": True,
            "email": True,
            "phone": True,
        })

        def _defaults(self):
            return {
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "email": "customer@example.com",
                "phone": "0612345678",
            }

    class _Step5SaleOrder(_s2._SimSaleOrder):
        def _prepare_monta_order_payload(self):
            p = self.partner_id
            lines = []
            for ln in self.order_line:
                sku = ln.product_id.default_code
                lines.append({"Sku": sku, "OrderedQuantity": int(ln.product_uom_qty or 1), "Description": sku})
            return {
                "WebshopOrderId": self.name,
                "Reference": self.name,
                "ConsumerDetails": {
                    "DeliveryAddress": {
                        "FirstName": p.name,
                        "Street": p.street,
                        "HouseNumber": "12",
                        "PostalCode": p.zip,
                        "City": p.city,
                        "EmailAddress": p.email,
                        "PhoneNumber": p.phone,
                    },
                    "InvoiceAddress": {
                        "FirstName": p.name,
                        "Street": p.street,
                        "HouseNumber": "12",
                        "PostalCode": p.zip,
                        "City": p.city,
                        "EmailAddress": p.email,
                        "PhoneNumber": p.phone,
                    },
                },
                "Lines": lines,
                "Invoice": {"WebshopFactuurID": 1, "AmountInclTax": 25.0, "TotalTax": 2.0, "Currency": "EUR"},
            }

        def _create_monta_log(self, payload, level="info", tag="Monta API", console_summary=None):
            self.env["monta.sale.log"].log_event(
                name=f"{tag} {self.name} - {level}",
                payload=payload,
                level=level,
                sale_order=self,
                category="monta_api",
            )

    class _Step5Env(_s2._SimEnv):
        def __init__(self, db, registry, cursor=None, context=None):
            super().__init__(db, registry, cursor=cursor, context=context)
            self._models["monta.config"] = _Step5Config(self)
            self._models["stock.picking"] = _Step5Picking(self)
            self._models["res.partner"] = _Step5Partner(self)
            self._models["sale.order"] = _Step5SaleOrder(self)
            self._models["res.users"] = _SimUser(self)
            self._models["mail.mail"] = _SimMailMail(self)
            self._models["mail.template"] = _SimMailTemplate(self)
            self._models["mail.followers"] = _SimFollower(self)
            self._models["mail.activity"] = _SimActivity(self)
            if getattr(registry, "helpdesk_installed", True):
                self._models["helpdesk.team"] = _SimHelpdeskTeam(self)
                self._models["helpdesk.stage"] = _SimHelpdeskStage(self)
                self._models["helpdesk.ticket"] = _SimHelpdeskTicket(self)

    class _Step5Cursor(_SimCursor):
        def _make_env(self, ctx=None):
            return _Step5Env(self._db, self._registry, cursor=self, context=ctx or {})

    class _Step5Registry(_SimRegistry):
        def __init__(self, db, helpdesk_installed=True):
            super().__init__(db)
            self.helpdesk_installed = helpdesk_installed
            self.alerts = []
            self.simulate_rogue_follower = False

        def cursor(self):
            return _Step5Cursor(self._db, self)

    _orig_wc5 = _SimRecordSet.with_context

    def _step5_with_context(self, *args, **kwargs):
        if isinstance(self.env, _Step5Env):
            ctx = dict(self.env.context)
            if args and isinstance(args[0], dict):
                ctx.update(args[0])
            ctx.update(kwargs)
            new_env = _Step5Env(self.env._db, self.env.registry, cursor=self.env.cr, context=ctx)
            return self.__class__(new_env, list(self._ids))
        return _orig_wc5(self, *args, **kwargs)

    class TestStep5ErrorsAndRetriesUnit(unittest.TestCase):
        """Local simulated tests covering every Step 5 requirement & all 7 corrections."""

        def setUp(self):
            self._p_wc = patch.object(_SimRecordSet, "with_context", _step5_with_context)
            self._p_wc.start()
            self.addCleanup(self._p_wc.stop)
            self._init_env(helpdesk_installed=True)

        def _init_env(self, helpdesk_installed=True):
            self.db = _SimDB()
            self.reg = _Step5Registry(self.db, helpdesk_installed=helpdesk_installed)
            self.cr = self.reg.cursor()
            self.env = _Step5Env(self.db, self.reg, cursor=self.cr)

            self.comp_nl = self.env["res.company"].create({"name": "Moyee NL"})
            self.comp_de = self.env["res.company"].create({"name": "Moyee DE"})
            self.comp_other = self.env["res.company"].create({"name": "Other Co"})
            self.uom = self.env["uom.uom"].create({"name": "Units"})
            self.coffee = self.env["product.product"].create({
                "name": "Moyee Espresso 1kg",
                "default_code": "ESP-1KG",
                "type": "consu",
                "uom_id": self.uom.id,
            })
            self.bad_sku_prod = self.env["product.product"].create({
                "name": "Broken SKU Coffee",
                "default_code": "BAD-SKU-999",
                "type": "consu",
                "uom_id": self.uom.id,
            })
            self.src_loc = self.env["stock.location"].create({"name": "Monta/Stock", "usage": "internal"})
            self.dst_loc = self.env["stock.location"].create({"name": "Customers", "usage": "customer"})
            self.out_type = self.env["stock.picking.type"].create({
                "code": "outgoing",
                "company_id": self.comp_nl.id,
                "default_location_src_id": self.src_loc.id,
                "default_location_dest_id": self.dst_loc.id,
            })
            self.wh = self.env["stock.warehouse"].create({
                "name": "Monta WH",
                "company_id": self.comp_nl.id,
                "out_type_id": self.out_type.id,
                "lot_stock_id": self.src_loc.id,
            })

            self.agent_user = self.env["res.users"].create({
                "name": "Support Agent",
                "login": "support_agent",
                "email": "agent@moyeecoffee.com",
                "active": True,
                "share": False,
            })

            self.team_nl = None
            self.team_de = None
            self.team_other = None
            self.stage_new = None
            self.stage_solved_unfolded = None
            self.stage_closed_folded = None

            if helpdesk_installed:
                self.stage_tmpl = self.env["mail.template"].create({
                    "name": "Helpdesk: Ticket Received",
                    "email_to": "{{ object.partner_email }}",
                })
                self.stage_new = self.env["helpdesk.stage"].create({
                    "name": "New",
                    "sequence": 1,
                    "fold": False,
                    "template_id": self.stage_tmpl.id,
                })
                self.stage_solved_unfolded = self.env["helpdesk.stage"].create({
                    "name": "Solved - waiting for customer",
                    "sequence": 2,
                    "fold": False,
                })
                self.stage_closed_folded = self.env["helpdesk.stage"].create({
                    "name": "Closed",
                    "sequence": 3,
                    "fold": True,
                })
                self.team_nl = self.env["helpdesk.team"].create({
                    "name": "Customer Care",
                    "company_id": self.comp_nl.id,
                    "stage_ids": [self.stage_new.id, self.stage_solved_unfolded.id, self.stage_closed_folded.id],
                })
                self.team_de = self.env["helpdesk.team"].create({
                    "name": "Customer Care",
                    "company_id": self.comp_de.id,
                    "stage_ids": [self.stage_new.id, self.stage_solved_unfolded.id, self.stage_closed_folded.id],
                })
                self.team_other = self.env["helpdesk.team"].create({
                    "name": "Customer Care",
                    "company_id": self.comp_other.id,
                    "stage_ids": [self.stage_new.id],
                })

            self.cfg = self.env["monta.config"].create({
                "enabled": True,
                "use_fixed_renewal_order_id": True,
                "enable_error_classification_and_tickets": True,
                "support_ticket_team_ref": str(self.team_nl.id) if self.team_nl else False,
                "pending_ticket_after_hours": 4,
                "allowed_company_ids": [self.comp_nl.id, self.comp_de.id],
                "alert_user_ids": [self.agent_user.id],
            })

        def _make_order_and_picking(self, name="SO001", company=None, product=None, partner_name="Jan Jansen", partner_email="jan@customer.nl", wid=None):
            company = company or self.comp_nl
            product = product or self.coffee
            partner = self.env["res.partner"].create({
                "name": partner_name,
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "email": partner_email,
                "phone": "0612345678",
            })
            so = self.env["sale.order"].create({
                "name": name,
                "state": "sale",
                "company_id": company.id,
                "partner_id": partner.id,
                "warehouse_id": self.wh.id,
                "is_subscription": False,
            })
            self.env["sale.order.line"].create({
                "order_id": so.id,
                "product_id": product.id,
                "product_uom_qty": 1.0,
                "product_uom": self.uom.id,
            })
            p = self.env["stock.picking"].create({
                "sale_id": so.id,
                "partner_id": partner.id,
                "company_id": company.id,
                "picking_type_id": self.out_type.id,
                "picking_type_code": "outgoing",
                "origin": name,
                "state": "assigned",
                "monta_webshop_order_id": wid or name,
            })
            self.env["stock.move"].create({
                "picking_id": p.id,
                "product_id": product.id,
                "product_uom_qty": 1.0,
            })
            return so, p

        # ------------------------------------------------------------------
        # 1. Correction 1: Codes first (7, 9, 16, 36, 38, 2) + whole words
        # ------------------------------------------------------------------
        def test_01_correction1_codes_first_and_whole_word_state_vs_status(self):
            so, p = self._make_order_and_picking("SO-C1")

            cases = [
                (7, "Invalid postal code", "permanent", "push_postcode"),
                (9, "Invalid house number", "permanent", "push_street"),
                (16, "SKU 'ESP-1KG' not found", "permanent", "push_sku"),
                (36, "Email address is invalid", "permanent", "push_email"),
                (38, "City and postal code are equal", "permanent", "push_postcode"),
                (2, "Origin is invalid", "settings", "settings_origin"),
            ]
            for code, msg, expected_cat, expected_kind in cases:
                with self.subTest(code=code):
                    info = p._monta_classify_push_error(
                        400, {"OrderInvalidReasons": [{"Code": code, "Message": msg}]}
                    )
                    self.assertEqual(info["category"], expected_cat)
                    self.assertEqual(info["kind"], expected_kind)

            # Code takes precedence over misleading words in Message
            info_code_wins = p._monta_classify_push_error(
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Something about SKU and street"}]}
            )
            self.assertEqual(info_code_wins["kind"], "push_postcode")

            # Whole-word check: "status" MUST NOT match "state"
            info_status = p._monta_classify_push_error(
                400, {"OrderInvalidReasons": [{"Code": 99, "Message": "Order status is invalid for shipping"}]}
            )
            self.assertEqual(info_status["category"], "permanent")
            self.assertEqual(info_status["kind"], "push_unknown_refusal")

            # Whole-word "state" DOES match push_state
            info_state = p._monta_classify_push_error(
                400, {"OrderInvalidReasons": [{"Code": 99, "Message": "State is required for US orders"}]}
            )
            self.assertEqual(info_state["kind"], "push_state")

            # Permanent refusal stops at once: 0 retries, 1 ticket
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Postal code is invalid"}]}
            )
            ok = p.with_context(monta_push_now=True).action_push_to_monta()
            self.assertFalse(ok)
            self.assertEqual(p.monta_push_state, "error")
            self.assertEqual(len(self.env["monta.confirmation.retry"].search([])), 0, "Permanent error must NOT create retry")
            tickets = self.env["helpdesk.ticket"].search([])
            self.assertEqual(len(tickets), 1)
            self.assertEqual(p.monta_ticket_id, tickets[0].id)

            # Unknown 4xx also stops at once + creates 1 ticket
            _so2, p2 = self._make_order_and_picking("SO-UNK")
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 999, "Message": "Order status rejected by carrier rule"}]}
            )
            p2.with_context(monta_push_now=True).action_push_to_monta()
            self.assertEqual(p2.monta_push_state, "error")
            self.assertEqual(len(self.env["monta.confirmation.retry"].search([])), 0)
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 2)
            self.assertEqual(p2.monta_ticket_kind, "push_unknown_refusal")

        # ------------------------------------------------------------------
        # 2. Correction 2: ASP.NET dict format {"errors": {field: [msgs]}}
        # ------------------------------------------------------------------
        def test_02_correction2_second_error_format_dict_errors(self):
            _so, p = self._make_order_and_picking("SO-C2")
            aspnet_body = {
                "errors": {
                    "ConsumerDetails.InvoiceAddress.Street": ["The Street field is required."]
                }
            }
            self.reg.http_handler = lambda m, path, pl: (400, aspnet_body)
            ok = p.with_context(monta_push_now=True).action_push_to_monta()
            self.assertFalse(ok)
            self.assertEqual(p.monta_push_state, "error")
            self.assertEqual(p.monta_ticket_kind, "push_street")
            self.assertIn("ConsumerDetails.InvoiceAddress.Street", p.monta_push_error)
            self.assertIn("The Street field is required.", p.monta_push_error)
            self.assertEqual(len(self.env["monta.confirmation.retry"].search([])), 0)
            tickets = self.env["helpdesk.ticket"].search([])
            self.assertEqual(len(tickets), 1)
            self.assertIn("The Street field is required.", tickets[0].description)

        # ------------------------------------------------------------------
        # 3. Correction 3: ONE ticket per unknown SKU; address = 1 per delivery
        # ------------------------------------------------------------------
        def test_03_correction3_one_ticket_per_unknown_sku_and_address_per_delivery(self):
            self.reg.http_handler = lambda m, path, pl: (
                400,
                {"OrderInvalidReasons": [{"Code": 16, "Message": "Product with SKU 'BAD-SKU-999' not found"}]},
            )
            pickings = []
            for i in range(1, 7):
                _so, p = self._make_order_and_picking(f"SO-SKU-{i}", product=self.bad_sku_prod)
                p.with_context(monta_push_now=True).action_push_to_monta()
                pickings.append(p)

            tickets = self.env["helpdesk.ticket"].search([])
            self.assertEqual(len(tickets), 1, "6 deliveries with same unknown SKU must share ONE open ticket")
            shared_ticket = tickets[0]
            self.assertIn("BAD-SKU-999", shared_ticket.name)
            for p in pickings:
                self.assertEqual(p.monta_ticket_id, shared_ticket.id)
                self.assertEqual(p.monta_ticket_sku, "BAD-SKU-999")

            # Ticket received internal notes with order numbers SO-SKU-2 .. SO-SKU-6
            notes = shared_ticket._raw().get("_messages", [])
            self.assertEqual(len(notes), 5)
            for i in range(2, 7):
                self.assertTrue(any(f"SO-SKU-{i}" in n for n in notes), f"Order SO-SKU-{i} missing from SKU ticket notes")

            # Address errors stay ONE ticket per delivery (2 deliveries -> 2 new tickets)
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            _so_a, pa = self._make_order_and_picking("SO-ADDR-1")
            _so_b, pb = self._make_order_and_picking("SO-ADDR-2")
            pa.with_context(monta_push_now=True).action_push_to_monta()
            pb.with_context(monta_push_now=True).action_push_to_monta()
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 3)
            self.assertNotEqual(pa.monta_ticket_id, pb.monta_ticket_id)

        # ------------------------------------------------------------------
        # 4. Correction 4: Pending too long -> ONE ticket for all, max 1 update/hour
        # ------------------------------------------------------------------
        def test_04_correction4_pending_too_long_one_ticket_for_all_max_hourly(self):
            now = datetime(2026, 12, 31, 14, 0, 0)
            five_hours_ago = now - timedelta(hours=5)

            ps = []
            for i in range(1, 4):
                _so, p = self._make_order_and_picking(f"SO-WAIT-{i}")
                p.write({
                    "monta_push_state": "pending",
                    "monta_push_queued_at": five_hours_ago,
                    "monta_push_first_failed_at": five_hours_ago,
                    "monta_push_attempts": 5,
                    "monta_push_last_error_kind": "post_5xx",
                    "monta_push_error": "HTTP 503: Service Unavailable",
                })
                ps.append(p)

            # 1st check -> creates ONE ticket "3 deliveries wait for Monta"
            tid = self.env["stock.picking"]._monta_check_pending_too_long_ticket(now=now)
            tickets = self.env["helpdesk.ticket"].search([])
            self.assertEqual(len(tickets), 1, "Must create ONE shared ticket, not 3")
            t = tickets[0]
            self.assertEqual(tid, t.id)
            self.assertEqual(t.name, "3 deliveries wait for Monta")
            for i in range(1, 4):
                self.assertIn(f"SO-WAIT-{i}", t.description)

            # Assign agent to verify Correction 6 on hourly update too
            t.write({"user_id": self.agent_user.id})

            # 30 minutes later -> NO update, NO note
            self.env["stock.picking"]._monta_check_pending_too_long_ticket(now=now + timedelta(minutes=30))
            self.assertEqual(len(t._raw().get("_messages", [])), 0, "Must NOT update more than once per hour")

            # 65 minutes later -> updates SAME ticket (still 1 ticket total) with 1 note + 1 activity
            self.env["stock.picking"]._monta_check_pending_too_long_ticket(now=now + timedelta(minutes=65))
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 1)
            self.assertEqual(len(t._raw().get("_messages", [])), 1)
            self.assertEqual(len(self.env["mail.activity"].search([("res_id", "=", t.id)])), 1)

            # All 3 clear -> posts solved note on shared ticket without closing it
            for p in ps:
                p.write({"monta_pushed": True, "monta_push_state": "sent"})
            self.env["stock.picking"]._monta_check_pending_too_long_ticket(now=now + timedelta(minutes=130))
            self.assertEqual(len(t._raw().get("_messages", [])), 2)
            self.assertIn("sent to Monta", t._raw().get("_messages", [])[-1])
            self.assertFalse(t.stage_id.fold, "Shared ticket must NOT be auto-closed")

        def test_04b_cron_pending_check_runs_in_fresh_cursor_no_false_ticket_after_send(self):
            # REPEATABLE READ regression test: a delivery waiting >4h that succeeds
            # inside _cron_monta_process_pending_pushes (new cursor) MUST NOT trigger
            # a false "1 delivery waits for Monta" ticket from the cron's stale snapshot.
            five_hours_ago = sys.modules["odoo.fields"].Datetime.now() - timedelta(hours=5)
            due_past = sys.modules["odoo.fields"].Datetime.now() - timedelta(minutes=5)
            _so, p = self._make_order_and_picking("SO-RR-SENT")
            p.write({
                "monta_push_state": "pending",
                "monta_push_queued_at": five_hours_ago,
                "monta_push_first_failed_at": five_hours_ago,
                "monta_push_next_retry_at": due_past,
                "monta_push_attempts": 5,
                "monta_push_last_error_kind": "post_5xx",
                "monta_push_error": "HTTP 503",
            })
            self.cr.commit()
            self.cr._state = self.db.snapshot()

            # Monta is back up: the pending push succeeds in step 2's new cursor
            self.reg.http_handler = lambda m, path, pl: (200, {"OrderId": 7777, "WebshopOrderId": "SO-RR-SENT"})
            processed = self.env["stock.picking"]._cron_monta_process_pending_pushes()
            self.assertEqual(processed, 1)

            # Inspect committed DB via a fresh cursor: picking is sent, 0 false tickets!
            with self.reg.cursor() as verify_cr:
                verify_env = _Step5Env(self.db, self.reg, cursor=verify_cr)
                p_fresh = verify_env["stock.picking"].browse(p.id)
                self.assertTrue(p_fresh.monta_pushed)
                self.assertEqual(p_fresh.monta_push_state, "sent")
                self.assertEqual(
                    len(verify_env["helpdesk.ticket"].search([])),
                    0,
                    "Must NOT create a pending-too-long ticket for a delivery that was just sent",
                )

        # ------------------------------------------------------------------
        # 5. Correction 5: Own settings (401, 403, Code 2, URL guard, not configured)
        # ------------------------------------------------------------------
        def test_05_correction5_own_settings_one_alert_no_ticket_and_cron_halts(self):
            settings_cases = [
                ("http_401", 401, {"Message": "Unauthorized"}),
                ("http_403", 403, {"Message": "Forbidden"}),
                ("code_2_origin", 400, {"OrderInvalidReasons": [{"Code": 2, "Message": "Origin is invalid"}]}),
                ("url_guard", 0, {"note": "Blocked: instance URL guard"}),
                ("not_configured", 0, {"error": "Monta not configured or company not allowed (Moyee NL)."}),
            ]
            for label, code, body in settings_cases:
                with self.subTest(case=label):
                    self._init_env(helpdesk_installed=True)
                    self.reg.http_handler = lambda m, path, pl, _c=code, _b=body: (_c, _b)

                    # Push 3 different orders hitting the same settings error
                    for i in range(1, 4):
                        _so, p = self._make_order_and_picking(f"SO-SET-{i}")
                        p.with_context(monta_push_now=True).action_push_to_monta()

                    # ZERO tickets, ZERO retries, ONE deduplicated internal alert!
                    self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 0, f"{label} must create 0 tickets")
                    self.assertEqual(len(self.env["monta.confirmation.retry"].search([])), 0)
                    self.assertEqual(len(self.reg.alerts), 1, f"{label} must send ONE internal alert for all 3 orders")

                    # Excluded from "pending too long" shared ticket!
                    old_dt = sys.modules["odoo.fields"].Datetime.now() - timedelta(hours=6)
                    for p in self.env["stock.picking"].search([]):
                        p.write({"monta_push_first_failed_at": old_dt, "monta_push_attempts": 7})
                    self.env["stock.picking"]._monta_check_pending_too_long_ticket()
                    self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 0)

            # Recovery cron halts batch immediately on 401 (does not fire 3 calls)
            self._init_env(helpdesk_installed=True)
            calls = []
            def handler_401(m, path, pl):
                calls.append((m, path))
                return 401, {"Message": "Invalid credentials"}
            self.reg.http_handler = handler_401
            due_past = sys.modules["odoo.fields"].Datetime.now() - timedelta(minutes=10)
            for i in range(1, 4):
                _so, p = self._make_order_and_picking(f"SO-HALT-{i}")
                p.write({
                    "monta_push_state": "pending",
                    "monta_push_queued_at": due_past,
                    "monta_push_next_retry_at": due_past,
                })
            self.cr.commit()
            self.cr._state = self.db.snapshot()
            self.env["stock.picking"]._cron_monta_process_pending_pushes()
            self.assertEqual(len(calls), 1, "Cron must halt batch on first 401/settings error")

        # ------------------------------------------------------------------
        # 6. Correction 6: "Solved - waiting for customer" (unfolded) -> activity
        # ------------------------------------------------------------------
        def test_06_correction6_unfolded_solved_stage_creates_single_activity_and_closed_creates_new(self):
            _so, p = self._make_order_and_picking("SO-C6")
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            p.with_context(monta_push_now=True).action_push_to_monta()
            t1 = self.env["helpdesk.ticket"].browse(p.monta_ticket_id)
            self.assertTrue(t1.exists())

            # Support moves ticket to unfolded "Solved - waiting for customer" and assigns agent
            t1.write({"stage_id": self.stage_solved_unfolded.id, "user_id": self.agent_user.id})

            # Delivery fails with a NEW error (Code 9 house number) -> note on SAME ticket + 1 activity!
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 9, "Message": "Invalid HouseNumber"}]}
            )
            p.with_context(monta_push_now=True).action_push_to_monta()
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 1, "Still ONE ticket while stage is not folded")
            self.assertEqual(len(t1._raw().get("_messages", [])), 1)
            acts = self.env["mail.activity"].search([("res_model", "=", "helpdesk.ticket"), ("res_id", "=", t1.id)])
            self.assertEqual(len(acts), 1, "Must create ONE Odoo activity for assigned user")
            self.assertEqual(acts[0].user_id, self.agent_user.id)

            # A third distinct error while that activity is still open -> note added, NO 2nd activity!
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 36, "Message": "Invalid EmailAddress"}]}
            )
            p.with_context(monta_push_now=True).action_push_to_monta()
            self.assertEqual(len(t1._raw().get("_messages", [])), 2)
            acts2 = self.env["mail.activity"].search([("res_model", "=", "helpdesk.ticket"), ("res_id", "=", t1.id)])
            self.assertEqual(len(acts2), 1, "Must NOT create duplicate activity when one of ours is already open")

            # Now ticket IS closed (stage fold=True) -> failure creates ONE new ticket referencing closed ticket
            t1.write({"stage_id": self.stage_closed_folded.id})
            p.with_context(monta_push_now=True).action_push_to_monta()
            all_tickets = self.env["helpdesk.ticket"].search([])
            self.assertEqual(len(all_tickets), 2)
            t2 = self.env["helpdesk.ticket"].browse(p.monta_ticket_id)
            self.assertNotEqual(t2.id, t1.id)
            self.assertIn(f"#{t1.id}", t2.description)

        # ------------------------------------------------------------------
        # 7. Correction 7: Team "Name (Company)", allowed companies only, delivery company
        # ------------------------------------------------------------------
        def test_07_correction7_team_name_with_company_allowed_only_and_delivery_company(self):
            opts = dict(self.cfg._selection_helpdesk_teams())
            self.assertEqual(opts.get(str(self.team_nl.id)), "Customer Care (Moyee NL)")
            self.assertEqual(opts.get(str(self.team_de.id)), "Customer Care (Moyee DE)")
            self.assertNotIn(str(self.team_other.id), opts, "Teams outside allowed_company_ids must be excluded")

            # Selected team in config is Moyee NL, but delivery belongs to Moyee DE
            _so_de, p_de = self._make_order_and_picking("SO-DE-1", company=self.comp_de)
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            p_de.with_context(monta_push_now=True).action_push_to_monta()
            t = self.env["helpdesk.ticket"].browse(p_de.monta_ticket_id)
            self.assertTrue(t.exists())
            self.assertEqual(t.company_id.id, self.comp_de.id, "Ticket must be created with the delivery's company")
            self.assertEqual(t.team_id.id, self.team_de.id, "Should resolve same-named team in delivery's company")

        # ------------------------------------------------------------------
        # 8. After timeout: GET first before re-POST (exists -> 0 POST; 404 -> POST)
        # ------------------------------------------------------------------
        def test_08_timeout_retry_checks_get_first_before_reposting(self):
            # Case A: POST times out, Monta ALREADY has the order -> GET returns 200 -> 0 second POST!
            _so1, p1 = self._make_order_and_picking("SO-TO-EXISTS")
            calls_a = []
            def handler_a(m, path, pl):
                calls_a.append((m, path))
                if m == "POST":
                    return 0, {"error": "Read timed out"}
                return 200, {"Order": {"WebshopOrderId": "SO-TO-EXISTS", "Status": "Received"}}
            self.reg.http_handler = handler_a

            p1.with_context(monta_push_now=True).action_push_to_monta()
            self.assertEqual(p1.monta_push_state, "pending")
            self.assertTrue(p1.monta_push_needs_get_check)

            ok = p1.with_context(monta_push_now=True).action_push_to_monta()
            self.assertTrue(ok)
            self.assertTrue(p1.monta_pushed)
            self.assertFalse(p1.monta_push_needs_get_check)
            self.assertEqual(calls_a, [("POST", "/order"), ("GET", "/order/SO-TO-EXISTS")], "Must NOT send a 2nd POST when GET finds order")

            # Case B: POST times out, Monta does NOT have order -> GET returns 404 -> POST with same number
            _so2, p2 = self._make_order_and_picking("SO-TO-404")
            calls_b = []
            attempt = {"n": 0}
            def handler_b(m, path, pl):
                calls_b.append((m, path, (pl or {}).get("WebshopOrderId")))
                if m == "POST":
                    attempt["n"] += 1
                    if attempt["n"] == 1:
                        return 0, {"error": "Read timed out"}
                    return 200, {"OrderId": 8888, "WebshopOrderId": "SO-TO-404"}
                return 404, {"Message": "Not found"}
            self.reg.http_handler = handler_b

            p2.with_context(monta_push_now=True).action_push_to_monta()
            self.assertTrue(p2.monta_push_needs_get_check)
            ok2 = p2.with_context(monta_push_now=True).action_push_to_monta()
            self.assertTrue(ok2)
            self.assertTrue(p2.monta_pushed)
            self.assertEqual(
                calls_b,
                [
                    ("POST", "/order", "SO-TO-404"),
                    ("GET", "/order/SO-TO-404", None),
                    ("POST", "/order", "SO-TO-404"),
                ],
            )

        # ------------------------------------------------------------------
        # 9. When solved ("Send again") + No email to customer + No followers
        # ------------------------------------------------------------------
        def test_09_send_again_writes_ticket_note_not_closed_and_zero_customer_email(self):
            self.reg.simulate_rogue_follower = 999  # verify post-create follower cleanup
            so, p = self._make_order_and_picking(
                "SO-SOLVE", partner_name="Pieter Pietersen", partner_email="pieter@secret-customer.nl"
            )
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            p.with_context(monta_push_now=True).action_push_to_monta()
            t = self.env["helpdesk.ticket"].browse(p.monta_ticket_id)
            self.assertTrue(t.exists())

            # Zero customer fields, zero followers, zero customer emails (even though first stage has template!)
            self.assertFalse(t.partner_id)
            self.assertFalse(t.partner_email)
            self.assertFalse(t.partner_name)
            self.assertEqual(len(t.message_follower_ids), 0)
            self.assertEqual(len(self.env["mail.mail"].search([])), 0, "Zero mail.mail may be sent to customer")
            # Customer name and order number appear ONLY in text
            self.assertIn("Pieter Pietersen", t.description)
            self.assertIn("SO-SOLVE", t.description)

            # Staff fixes address and clicks "Push to Monta" ("Send again")
            self.reg.http_handler = lambda m, path, pl: (200, {"OrderId": 5555, "WebshopOrderId": "SO-SOLVE"})
            ok = p.with_context(monta_push_now=True).action_send_renewal_to_monta()
            self.assertTrue(ok)
            self.assertTrue(p.monta_pushed)
            # Note posted on ticket, stage NOT folded/closed, still 0 customer emails
            notes = t._raw().get("_messages_meta", [])
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0]["kwargs"].get("subtype_xmlid"), "mail.mt_note")
            self.assertIn("sent to Monta successfully", notes[0]["body"])
            self.assertFalse(t.stage_id.fold, "Ticket must NOT be closed automatically")
            self.assertEqual(len(self.env["mail.mail"].search([])), 0)

        # ------------------------------------------------------------------
        # 10. Helpdesk not installed + failing ticket never stops push
        # ------------------------------------------------------------------
        def test_10_helpdesk_missing_fallback_and_broken_ticket_non_blocking(self):
            # (a) Helpdesk not installed -> fallback alert, no crash
            self._init_env(helpdesk_installed=False)
            self.assertEqual(self.cfg._selection_helpdesk_teams(), [])
            _so, p = self._make_order_and_picking("SO-NOHD")
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            p.with_context(monta_push_now=True).action_push_to_monta()
            self.assertEqual(p.monta_push_state, "error")
            self.assertEqual(len(self.reg.alerts), 1)

            # (b) Broken helpdesk.ticket.create -> non-blocking, error recorded cleanly
            self._init_env(helpdesk_installed=True)
            _so2, p2 = self._make_order_and_picking("SO-BROKEN-HD")
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            with patch.object(_SimHelpdeskTicket, "create", side_effect=RuntimeError("Studio required field missing")):
                p2.with_context(monta_push_now=True).action_push_to_monta()
            self.assertEqual(p2.monta_push_state, "error")
            self.assertIn("Code 7", p2.monta_push_error)

            # (c) Broken ticket note on solved send -> push STILL succeeds!
            p2.write({"monta_ticket_id": 1})
            self.reg.http_handler = lambda m, path, pl: (200, {"OrderId": 9001, "WebshopOrderId": "SO-BROKEN-HD"})
            with patch.object(_SimHelpdeskTicket, "message_post", side_effect=RuntimeError("Chatter broken")):
                ok = p2.with_context(monta_push_now=True).action_push_to_monta()
            self.assertTrue(ok)
            self.assertTrue(p2.monta_pushed)

        # ------------------------------------------------------------------
        # 11. Personal data audit: chatter & MontaClient server logs
        # ------------------------------------------------------------------
        def test_11_personal_data_removed_from_chatter_and_monta_client_server_logs(self):
            # (a) Legacy switch OFF push error note must NOT include Payload Sent / customer address
            self.cfg.write({
                "use_fixed_renewal_order_id": False,
                "enable_error_classification_and_tickets": False,
            })
            so, p = self._make_order_and_picking(
                "SO-PII", partner_name="Secret Name", partner_email="secret.pii@example.com"
            )
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            p.action_push_to_monta()
            all_chatter = " ".join(p._raw().get("_messages", []) + so._raw().get("_messages", []))
            self.assertNotIn("Payload Sent", all_chatter)
            self.assertNotIn("Keizersgracht", all_chatter)
            self.assertNotIn("secret.pii@example.com", all_chatter)
            self.assertNotIn("0612345678", all_chatter)

            # (b) MontaClient.request server logs must NOT contain payload or response PII,
            #     while monta.sale.log DOES keep full request/response!
            self.cfg.write({"base_url": "https://api-v6.monta.nl", "username": "u", "password": "p"})
            client = MontaClient(self.env, company=self.comp_nl)
            fake_resp_ok = MagicMock()
            fake_resp_ok.ok = True
            fake_resp_ok.status_code = 200
            fake_resp_ok.json.return_value = {
                "OrderId": 123,
                "ConsumerDetails": {
                    "DeliveryAddress": {"Street": "Prinsengracht 99", "EmailAddress": "private@pii.nl", "PhoneNumber": "0699887766"}
                },
            }
            fake_resp_ok.text = '{"OrderId":123}'

            payload = so._prepare_monta_order_payload()
            mc_mod = importlib.import_module("monta_pkg.services.monta_client")
            monta_logger = logging.getLogger(mc_mod.__name__)
            with patch.object(mc_mod.requests, "request", return_value=fake_resp_ok, create=True), self.assertLogs(monta_logger, level="INFO") as log_cm:
                status, _body = client.request(so, "POST", "/order", payload=payload)
            self.assertEqual(status, 200)
            joined_logs = "\n".join(log_cm.output)
            self.assertNotIn("Keizersgracht", joined_logs)
            self.assertNotIn("Prinsengracht", joined_logs)
            self.assertNotIn("secret.pii@example.com", joined_logs)
            self.assertNotIn("private@pii.nl", joined_logs)
            self.assertNotIn("0612345678", joined_logs)
            self.assertNotIn("Request Payload:", joined_logs)
            self.assertNotIn("Response Body:", joined_logs)
            # Full payload IS still stored in monta.sale.log
            sale_logs = self.env["monta.sale.log"].search([])
            self.assertTrue(any("Keizersgracht" in (l.log_data or "") for l in sale_logs))
            self.assertTrue(any("Prinsengracht" in (l.log_data or "") for l in sale_logs))

        # ------------------------------------------------------------------
        # 12. Switch OFF (Step 5 default False; Step 2 OFF + Step 5 ON)
        # ------------------------------------------------------------------
        def test_12_switch_defaults_and_step2_off_with_step5_on(self):
            f_def = RealConfig.enable_error_classification_and_tickets
            default_val = getattr(f_def, "default", getattr(f_def, "kwargs", {}).get("default", None))
            self.assertIs(default_val, False, "Step 5 switch MUST default to False")

            # Step 2 switch OFF + Step 5 switch ON:
            self.cfg.write({
                "use_fixed_renewal_order_id": False,
                "enable_error_classification_and_tickets": True,
            })
            # (a) Permanent error still stops at once + creates 1 ticket, 0 retries
            _so1, p1 = self._make_order_and_picking("SO-S2OFF-PERM")
            self.reg.http_handler = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 9, "Message": "Invalid HouseNumber"}]}
            )
            p1.action_push_to_monta()
            self.assertEqual(p1.monta_push_state, "error")
            self.assertEqual(len(self.env["monta.confirmation.retry"].search([])), 0)
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 1)

            # (b) Temporary error (timeout) creates retry, sets needs_get_check,
            #     and on last failed retry (attempt 6) creates 1 support ticket!
            _so2, p2 = self._make_order_and_picking("SO-S2OFF-TEMP")
            self.reg.http_handler = lambda m, path, pl: (0, {"error": "Read timed out"})
            p2.action_push_to_monta()
            self.assertTrue(p2.monta_push_needs_get_check)
            retries = self.env["monta.confirmation.retry"].search([("picking_id", "=", p2.id)])
            self.assertEqual(len(retries), 1)

            # Exhaust remaining retries to max_attempts=6 -> failed_permanent -> creates ticket
            for _ in range(5):
                self.env["monta.confirmation.retry"].record_failure(
                    picking=p2,
                    operation_type="outbound_push",
                    monta_ref="SO-S2OFF-TEMP",
                    error_message="HTTP 503",
                )
            self.assertEqual(retries[0].state, "failed_permanent")
            self.assertTrue(p2.monta_ticket_id, "Last failed retry must create support ticket")
            self.assertEqual(len(self.env["helpdesk.ticket"].search([])), 2)


# ==============================================================================
# Real Odoo 18 TransactionCase Integration Tests
# ==============================================================================
if HAS_ODOO:
    from odoo import Command, fields as odoo_fields
    from odoo.tests.common import TransactionCase, tagged
    from ..services.monta_client import MontaClient

    @tagged("post_install", "-at_install", "monta_step5")
    class TestStep5ErrorsAndRetriesOdoo(TransactionCase):
        """
        Real Odoo 18 integration tests for Step 5 (same setup as TestStep4PaidRenewalsOdoo,
        with plan_id and recurring product on subscriptions, plus real helpdesk.ticket
        checks when Helpdesk is installed).
        """

        def setUp(self):
            super().setUp()
            self.company = self.env.company
            self.warehouse = self.env["stock.warehouse"].sudo().search(
                [("company_id", "=", self.company.id)], limit=1
            )
            self.stock_loc = self.warehouse.lot_stock_id
            self.customer_loc = self.env.ref("stock.stock_location_customers")
            self.sale_journal = self.env["account.journal"].sudo().search(
                [("type", "=", "sale"), ("company_id", "=", self.company.id)], limit=1
            )
            self.partner = self.env["res.partner"].sudo().create({
                "name": "QA Step5 Customer",
                "street": "Keizersgracht 12",
                "zip": "1015CR",
                "city": "Amsterdam",
                "country_id": self.env.ref("base.nl").id,
                "email": "qa.step5.customer@example.com",
                "phone": "0612345678",
            })
            self.agent_user = self.env["res.users"].sudo().create({
                "name": "QA Step5 Support Agent",
                "login": "qa_step5_agent",
                "email": "qa.step5.agent@moyeecoffee.com",
                "groups_id": [Command.set([self.env.ref("base.group_user").id])],
            })

            self.cfg = self.env["monta.config"].sudo().get_singleton()
            self.cfg.write({
                "enabled": True,
                "base_url": "https://api-v6.monta.nl",
                "username": "qa_user",
                "password": "qa_password",
                "is_staging_mode": False,
                "use_fixed_renewal_order_id": True,
                "enable_route_filter": False,
                "validate_only_on_monta_shipped": True,
                "require_accepted_payment": False,
                "enable_error_classification_and_tickets": True,
                "pending_ticket_after_hours": 4,
                "pending_ticket_id": 0,
                "pending_ticket_ref": False,
                "pending_ticket_last_updated_at": False,
                "last_auth_alert_at": False,
                "last_auth_alert_kind": False,
                "allowed_base_urls": False,
                "allowed_company_ids": [Command.set([self.company.id])],
                "alert_user_ids": [Command.set([self.agent_user.id])],
                "warehouse_tz": "Europe/Amsterdam",
            })

            # Recurring storable product + real subscription plan
            vals_prod = {
                "name": "QA Step5 Recurring Coffee",
                "default_code": "QA-S5-COF",
                "list_price": 20.0,
            }
            if "is_storable" in self.env["product.product"]._fields:
                vals_prod.update({"type": "consu", "is_storable": True})
            else:
                vals_prod["type"] = "product"
            if "recurring_invoice" in self.env["product.product"]._fields:
                vals_prod["recurring_invoice"] = True
            self.product = self.env["product.product"].sudo().create(vals_prod)

            vals_bad = dict(vals_prod, name="QA Step5 Bad SKU Coffee", default_code="QA-S5-BADSKU")
            self.bad_sku_product = self.env["product.product"].sudo().create(vals_bad)

            self.sub_plan = False
            if "sale.subscription.plan" in self.env:
                self.sub_plan = self.env["sale.subscription.plan"].sudo().search([], limit=1)
                if not self.sub_plan:
                    self.sub_plan = self.env["sale.subscription.plan"].sudo().create({
                        "name": "QA Step5 Monthly Plan",
                        "billing_period_value": 1,
                        "billing_period_unit": "month",
                    })

            # Real Helpdesk setup when Helpdesk is installed
            self.has_helpdesk = ("helpdesk.ticket" in self.env) and ("helpdesk.team" in self.env)
            self.hd_team = False
            self.hd_stage_new = False
            self.hd_stage_solved = False
            self.hd_stage_closed = False
            if self.has_helpdesk:
                ticket_model = self.env["ir.model"].sudo().search([("model", "=", "helpdesk.ticket")], limit=1)
                self.hd_template = self.env["mail.template"].sudo().create({
                    "name": "QA Step5 Auto Reply",
                    "model_id": ticket_model.id,
                    "subject": "Ticket Received: {{ object.name }}",
                    "email_to": "{{ object.partner_email or object.partner_id.email or '' }}",
                    "body_html": "<p>We received your ticket.</p>",
                })
                team_vals = {"name": "Customer Care"}
                if "company_id" in self.env["helpdesk.team"]._fields:
                    team_vals["company_id"] = self.company.id
                self.hd_team = self.env["helpdesk.team"].sudo().create(team_vals)

                stage_model = self.env["helpdesk.stage"].sudo()
                s_new_vals = {"name": "QA New", "sequence": 1, "fold": False}
                if "team_ids" in stage_model._fields:
                    s_new_vals["team_ids"] = [Command.set([self.hd_team.id])]
                if "template_id" in stage_model._fields:
                    s_new_vals["template_id"] = self.hd_template.id
                self.hd_stage_new = stage_model.create(s_new_vals)

                s_solved_vals = {"name": "Solved - waiting for customer", "sequence": 2, "fold": False}
                if "team_ids" in stage_model._fields:
                    s_solved_vals["team_ids"] = [Command.set([self.hd_team.id])]
                self.hd_stage_solved = stage_model.create(s_solved_vals)

                s_closed_vals = {"name": "QA Closed", "sequence": 3, "fold": True}
                if "team_ids" in stage_model._fields:
                    s_closed_vals["team_ids"] = [Command.set([self.hd_team.id])]
                self.hd_stage_closed = stage_model.create(s_closed_vals)

                if "stage_ids" in self.hd_team._fields:
                    self.hd_team.write({
                        "stage_ids": [Command.set([
                            self.hd_stage_new.id,
                            self.hd_stage_solved.id,
                            self.hd_stage_closed.id,
                        ])]
                    })
                self.cfg.write({"support_ticket_team_ref": str(self.hd_team.id)})

            self.registry.enter_test_mode(self.env.cr)
            self.addCleanup(self.registry.leave_test_mode)

            self.client_calls = []
            self.http_responder = lambda method, path, payload: (
                200, {"OrderId": 55555, "WebshopOrderId": (payload or {}).get("WebshopOrderId")}
            )

            def fake_client_request(client_self, order, method, path, payload=None, headers=None):
                self.client_calls.append((method, path, copy.deepcopy(payload)))
                return self.http_responder(method, path, payload)

            p = patch.object(MontaClient, "request", autospec=True, side_effect=fake_client_request)
            p.start()
            self.addCleanup(p.stop)

        def _make_sub_so_and_picking(self, name, product=None, wid=None):
            prod = product or self.product
            vals = {
                "name": name,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "warehouse_id": self.warehouse.id,
                "order_line": [Command.create({
                    "product_id": prod.id,
                    "product_uom_qty": 1.0,
                    "price_unit": 20.0,
                })],
            }
            if self.sub_plan and "plan_id" in self.env["sale.order"]._fields:
                vals["plan_id"] = self.sub_plan.id
            so = self.env["sale.order"].sudo().create(vals)
            wvals = {"state": "sale"}
            if "subscription_state" in so._fields:
                wvals["subscription_state"] = "3_progress"
            if "is_subscription" in so._fields:
                wvals["is_subscription"] = True
            so.sudo().with_context(monta_skip_push=True).write(wvals)

            group = self.env["procurement.group"].sudo().create({
                "name": name,
                "sale_id": so.id,
            })
            p = self.env["stock.picking"].sudo().with_context(monta_skip_push=True).create({
                "picking_type_id": self.warehouse.out_type_id.id,
                "location_id": self.stock_loc.id,
                "location_dest_id": self.customer_loc.id,
                "partner_id": self.partner.id,
                "company_id": self.company.id,
                "sale_id": so.id,
                "group_id": group.id,
                "origin": f"{so.name} (Subscription Renewal - INV/TEST)",
                "monta_webshop_order_id": wid or f"{name}-20270115",
                "move_ids": [Command.create({
                    "name": prod.name,
                    "product_id": prod.id,
                    "product_uom_qty": 1.0,
                    "product_uom": prod.uom_id.id,
                    "location_id": self.stock_loc.id,
                    "location_dest_id": self.customer_loc.id,
                    "group_id": group.id,
                })],
            })
            p.sudo().with_context(monta_skip_push=True).action_confirm()
            return so, p.with_context(monta_skip_push=False)

        def test_real_01_codes_aspnet_dict_settings_and_timeout_get_first(self):
            # Correction 1: Codes + whole word state vs status
            _so, p = self._make_sub_so_and_picking("QA-S5-CODES")
            self.assertEqual(
                p._monta_classify_push_error(400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Bad zip"}]})["kind"],
                "push_postcode",
            )
            self.assertEqual(
                p._monta_classify_push_error(400, {"OrderInvalidReasons": [{"Code": 9, "Message": "Bad nr"}]})["kind"],
                "push_street",
            )
            self.assertEqual(
                p._monta_classify_push_error(400, {"OrderInvalidReasons": [{"Code": 16, "Message": "SKU QA-S5-BADSKU"}]})["kind"],
                "push_sku",
            )
            self.assertEqual(
                p._monta_classify_push_error(400, {"OrderInvalidReasons": [{"Code": 36, "Message": "Bad mail"}]})["kind"],
                "push_email",
            )
            self.assertEqual(
                p._monta_classify_push_error(400, {"OrderInvalidReasons": [{"Code": 38, "Message": "City==Zip"}]})["kind"],
                "push_postcode",
            )
            self.assertEqual(
                p._monta_classify_push_error(400, {"OrderInvalidReasons": [{"Code": 2, "Message": "Invalid origin"}]})["category"],
                "settings",
            )
            # Whole word: "status" does NOT match "state"
            self.assertEqual(
                p._monta_classify_push_error(400, {"OrderInvalidReasons": [{"Code": 99, "Message": "Invalid status"}]})["kind"],
                "push_unknown_refusal",
            )

            # Correction 2: ASP.NET dict format
            self.http_responder = lambda m, path, pl: (
                400, {"errors": {"ConsumerDetails.InvoiceAddress.Street": ["The Street field is required."]}}
            )
            p.with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
            self.assertEqual(p.monta_push_state, "error")
            self.assertEqual(
                self.env["monta.confirmation.retry"].sudo().search_count([("picking_id", "=", p.id)]),
                0,
            )

            # Timeout -> retry runs GET first -> exists -> 0 duplicate POST
            _so2, p2 = self._make_sub_so_and_picking("QA-S5-TO", wid="QA-S5-TO-20270115")
            self.client_calls.clear()
            self.http_responder = lambda m, path, pl: (
                (0, {"error": "Read timed out"}) if m == "POST"
                else (200, {"Order": {"WebshopOrderId": "QA-S5-TO-20270115", "Status": "Received"}})
            )
            p2.with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
            self.assertEqual(p2.monta_push_state, "pending")
            self.assertTrue(p2.monta_push_needs_get_check)
            ok = p2.with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
            self.assertTrue(ok)
            self.assertTrue(p2.monta_pushed)
            self.assertEqual(
                [(m, path) for m, path, _ in self.client_calls],
                [("POST", "/order"), ("GET", "/order/QA-S5-TO-20270115")],
            )

        def test_real_02_helpdesk_tickets_no_email_no_follower_sku_pending_solved_company(self):
            if not self.has_helpdesk:
                self.skipTest("Helpdesk module is not installed in this database.")

            mail_before = self.env["mail.mail"].sudo().search([
                ("email_to", "ilike", "qa.step5.customer@example.com")
            ])

            # Correction 7: Team selection shows "Customer Care (<company>)"
            sel = dict(self.cfg._selection_helpdesk_teams())
            self.assertEqual(sel.get(str(self.hd_team.id)), f"Customer Care ({self.company.name})")

            # Permanent error -> real helpdesk.ticket, 0 customer mail.mail, 0 followers, delivery company
            so1, p1 = self._make_sub_so_and_picking("QA-S5-HD1")
            self.http_responder = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 7, "Message": "Invalid PostalCode"}]}
            )
            p1.with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
            self.assertTrue(p1.monta_ticket_id)
            t1 = self.env["helpdesk.ticket"].sudo().browse(p1.monta_ticket_id)
            self.assertTrue(t1.exists())
            self.assertFalse(t1.partner_id)
            if "partner_email" in t1._fields:
                self.assertFalse(t1.partner_email)
            self.assertEqual(len(t1.message_follower_ids), 0, "Ticket must have ZERO followers")
            if "company_id" in t1._fields:
                self.assertEqual(t1.company_id.id, p1.company_id.id)
            self.assertIn("QA Step5 Customer", t1.description or "")
            self.assertIn("QA-S5-HD1", t1.description or "")

            # Correction 6: Move to unfolded "Solved - waiting for customer", assign agent, trigger new error
            t1.write({"stage_id": self.hd_stage_solved.id, "user_id": self.agent_user.id})
            self.http_responder = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 9, "Message": "Invalid HouseNumber"}]}
            )
            p1.with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
            self.assertEqual(p1.monta_ticket_id, t1.id, "Must reuse open ticket in unfolded Solved stage")
            acts = self.env["mail.activity"].sudo().search([
                ("res_model", "=", "helpdesk.ticket"),
                ("res_id", "=", t1.id),
                ("user_id", "=", self.agent_user.id),
            ])
            self.assertEqual(len(acts), 1, "Must create ONE Odoo activity for assigned user")

            # Send again succeeds -> note posted on ticket, stage NOT closed
            self.http_responder = lambda m, path, pl: (200, {"OrderId": 66666, "WebshopOrderId": p1.monta_webshop_order_id})
            ok = p1.with_context(monta_create_delivery=True, monta_push_now=True).action_send_renewal_to_monta()
            self.assertTrue(ok)
            self.assertTrue(p1.monta_pushed)
            self.assertFalse(t1.stage_id.fold, "Ticket must NOT be auto-closed on send")

            # Correction 3: 3 deliveries with same unknown SKU -> ONE open ticket
            self.http_responder = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 16, "Message": "Unknown SKU QA-S5-BADSKU"}]}
            )
            sku_picks = []
            for idx in (1, 2, 3):
                _s, pk = self._make_sub_so_and_picking(f"QA-S5-SKU-{idx}", product=self.bad_sku_product)
                pk.with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
                sku_picks.append(pk)
            self.assertEqual(len({pk.monta_ticket_id for pk in sku_picks}), 1, "All 3 unknown-SKU deliveries must share 1 ticket")

            # Correction 4: Pending too long -> ONE shared ticket for 2 waiting deliveries
            old_dt = odoo_fields.Datetime.now() - timedelta(hours=5)
            for idx in (1, 2):
                _s, pw = self._make_sub_so_and_picking(f"QA-S5-PEND-{idx}")
                pw.sudo().write({
                    "monta_push_state": "pending",
                    "monta_push_queued_at": old_dt,
                    "monta_push_first_failed_at": old_dt,
                    "monta_push_attempts": 5,
                    "monta_push_last_error_kind": "post_5xx",
                    "monta_push_error": "HTTP 503",
                })
            shared_tid = self.env["stock.picking"]._monta_check_pending_too_long_ticket()
            self.assertTrue(shared_tid)
            shared_t = self.env["helpdesk.ticket"].sudo().browse(shared_tid)
            self.assertIn("deliveries wait for Monta", shared_t.name)
            self.assertEqual(len(shared_t.message_follower_ids), 0)

            # Correction 5: Code 2 (origin invalid) -> 0 tickets!
            _s_org, p_org = self._make_sub_so_and_picking("QA-S5-ORIG")
            self.http_responder = lambda m, path, pl: (
                400, {"OrderInvalidReasons": [{"Code": 2, "Message": "Origin invalid"}]}
            )
            p_org.with_context(monta_create_delivery=True, monta_push_now=True).action_push_to_monta()
            self.assertFalse(p_org.monta_ticket_id, "Code 2 origin error must NOT create a ticket")

            # Final check: ZERO mail.mail ever created for the customer!
            mail_after = self.env["mail.mail"].sudo().search([
                ("email_to", "ilike", "qa.step5.customer@example.com")
            ])
            self.assertEqual(len(mail_after - mail_before), 0, "ZERO emails may be created for customer")


if __name__ == "__main__":
    unittest.main(verbosity=2)
