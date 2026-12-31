/** @odoo-module **/

function csrfToken() {
    return (window.odoo && odoo.csrf_token) || '';
}

async function rpc(route, params) {
    const res = await fetch(route, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': csrfToken(),
        },
        body: JSON.stringify({ jsonrpc: '2.0', method: 'call', id: 1, params }),
    });
    const data = await res.json();
    return data.result;
}

function initMontaDeliverySpeed() {
    const speedContainer = document.querySelector('.monta-delivery-speed-container');
    if (!speedContainer) return;

    // Prevent Odoo checkout card-click bubbling inside our delivery speed section
    speedContainer.addEventListener('click', e => e.stopPropagation());

    function showLoading(show) {
        speedContainer.classList.toggle('opacity-50', Boolean(show));
        speedContainer.querySelectorAll('input.monta-delivery-radio').forEach(r => {
            r.disabled = Boolean(show);
        });
    }

    // ── Delivery Speed: card click → check radio ──
    speedContainer.querySelectorAll('.monta-delivery-card').forEach(row => {
        row.addEventListener('click', e => {
            if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'LABEL')) return;
            const radio = row.querySelector('input.monta-delivery-radio');
            if (radio && !radio.disabled && !radio.checked) {
                radio.checked = true;
                radio.dispatchEvent(new Event('change', { bubbles: true }));
            }
        });
    });

    // ── Delivery Speed: radio change → call backend ──
    speedContainer.querySelectorAll('input.monta-delivery-radio').forEach(radio => {
        radio.addEventListener('change', async () => {
            if (!radio.checked) return;
            const selectedType = radio.value;

            // Sync active class immediately for visual feedback
            speedContainer.querySelectorAll('.monta-delivery-card').forEach(row => {
                const r = row.querySelector('input[type="radio"]');
                row.classList.toggle('monta-delivery-card--active', r === radio);
            });

            showLoading(true);
            try {
                const res = await rpc('/shop/monta/select_delivery_type', { delivery_type: selectedType });
                if (res && res.status === 'success') {
                    window.location.reload();
                } else {
                    showLoading(false);
                }
            } catch (e) {
                showLoading(false);
                console.error('Failed to set delivery type:', e);
            }
        });
    });
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initMontaDeliverySpeed);
} else {
    initMontaDeliverySpeed();
}

/**
 * CRITICAL: Our custom inputs sit inside Odoo's checkout <form>.
 * Submitting the form with names like "monta_delivery_speed"
 * causes Odoo's controller to throw an error, blocking order confirmation.
 * Fix: strip the name attribute from our inputs just before form submit.
 */
(function preventMontaFieldsFromBeingSubmitted() {
    const MONTA_SELECTORS = [
        'input.monta-delivery-radio',
    ];

    function stripMontaNames(form) {
        MONTA_SELECTORS.forEach(sel => {
            form.querySelectorAll(sel).forEach(el => {
                el.removeAttribute('name');
                if (el.tagName === 'INPUT' || el.tagName === 'SELECT') {
                    el.disabled = true;
                }
            });
        });
    }

    function attachToForms() {
        document.querySelectorAll('form').forEach(form => {
            if (form._montaSubmitBound) return;
            form._montaSubmitBound = true;
            form.addEventListener('submit', () => {
                stripMontaNames(form);
            }, true); // capture phase — before Odoo's submit handlers
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', attachToForms);
    } else {
        attachToForms();
    }
})();
