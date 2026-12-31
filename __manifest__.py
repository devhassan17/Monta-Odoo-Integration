# -*- coding: utf-8 -*-
{
    "name": "Monta-Odoo Integration",
    "version": "1.3.00",
    "summary": "Integrate Odoo with Monta WMS — orders, EDD, BUN/portal imports, inbound receipts, and stock drift checks.",
    "description": """
Monta-Odoo Integration
======================
This module synchronizes Sales Orders, Inbound Forecasts, and Expected Delivery Dates (EDD)
between Odoo and Monta WMS via Monta's API.
""",
    "author": "Managemyweb.co",
    "website": "https://fairchain.org/monta-plugin-documentation/",
    "category": "Warehouse",
    "license": "LGPL-3",
    "images": ["static/description/banner.png"],
    "depends": [
        "sale_management",
        "account",
        "portal",
        "mrp",
        "purchase",
        "sale_subscription",
        "stock",
        "website_sale",
        "delivery",
],
    "data": [
        "security/monta_groups.xml",
        "security/ir.model.access.csv",
        "security/monta_order_status_rules.xml",
        "data/monta_subscription_sync_cron.xml",
        "data/monta_stock_diff_cron.xml",
        "views/monta_menu.xml",                 
        "views/monta_order_status_views.xml",
        "views/monta_sale_log_views.xml",
        "views/monta_inbound_views.xml",
        "views/monta_retry_views.xml",
        "views/monta_stock_diff_views.xml",
        "views/monta_product_lot_check_views.xml",
        "views/product_views.xml",
        "views/sale_order_monta_sync_button.xml",
        "views/monta_change_home_delivery_wizard_views.xml",
        "views/monta_use_monta_products_wizard_views.xml",
        "views/account_move_views.xml",
        "views/stock_picking_views.xml",
        "views/monta_config_views.xml",
        "views/website_sale_templates.xml",
    ],
    "assets": {
        "web.assets_frontend": [
            "Monta-Odoo-Integration/static/src/css/monta_pickup.css",
            "Monta-Odoo-Integration/static/src/js/monta_pickup.js",
        ],
    },
    "installable": True,
    "application": True,
    "auto_install": False,
    "post_init_hook": "post_init_hook",
    "uninstall_hook": "uninstall_hook",
    "support": "programmer.alihassan@gmail.com",
    "price": 199.99,
    "currency": "USD",
}
