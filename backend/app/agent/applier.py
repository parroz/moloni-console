"""Apply an ExtractedInvoice to Moloni: resolve subcategories (creating any missing),
match-or-create each product line, then create the supplier invoice. Sequential,
deterministic, yields typed progress events for the SSE stream.

All Moloni calls go through MoloniClient (the existing async client). No MCP."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator

from app.agent.prompts import parse_supplier_config, validate_supplier_config
from app.agent.schema import ExtractedInvoice
from app.config import Settings
from app.moloni_categories import fetch_categories_level
from app.moloni_client import MoloniAPIError, MoloniClient
from app.moloni_products import build_enable_stock_body

log = logging.getLogger("agent.applier")

# Small delay between Moloni writes — polite, avoids burst rate limits.
_INTER_CALL_SLEEP = 0.1

# Moloni rejects a product reference longer than this with ["4 reference"].
# Verified against the live catalogue: the longest stored reference is exactly 30.
MAX_REFERENCE_LEN = 30


async def _fetch_products_in_category(
    client: MoloniClient, company_id: int, category_id: int
) -> dict[str, Any]:
    """Fetch all products in a single category; return a ref_upper→product dict.
    Moloni's products/getAll filters reliably by category_id."""
    try:
        results = await client.post_all_pages(
            "products/getAll",
            {"company_id": company_id, "category_id": category_id},
        )
    except MoloniAPIError as e:
        log.warning("applier: products/getAll(cat=%s) failed: %s", category_id, e)
        return {}
    by_ref: dict[str, Any] = {}
    for p in results or []:
        ref = str(p.get("reference", "")).strip().upper()
        if ref:
            by_ref[ref] = p
    log.info("applier: fetched %d products from category %s", len(by_ref), category_id)
    return by_ref


async def _find_product_anywhere(
    client: MoloniClient, company_id: int, reference_upper: str
) -> dict[str, Any] | None:
    """Find a product by exact reference anywhere in the company.

    References are unique company-wide in Moloni, but a product may sit in a
    different category than the one derived from the invoice. `products/getAll`
    silently ignores a `reference` filter; `products/getBySearch` honours it
    (substring match), so we search and then require an exact match.
    """
    try:
        hits = await client.post(
            "products/getBySearch",
            {"company_id": company_id, "search": reference_upper},
        )
    except MoloniAPIError as e:
        log.warning("applier: getBySearch(%s) failed: %s", reference_upper, e)
        return None
    if not isinstance(hits, list):
        return None
    for p in hits:
        if str(p.get("reference", "")).strip().upper() == reference_upper:
            return p
    return None


def _moloni_error_detail(res: Any) -> str:
    """Human-readable reason from a failed Moloni write.

    Moloni reports validation failures as a LIST of "<code> <field>" strings
    (e.g. ["4 reference"]) rather than an error object, so a dict-only reader
    discards the reason entirely.
    """
    if isinstance(res, list) and res:
        parts = [str(x) for x in res]
        detail = "; ".join(parts)
        if any("reference" in p for p in parts):
            detail += (
                " — Moloni rejeitou a referência: ou já pertence a outro produto, "
                f"ou excede {MAX_REFERENCE_LEN} caracteres"
            )
        return detail
    if isinstance(res, dict):
        return str(res)
    return repr(res)


def _build_product_insert_body(
    company_id: int,
    *,
    reference: str,
    name: str,
    summary: str,
    price: float,
    category_id: int,
    unit_id: int,
    tax_id: int,
    tax_value: float,
) -> dict[str, Any]:
    """Body for products/insert. Stock tracking on, like the rest of the catalogue:
    the product starts at 0 and closing the supplier invoice in Moloni adds the
    received quantity. `at_product_category` "M" (mercadorias) matches the
    existing stock-tracked products."""
    return {
        "company_id": company_id,
        "category_id": category_id,
        "type": 1,
        "name": name,
        "summary": summary or "",
        "reference": reference,
        "ean": "",
        "price": price,
        "unit_id": unit_id,
        "has_stock": 1,
        "stock": 0,
        "minimum_stock": 0,
        "pos_favorite": 0,
        "at_product_category": "M",
        "exemption_reason": "",
        "taxes": [
            {
                "tax_id": tax_id,
                "value": tax_value,
                "order": 1,
                "cumulative": 0,
            }
        ],
        "suppliers": [],
        "properties": [],
    }


def _build_supplier_invoice_insert_body(
    company_id: int,
    extracted: ExtractedInvoice,
    *,
    line_product_ids: dict[str, int],
    defaults: dict[str, Any],
) -> dict[str, Any]:
    """Body for supplierInvoices/insert from the user-reviewed JSON + resolved product_ids.

    Taxed vs exempt is decided by `exemption_reason` in the supplier config:
    non-empty → VAT-exempt supplier (RAINS, American Vintage), no taxes on
    lines; empty → domestic supplier (Andre Costa / OSKLEN), apply tax_id at
    tax_value % on each line. Discounts (per-line and header-level) come
    straight from the extracted invoice.
    """
    exemption_reason = str(defaults.get("exemption_reason") or "").strip()
    if exemption_reason:
        line_taxes: list[dict[str, Any]] = []
        line_exemption = exemption_reason
    else:
        line_taxes = [
            {
                "tax_id": int(defaults["tax_id"]),
                "value": float(defaults.get("tax_value", 23)),
                "order": 1,
                "cumulative": 0,
            }
        ]
        line_exemption = ""

    products: list[dict[str, Any]] = []
    for i, line in enumerate(extracted.lines):
        pid = line_product_ids.get(line.reference)
        if not pid:
            continue
        products.append(
            {
                "product_id": pid,
                "name": line.name,
                "summary": line.summary or line.name,
                "qty": float(line.qty),
                "price": float(line.unit_cost),
                "discount": float(line.discount_pct or 0),
                "deduction_id": 0,
                "order": i,
                "exemption_reason": line_exemption,
                "warehouse_id": 0,
                "taxes": list(line_taxes),
            }
        )

    body = {
        "company_id": company_id,
        "date": extracted.header.date,
        "expiration_date": extracted.header.expiration_date or extracted.header.date,
        "maturity_date_id": int(defaults.get("maturity_date_id", 0)),
        "document_set_id": int(defaults.get("document_set_id", 0)),
        "supplier_id": int(defaults["supplier_id"]),
        "our_reference": "",
        "your_reference": extracted.header.invoice_number,
        "financial_discount": float(extracted.header.invoice_discount_pct or 0),
        "special_discount": 0,
        "notes": "",
        "status": 0,
        "products": products,
        "delivery_method_id": int(defaults.get("delivery_method_id", 0)),
        "delivery_datetime": f"{extracted.header.date} 00:00:00",
    }
    return body


async def apply_invoice(
    extracted: ExtractedInvoice,
    client: MoloniClient,
    settings: Settings,
) -> AsyncIterator[dict[str, Any]]:
    """Yield a stream of dict events. Caller wraps as SSE."""
    company_id = settings.moloni_company_id
    supplier_slug = extracted.supplier.slug

    yield {"type": "started"}

    try:
        config = parse_supplier_config(supplier_slug)
    except FileNotFoundError:
        yield {
            "type": "invoice_error",
            "message": (
                f"No supplier rules found for slug {supplier_slug!r}. "
                "Save them via Fornecedores IA first."
            ),
        }
        yield {"type": "done"}
        return

    missing = validate_supplier_config(config)
    if missing:
        yield {
            "type": "invoice_error",
            "message": (
                f"Supplier rules ({supplier_slug}) missing or invalid in the "
                f"'## Moloni Configuration' section: {', '.join(missing)}."
            ),
        }
        yield {"type": "done"}
        return

    parent_cat: int = config["parent_category_id"]
    defaults: dict[str, Any] = config

    # ── Step 1: resolve subcategories. Build name→id map, create missing.
    try:
        subcats = await fetch_categories_level(client, company_id, parent_cat)
    except MoloniAPIError as e:
        yield {"type": "invoice_error", "message": f"Failed to list subcategories: {e}"}
        yield {"type": "done"}
        return

    by_name = {str(c.get("name", "")).strip().upper(): int(c["category_id"]) for c in subcats or []}

    needed = sorted({line.subcategory_name.strip().upper() for line in extracted.lines if line.subcategory_name})
    missing = [name for name in needed if name not in by_name]

    yield {"type": "subcategory_lookup", "needs_creation": missing}

    for name in missing:
        try:
            res = await client.post(
                "productCategories/insert",
                {
                    "company_id": company_id,
                    "parent_id": parent_cat,
                    "name": name,
                    "description": "",
                    "pos_enabled": 1,
                },
            )
            new_id = int(res.get("category_id", 0)) if isinstance(res, dict) else 0
            if not new_id:
                yield {"type": "invoice_error", "message": f"Subcategory create returned no id: {name}"}
                yield {"type": "done"}
                return
            by_name[name] = new_id
            yield {"type": "subcategory_created", "name": name, "category_id": new_id}
            await asyncio.sleep(_INTER_CALL_SLEEP)
        except MoloniAPIError as e:
            yield {"type": "invoice_error", "message": f"Subcategory {name} create failed: {e}"}
            yield {"type": "done"}
            return

    # ── Step 2 & 3: per line — look up by reference, create if missing.
    # Two-stage lookup, because a reference is unique COMPANY-WIDE in Moloni but a
    # product does not necessarily live in the subcategory we derived for it:
    #   1. bulk per-subcategory fetch (cheap once cached, covers the common case)
    #   2. company-wide search by reference, for products filed under some other
    #      category. Without this, such a product is invisible here and we fall
    #      through to insert, which Moloni rejects as a duplicate reference.
    cat_cache: dict[int, dict[str, Any]] = {}  # category_id → {ref_upper: product}
    line_product_ids: dict[str, int] = {}

    for line in extracted.lines:
        ref_key = line.reference.strip().upper()
        cat_id = by_name.get(line.subcategory_name.strip().upper(), parent_cat)

        if cat_id not in cat_cache:
            cat_cache[cat_id] = await _fetch_products_in_category(client, company_id, cat_id)
            await asyncio.sleep(_INTER_CALL_SLEEP)

        match = cat_cache[cat_id].get(ref_key)

        if not match:
            match = await _find_product_anywhere(client, company_id, ref_key)
            if match:
                await asyncio.sleep(_INTER_CALL_SLEEP)

        if match:
            pid = int(match["product_id"])
            line_product_ids[line.reference] = pid
            yield {"type": "line_matched", "reference": line.reference, "product_id": pid}
            if int(match.get("has_stock") or 0) != 1:
                # Products created 2026-05-03..2026-11-07 don't track stock: closing the invoice
                # would not add the received quantity. Turn tracking on, every other field kept.
                try:
                    full = await client.post("products/getOne", {"company_id": company_id, "product_id": pid})
                    res = await client.post("products/update", build_enable_stock_body(company_id, full))
                    if isinstance(res, dict) and res.get("valid"):
                        match["has_stock"] = 1
                        yield {"type": "line_tracking_enabled", "reference": line.reference, "product_id": pid}
                    else:
                        yield {"type": "line_error", "reference": line.reference,
                               "message": f"não consegui ligar o controlo de stock: {_moloni_error_detail(res)}"}
                    await asyncio.sleep(_INTER_CALL_SLEEP)
                except (MoloniAPIError, KeyError, TypeError, ValueError) as e:
                    yield {"type": "line_error", "reference": line.reference,
                           "message": f"não consegui ligar o controlo de stock: {e}"}
            continue

        if len(line.reference) > MAX_REFERENCE_LEN:
            yield {
                "type": "line_error",
                "reference": line.reference,
                "message": (
                    f"referência tem {len(line.reference)} caracteres, o máximo do "
                    f"Moloni é {MAX_REFERENCE_LEN} — encurta-a na tabela de revisão "
                    "antes de aplicar"
                ),
            }
            continue

        yield {"type": "line_creating", "reference": line.reference}
        cat_id = by_name.get(line.subcategory_name.strip().upper(), parent_cat)
        body = _build_product_insert_body(
            company_id,
            reference=line.reference,
            name=line.name,
            summary=line.summary or line.name,
            price=float(line.moloni_price_no_vat or 0.0),
            category_id=cat_id,
            unit_id=int(defaults.get("unit_id", 0)),
            tax_id=int(defaults.get("tax_id", 0)),
            tax_value=float(defaults.get("tax_value", 23)),
        )
        try:
            res = await client.post("products/insert", body)
            new_pid = int(res.get("product_id", 0)) if isinstance(res, dict) else 0
            if not new_pid:
                yield {
                    "type": "line_error",
                    "reference": line.reference,
                    "message": f"products/insert falhou: {_moloni_error_detail(res)}",
                }
                continue
            line_product_ids[line.reference] = new_pid
            # Update cache so a duplicate reference later in the same invoice hits the match path
            cat_cache.setdefault(cat_id, {})[ref_key] = res
            yield {"type": "line_created", "reference": line.reference, "product_id": new_pid}
            await asyncio.sleep(_INTER_CALL_SLEEP)
        except MoloniAPIError as e:
            yield {"type": "line_error", "reference": line.reference, "message": str(e)}

    # ── Check: every product of the invoice must track stock, or closing it adds nothing.
    seen_pids: set[int] = set()
    for ref, pid in line_product_ids.items():
        if pid in seen_pids:
            continue
        seen_pids.add(pid)
        try:
            p = await client.post("products/getOne", {"company_id": company_id, "product_id": pid})
            ok = isinstance(p, dict) and int(p.get("has_stock") or 0) == 1
        except MoloniAPIError:
            ok = False
        if not ok:
            yield {"type": "line_error", "reference": ref,
                   "message": "o artigo continua sem controlo de stock (has_stock 0): fechar a fatura não "
                              "lhe soma stock — corre stock-tracking"}

    # ── Step 4: create supplier invoice if all lines have a product_id.
    failed_lines = [l for l in extracted.lines if l.reference not in line_product_ids]
    if failed_lines:
        yield {
            "type": "invoice_error",
            "message": f"{len(failed_lines)} line(s) without product_id; not creating invoice.",
        }
        yield {"type": "done"}
        return

    yield {"type": "invoice_creating"}
    body = _build_supplier_invoice_insert_body(
        company_id, extracted, line_product_ids=line_product_ids, defaults=defaults
    )
    try:
        res = await client.post("supplierInvoices/insert", body)
        if isinstance(res, dict) and res.get("valid") and res.get("document_id"):
            yield {"type": "invoice_created", "document_id": int(res["document_id"])}
        else:
            yield {"type": "invoice_error", "message": f"Moloni response: {res!r}"}
    except MoloniAPIError as e:
        yield {"type": "invoice_error", "message": str(e)}

    yield {"type": "done"}
