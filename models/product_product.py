# -*- coding: utf-8 -*-
import logging
from collections import defaultdict

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError

from ..utils.sku import resolve_sku

_logger = logging.getLogger(__name__)


class ProductProduct(models.Model):
    _inherit = "product.product"

    monta_sku = fields.Char(
        string="Monta SKU",
        index=True,
        help="Explicit SKU for Monta. If empty, connector tries: default_code → first supplier code → barcode → template.default_code.",
    )
    monta_primary = fields.Boolean(
        string="Primary Monta Product",
        default=False,
        copy=False,
        index=True,
        help="Marks the single active primary Odoo variant for a Monta SKU. Stock checks, inbound receipts, and Monta-originated orders map to this product.",
    )

    @api.constrains("monta_primary", "monta_sku", "default_code", "barcode", "active", "company_id")
    def _check_unique_monta_primary_per_sku(self):
        for product in self.filtered(lambda p: p.monta_primary and p.active):
            sku, _src = resolve_sku(product, env=self.env, allow_synthetic=False)
            if not sku:
                raise ValidationError(
                    _("Product '%s' cannot be marked as Primary Monta Product without a valid SKU / Internal Reference.")
                    % product.display_name
                )
            domain = [
                ("id", "!=", product.id),
                ("active", "=", True),
                ("monta_primary", "=", True),
            ]
            if product.company_id:
                domain.append(("company_id", "in", [product.company_id.id, False]))
            others = self.sudo().search(domain)
            clashing = others.filtered(
                lambda p: resolve_sku(p, env=self.env, allow_synthetic=False)[0] == sku
            )
            if clashing:
                names = ", ".join(f"{p.display_name} (ID {p.id})" for p in clashing)
                raise ValidationError(
                    _(
                        "Only one active product can be marked as Primary Monta Product for SKU '%(sku)s'. "
                        "Conflicts with: %(names)s",
                        sku=sku,
                        names=names,
                    )
                )

    def write(self, vals):
        res = super().write(vals)

        # If identifiers changed, trigger resync for related confirmed orders
        sku_related = {"monta_sku", "default_code", "barcode", "seller_ids"}
        if sku_related.intersection(vals):
            try:
                self._trigger_monta_resync_for_open_orders()
            except Exception as e:
                _logger.error("[Monta Resync] Failed after product write: %s", e, exc_info=True)
        return res

    def _trigger_monta_resync_for_open_orders(self):
        domain = [
            ("state", "in", ("sale", "done")),
            ("monta_bun_import", "=", False),
            ("monta_needs_sync", "=", False),
            ("order_line.product_id", "in", self.ids),
        ]
        orders = self.env["sale.order"].search(domain)
        if orders:
            orders.write({"monta_needs_sync": True})

    @api.model
    def _is_eligible_monta_stock_product(self, product):
        """Return True if product is an active physical/storable product (not service/subscription)."""
        if not product or not product.active:
            return False
        if product.type in ("service", "combo"):
            return False
        tmpl = product.product_tmpl_id
        if "recurring_invoice" in tmpl._fields and tmpl.recurring_invoice:
            return False
        if "is_storable" in product._fields and product.type == "consu" and not product.is_storable:
            return False
        return product.type in ("consu", "product")

    @api.model
    def resolve_monta_primary_product(
        self,
        sku,
        company=None,
        pricelist=None,
        allow_pricelist_fallback=False,
        by_default_code_only=False,
        log_errors=True,
        notify=True,
        context_ref="",
        sale_order=None,
        picking=None,
    ):
        """
        Resolve a Monta SKU to a single Odoo product.product for inbound receipts,
        stock checks, and Monta-originated outbound orders.

        Returns ``(product, error_reason)`` where ``product`` is a singleton
        ``product.product`` (or empty recordset on failure) and ``error_reason``
        is ``None`` on success or a human-readable string on failure.
        """
        sku_clean = (sku or "").strip()
        if not sku_clean:
            return self.browse(), "Empty SKU"

        company = company or self.env.company
        cfg = self.env["monta.config"].sudo().get_singleton()
        Log = self.env["monta.sale.log"].sudo()

        comp_domain = [("active", "=", True)]
        if company:
            comp_domain.append(("company_id", "in", [company.id, False]))

        if by_default_code_only:
            raw_candidates = self.sudo().search(comp_domain + [
                "|",
                ("monta_sku", "=", sku_clean),
                ("default_code", "=", sku_clean),
            ])
        else:
            # Fast indexed narrow first, then full resolve_sku fallback if needed
            raw_candidates = self.sudo().search(comp_domain + [
                "|", "|",
                ("monta_sku", "=", sku_clean),
                ("default_code", "=", sku_clean),
                ("barcode", "=", sku_clean),
            ])
            if not raw_candidates:
                all_active = self.sudo().search(comp_domain)
                raw_candidates = all_active.filtered(
                    lambda p: resolve_sku(p, env=self.env, allow_synthetic=False)[0] == sku_clean
                )
            if not raw_candidates and cfg.match_loose:
                sku_low = sku_clean.lower()
                all_active = self.sudo().search(comp_domain)
                raw_candidates = all_active.filtered(
                    lambda p: resolve_sku(p, env=self.env, allow_synthetic=False)[0].lower() == sku_low
                )

        candidates = raw_candidates.filtered(self._is_eligible_monta_stock_product)
        # Prefer company-specific over shared products when both exist and none is explicitly primary
        if len(candidates) > 1 and company and not candidates.filtered("monta_primary"):
            comp_specific = candidates.filtered(lambda p: p.company_id.id == company.id)
            if comp_specific:
                candidates = comp_specific

        primaries = candidates.filtered("monta_primary")

        if len(primaries) == 1:
            return primaries[0], None

        if len(primaries) > 1:
            reason = (
                f"Duplicate Primary Monta Products for SKU '{sku_clean}' in {company.display_name}: "
                f"{', '.join(f'{p.display_name} (ID {p.id})' for p in primaries)}"
            )
            if log_errors:
                Log.log_event(
                    name=f"SKU Primary Conflict [{sku_clean}] {context_ref}".strip(),
                    payload={"sku": sku_clean, "context": context_ref, "error": reason, "product_ids": primaries.ids},
                    level="error",
                    sale_order=sale_order,
                    picking=picking,
                    sku=sku_clean,
                    category="sku_matching",
                )
            if notify and cfg:
                cfg.notify_alert(f"Duplicate Primary Monta SKU: {sku_clean}", reason)
            return self.browse(), reason

        # len(primaries) == 0
        if not candidates:
            reason = f"Unknown SKU '{sku_clean}': no active storable product found in {company.display_name}."
            if log_errors:
                Log.log_event(
                    name=f"Unknown Monta SKU [{sku_clean}] {context_ref}".strip(),
                    payload={"sku": sku_clean, "context": context_ref, "error": reason},
                    level="error",
                    sale_order=sale_order,
                    picking=picking,
                    sku=sku_clean,
                    category="sku_matching",
                )
            if notify and cfg:
                cfg.notify_alert(f"Unknown Monta SKU: {sku_clean}", f"{context_ref}: {reason}".strip(": "))
            return self.browse(), reason

        if len(candidates) > 1:
            # Optional pricelist disambiguation for BUN Sale Orders (Ticket #7414 Section 2.2)
            if allow_pricelist_fallback and pricelist:
                pl_items = pricelist.sudo().item_ids
                exact_var = candidates.filtered(lambda p: p.id in pl_items.mapped("product_id").ids)
                if len(exact_var) == 1:
                    Log.log_event(
                        name=f"SKU Disambiguated via Pricelist [{sku_clean}] {context_ref}".strip(),
                        payload={
                            "sku": sku_clean,
                            "selected_product_id": exact_var.id,
                            "candidate_ids": candidates.ids,
                            "note": "No monta_primary set; selected unique match from pricelist.",
                        },
                        level="info",
                        sale_order=sale_order,
                        picking=picking,
                        sku=sku_clean,
                        category="sku_matching",
                    )
                    return exact_var[0], None
                tmpl_match = candidates.filtered(
                    lambda p: p.product_tmpl_id.id in pl_items.mapped("product_tmpl_id").ids
                )
                if len(tmpl_match) == 1:
                    return tmpl_match[0], None

            reason = (
                f"Ambiguous SKU '{sku_clean}' maps to {len(candidates)} Odoo products with no Primary marked: "
                f"{', '.join(f'{p.display_name} (ID {p.id})' for p in candidates)}"
            )
            if log_errors:
                Log.log_event(
                    name=f"Ambiguous Monta SKU [{sku_clean}] {context_ref}".strip(),
                    payload={"sku": sku_clean, "context": context_ref, "error": reason, "product_ids": candidates.ids},
                    level="error",
                    sale_order=sale_order,
                    picking=picking,
                    sku=sku_clean,
                    category="sku_matching",
                )
            if notify and cfg:
                cfg.notify_alert(f"Duplicate Monta SKU (No Primary): {sku_clean}", reason)
            return self.browse(), reason

        # Exactly 1 candidate, monta_primary is False
        sole = candidates[0]
        if cfg and cfg.sku_require_explicit_primary:
            reason = (
                f"SKU '{sku_clean}' matches '{sole.display_name}' (ID {sole.id}) "
                f"but 'Primary Monta Product' (monta_primary) is not checked."
            )
            if log_errors:
                Log.log_event(
                    name=f"Missing Primary Flag [{sku_clean}] {context_ref}".strip(),
                    payload={"sku": sku_clean, "context": context_ref, "error": reason, "product_id": sole.id},
                    level="error",
                    sale_order=sale_order,
                    picking=picking,
                    sku=sku_clean,
                    category="sku_matching",
                )
            if notify:
                cfg.notify_alert(f"No Primary Product Set for SKU: {sku_clean}", reason)
            return self.browse(), reason

        return sole, None

    @api.model
    def build_primary_sku_directory(self, company):
        """
        Scan all active eligible products in ``company`` and return:
          - ``primary_by_sku``: ``{sku: product}`` for valid unambiguous SKUs
          - ``issues``: ``[{sku, reason, product_ids}]`` for duplicates or missing primaries
        """
        cfg = self.env["monta.config"].sudo().get_singleton()
        require_explicit = bool(cfg and cfg.sku_require_explicit_primary)

        domain = [("active", "=", True)]
        if company:
            domain.append(("company_id", "in", [company.id, False]))
        products = self.sudo().search(domain).filtered(self._is_eligible_monta_stock_product)

        by_sku = defaultdict(list)
        for p in products:
            sku, _src = resolve_sku(p, env=self.env, allow_synthetic=False)
            if sku:
                by_sku[sku].append(p)

        primary_by_sku = {}
        issues = []

        for sku, prods in sorted(by_sku.items()):
            primaries = [p for p in prods if p.monta_primary]
            if len(primaries) == 1:
                primary_by_sku[sku] = primaries[0]
            elif len(primaries) > 1:
                issues.append({
                    "sku": sku,
                    "reason": f"Multiple monta_primary products ({len(primaries)})",
                    "product_ids": [p.id for p in primaries],
                })
            else:
                # 0 primaries
                if len(prods) > 1 and company:
                    comp_only = [p for p in prods if p.company_id.id == company.id]
                    if len(comp_only) == 1 and not require_explicit:
                        primary_by_sku[sku] = comp_only[0]
                        continue
                if len(prods) == 1 and not require_explicit:
                    primary_by_sku[sku] = prods[0]
                else:
                    reason = (
                        f"Duplicate products ({len(prods)}) with no monta_primary"
                        if len(prods) > 1
                        else "No monta_primary checked"
                    )
                    issues.append({
                        "sku": sku,
                        "reason": reason,
                        "product_ids": [p.id for p in prods],
                    })

        return primary_by_sku, issues
