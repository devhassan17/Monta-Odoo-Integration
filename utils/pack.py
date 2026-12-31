# -*- coding: utf-8 -*-
"""
Pack / kit expansion helpers
- Prefer phantom BoM on the variant
- Fall back to OCA product_pack
- Recursively flatten packs until only leaf (non-pack) products remain
"""
from typing import List, Tuple
import logging

_logger = logging.getLogger(__name__)


def _find_phantom_bom_for_variant(env, variant, company_id):
    """Return a phantom mrp.bom for the given variant (or False)."""
    Bom = env['mrp.bom']
    bom = False
    try:
        bom = Bom._bom_find(product=variant, company_id=company_id)
    except TypeError:
        bom = False
    except Exception as e:
        _logger.debug("[Monta] _bom_find failed for %s: %s", getattr(variant, 'display_name', variant.id), e)
    if bom and getattr(bom, 'type', None) == 'phantom':
        return bom
    # explicit search template-level phantom with variant preferred
    return Bom.search([
        ('product_tmpl_id', '=', variant.product_tmpl_id.id),
        ('type', '=', 'phantom'),
        '|', ('product_id', '=', variant.id), ('product_id', '=', False),
        '|', ('company_id', '=', company_id), ('company_id', '=', False),
    ], order='product_id desc', limit=1)


def _convert_qty_to_product_uom(product, qty, src_uom) -> float:
    """Convert qty from src_uom into product.uom_id without premature rounding."""
    qty_f = float(qty or 0.0)
    prod_uom = getattr(product, "uom_id", False)
    if (
        src_uom
        and prod_uom
        and getattr(src_uom, "id", None)
        and getattr(prod_uom, "id", None)
        and src_uom.id != prod_uom.id
        and hasattr(src_uom, "_compute_quantity")
    ):
        return float(src_uom._compute_quantity(qty_f, prod_uom, round=False))
    return qty_f


def _explode_bom(env, variant, qty, company_id, convert_uom=False) -> List[Tuple[object, float]]:
    """Explode phantom BoM for this variant; avoid self-references; fallback to raw lines."""
    comps: List[Tuple[object, float]] = []
    bom = _find_phantom_bom_for_variant(env, variant, company_id)
    if not bom or getattr(bom, 'type', None) != 'phantom':
        return comps

    bom_input_qty = float(qty or 0.0)
    if convert_uom:
        var_uom = getattr(variant, "uom_id", False)
        bom_uom = getattr(bom, "product_uom_id", False)
        if (
            var_uom
            and bom_uom
            and getattr(var_uom, "id", None)
            and getattr(bom_uom, "id", None)
            and var_uom.id != bom_uom.id
            and hasattr(var_uom, "_compute_quantity")
        ):
            bom_input_qty = float(var_uom._compute_quantity(bom_input_qty, bom_uom, round=False))

    try:
        lines, _ops = bom.explode(variant, bom_input_qty, picking_type=False)
        for bl, data in lines:
            p = bl.product_id
            q = data.get('qty', 0.0)
            if p and q and p.id != variant.id:
                qf = float(q)
                if convert_uom:
                    qf = _convert_qty_to_product_uom(p, qf, getattr(bl, "product_uom_id", False))
                comps.append((p, qf))
    except Exception as e:
        _logger.error("[Monta Pack] explode failed for %s: %s", getattr(variant, 'display_name', variant.id), e)
    if not comps:
        bom_base_qty = float(getattr(bom, "product_qty", 1.0) or 1.0)
        factor = (bom_input_qty / bom_base_qty) if (convert_uom and bom_base_qty > 0) else float(qty or 1.0)
        for bl in bom.bom_line_ids:
            p = bl.product_id
            q = (bl.product_qty or 0.0) * factor
            if p and q and p.id != variant.id:
                qf = float(q)
                if convert_uom:
                    qf = _convert_qty_to_product_uom(p, qf, getattr(bl, "product_uom_id", False))
                comps.append((p, qf))
    return comps


def _extract_oca_pack_lines(owner):
    for name in ('pack_line_ids', 'pack_lines', 'pack_line_ids_variant'):
        lines = getattr(owner, name, False)
        if lines:
            return list(lines)
    return []


def _oca_components(product, qty, convert_uom=False) -> List[Tuple[object, float]]:
    comps: List[Tuple[object, float]] = []
    lines = _extract_oca_pack_lines(product.product_tmpl_id) or _extract_oca_pack_lines(product)
    for line in lines:
        c = getattr(line, 'product_id', False) or getattr(line, 'item_id', False)
        q = (getattr(line, 'qty', 0.0) or getattr(line, 'quantity', 0.0) or
             getattr(line, 'product_qty', 0.0) or getattr(line, 'uom_qty', 0.0) or 0.0)
        if c and q:
            qf = float(q) * float(qty or 1.0)
            if convert_uom:
                line_uom = getattr(line, "product_uom_id", False) or getattr(line, "uom_id", False)
                qf = _convert_qty_to_product_uom(c, qf, line_uom)
            comps.append((c, qf))
    return comps


def is_pack_like(env, product, company_id) -> bool:
    """Heuristic: has OCA pack lines or phantom BoM."""
    if getattr(product.product_tmpl_id, 'pack_line_ids', False) or getattr(product, 'pack_line_ids', False):
        return True
    return bool(_find_phantom_bom_for_variant(env, product, company_id))


def get_pack_components(env, company_id, product, qty, convert_uom=False) -> List[Tuple[object, float]]:
    """Try phantom BoM first, then OCA product_pack."""
    comps = _explode_bom(env, product, qty, company_id, convert_uom=convert_uom)
    return comps or _oca_components(product, qty, convert_uom=convert_uom)


def expand_to_leaf_components(env, company_id, product, qty, depth=0, seen=None, convert_uom=False) -> List[Tuple[object, float]]:
    """
    Recursively flatten packs until only non-pack (leaf) products remain.
    We NEVER return the pack itself as a leaf.
    Only protects against cycles in the parent/ancestor chain (sibling lines
    referencing the same product are all kept).
    """
    ancestors = frozenset(seen) if seen is not None else frozenset()
    key = (product._name, product.id)
    if key in ancestors or depth > 8:
        _logger.warning("[Monta Pack] recursion stop for %s", getattr(product, 'display_name', product.id))
        return []

    if not is_pack_like(env, product, company_id):
        return [(product, float(qty or 0.0))]

    child_ancestors = ancestors | {key}
    leaves: List[Tuple[object, float]] = []
    for c, q in get_pack_components(env, company_id, product, qty, convert_uom=convert_uom):
        if c.id == product.id:
            continue
        leaves.extend(
            expand_to_leaf_components(
                env,
                company_id,
                c,
                q,
                depth + 1,
                child_ancestors,
                convert_uom=convert_uom,
            )
        )
    return leaves
