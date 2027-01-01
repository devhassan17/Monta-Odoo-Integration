# -*- coding: utf-8 -*-
import logging

from odoo import http
from odoo.http import request

try:
    from odoo.addons.website_sale.controllers.main import WebsiteSale
except Exception:  # pragma: no cover - pure-Python unit test fallback
    WebsiteSale = http.Controller

_logger = logging.getLogger(__name__)


class MontaPickupController(http.Controller):

    @http.route('/shop/monta/select_delivery_type', type='json', auth='public', website=True)
    def select_delivery_type(self, delivery_type='two_day', **kwargs):
        """Update checkout order delivery speed: next_day or two_day."""
        order = request.website.sale_get_order()
        if not order:
            return {'status': 'error', 'message': 'No active sales order.'}

        cfg = order._monta_config() if hasattr(order, '_monta_config') else None
        if cfg and delivery_type == 'next_day':
            if not cfg.enable_next_day_delivery or not cfg.is_partner_allowed(order.partner_id, cfg.next_day_allowed_partner_ids):
                return {'status': 'error', 'message': 'Next day delivery is disabled or not allowed for this customer.'}

        try:
            from datetime import timedelta
            from odoo import fields

            with request.env.cr.savepoint():
                now = fields.Datetime.now()
                vals = {
                    'monta_delivery_type': delivery_type,
                }

                if delivery_type in ('next_day', 'one_day'):
                    vals['monta_requested_delivery_date'] = now + timedelta(days=1)
                elif delivery_type == 'two_day':
                    vals['monta_requested_delivery_date'] = now + timedelta(days=2)
                else:
                    vals['monta_requested_delivery_date'] = False

                order.write(vals)

                # Apply or remove delivery speed surcharge
                if hasattr(order, '_update_monta_delivery_speed_surcharge'):
                    order._update_monta_delivery_speed_surcharge()

            return {
                'status': 'success',
                'delivery_type': delivery_type,
                'requested_date': fields.Datetime.to_string(vals.get('monta_requested_delivery_date')) if vals.get('monta_requested_delivery_date') else None,
            }

        except Exception:
            _logger.exception("Error updating delivery type for order %s", getattr(order, 'name', order.id))
            return {'status': 'error', 'message': 'Could not update delivery option. Please try again.'}

    @http.route('/shop/monta/select_packaging_type', type='json', auth='public', website=True)
    def select_packaging_type(self, packaging_type='deposit', **kwargs):
        """Update checkout order packaging option: deposit or single_use."""
        order = request.website.sale_get_order()
        if not order:
            return {'status': 'error', 'message': 'No active sales order.'}

        try:
            with request.env.cr.savepoint():
                order.write({'monta_packaging_type': packaging_type})
                order._update_monta_packaging_surcharge()

            return {
                'status': 'success',
                'packaging_type': packaging_type,
            }
        except Exception:
            _logger.exception("Error updating packaging type for order %s", getattr(order, 'name', order.id))
            return {'status': 'error', 'message': 'Could not update packaging option. Please try again.'}


class MontaWebsiteSaleCheckout(WebsiteSale):
    """
    Step 8: When home_delivery_only is ON, clean legacy pickup shipper codes and
    pickup contacts on open draft/sent website carts when opening checkout.
    Errors are caught inside a savepoint (logging only the order name) so
    checkout can never be broken.
    """

    def _monta_safe_clean_checkout_cart(self):
        website = getattr(request, "website", None)
        if not website:
            return
        try:
            cfg = request.env["monta.config"].sudo().get_singleton()
        except Exception:
            _logger.warning("[Monta Home Delivery] Failed reading monta.config at checkout")
            return
        if not cfg or not cfg.enabled or not getattr(cfg, "home_delivery_only", False):
            return

        order = None
        try:
            order = website.sale_get_order()
        except Exception:
            _logger.warning("[Monta Home Delivery] Failed reading active cart at checkout")
            return
        if not order:
            return

        order_name = getattr(order, "name", "") or str(getattr(order, "id", "unknown"))
        try:
            with request.env.cr.savepoint():
                order.sudo()._monta_clean_draft_pickup_cart()
        except Exception:
            _logger.warning(
                "[Monta Home Delivery] Cart cleanup failed for order %s",
                order_name,
            )

    @http.route()
    def shop_checkout(self, *args, **kwargs):
        self._monta_safe_clean_checkout_cart()
        return super().shop_checkout(*args, **kwargs)

    @http.route()
    def shop_payment(self, *args, **kwargs):
        self._monta_safe_clean_checkout_cart()
        return super().shop_payment(*args, **kwargs)
