# -*- coding: utf-8 -*-
try:
    import odoo as _odoo  # noqa: F401
    _HAS_REAL_ODOO = hasattr(_odoo, "release")
except ImportError:
    _HAS_REAL_ODOO = False

if _HAS_REAL_ODOO:
    from . import test_bun_and_stock_drift
from . import test_step1_parcel_status
from . import test_step2_no_double_renewals
from . import test_step3_done_and_cancel
from . import test_step4_paid_renewals
from . import test_step5_errors_and_retries
from . import test_step6_returned_parcels
from . import test_step7_address_and_house_number
from . import test_step8_remove_pickup_points
from . import test_step9_lot_tracking_and_logs
from . import test_step10_weight_and_order_changes
from . import test_step11_stock_and_bundles
from . import test_step12_removed_products


