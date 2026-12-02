"""Moloni writes outside the invoice pipeline: loose products, stock entries, and
fixing or deleting a supplier-invoice draft that is not closed yet.

Every function takes `dry_run`: it validates everything and returns what it would do,
without writing. Hava runs the dry run first, shows it to the team, and only runs the
real thing after a clear "sim" in the group.

All checks happen before the first write, so a bad line refuses the whole batch."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.agent.applier import MAX_REFERENCE_LEN, _build_product_insert_body, _moloni_error_detail
from app.moloni_categories import fetch_categories_level
from app.moloni_client import MoloniClient
from app.moloni_invoices import build_supplier_invoice_update
from app.moloni_products import build_enable_stock_body, build_product_resend_body, product_vat_rate

LISBON = ZoneInfo("Europe/Lisbon")
UNIT_ID = 2104808  # "Unidade", used by the whole catalogue
TAXES = {23.0: 2537703, 13.0: 2537713, 6.0: 2537708}  # IVA Normal / Intermédio / Reduzido
MAX_BATCH = 100
# Header fields of a draft Hava may change. `status` is not here: closing stays in Moloni.
DRAFT_HEADER_FIELDS = {"date", "expiration_date", "supplier_id", "your_reference", "our_reference",
                       "notes", "financial_discount", "maturity_date_id"}
DRAFT_LINE_FIELDS = {"qty", "price", "discount", "name", "summary"}


# Not merchandise: top categories and generic till references that must never track stock.
NON_MERCH_CATEGORIES = {"alojamento", "portes", "vale", "carro", "#-1"}
GENERIC_REFS = {"roupa/acessorios", "acessorios", "roupa"}
PRODUCT_TYPES = {1: "produto", 2: "serviço", 3: "outro"}


class CatalogueError(Exception):
    pass


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", str(text).strip().lower()) if not unicodedata.combining(c))


class Categories:
    """Category paths, read once per category id."""

    def __init__(self, m: MoloniClient, cid: int):
        self.m, self.cid, self._c = m, cid, {}

    async def get(self, cat_id: int) -> dict[str, Any]:
        if cat_id not in self._c:
            c = await self.m.post("productCategories/getOne", {"company_id": self.cid, "category_id": cat_id})
            self._c[cat_id] = c if isinstance(c, dict) and c.get("category_id") else {}
        return self._c[cat_id]

    async def path(self, cat_id: int) -> list[str]:
        names: list[str] = []
        while cat_id and len(names) < 10:
            c = await self.get(cat_id)
            names.insert(0, str(c.get("name") or f"#{cat_id}"))
            cat_id = int(c.get("parent_id") or 0)
        return names

    async def kind(self, p: dict[str, Any]) -> tuple[str, str]:
        """(kind, why): "mercadoria", or "serviço"/"não mercadoria" with the reason."""
        t = int(p.get("type") or 1)
        if t == 2 or (p.get("at_product_category") or "") in ("S", "T"):
            return "serviço", f"tipo {PRODUCT_TYPES.get(t, t)}, at_product_category {p.get('at_product_category')!r}"
        if fold(p.get("reference", "")) in GENERIC_REFS:
            return "não mercadoria", "referência genérica de caixa"
        top = (await self.path(int(p.get("category_id") or 0)) or [""])[0]
        if fold(top) in NON_MERCH_CATEGORIES:
            return "não mercadoria", f"categoria {top}"
        return "mercadoria", ""


def _tax_rate(raw: Any) -> float:
    s = str(raw if raw is not None else "23").strip().rstrip("%").replace(",", ".")
    try:
        rate = float(s)
    except ValueError:
        raise CatalogueError(f"tax {raw!r} is not a rate like \"23%\"") from None
    if rate not in TAXES:
        raise CatalogueError(f"tax {raw!r}: only 23%, 13% or 6% (exempt products are not supported here)")
    return rate


async def find_by_reference(m: MoloniClient, cid: int, reference: str) -> dict[str, Any] | None:
    hits = await m.post("products/getByReference", {"company_id": cid, "reference": reference, "exact": 1})
    for p in hits if isinstance(hits, list) else []:
        if str(p.get("reference", "")).strip().upper() == reference.strip().upper():
            return p
    return None


def _product_out(p: dict[str, Any]) -> dict[str, Any]:
    price = float(p.get("price") or 0)
    # On a product, a tax's `value` is the euro amount; the rate is in tax.value.
    vat = sum(float(t.get("value") or 0) for t in p.get("taxes") or [])
    return {
        "product_id": int(p["product_id"]),
        "reference": p.get("reference", ""),
        "name": p.get("name", ""),
        "category_id": int(p.get("category_id") or 0),
        "price_no_vat": price,
        "pvp_with_vat": round(price + vat, 2),
        "has_stock": int(p.get("has_stock") or 0) == 1,
        "stock": float(p.get("stock") or 0),
    }


# ── create-product ─────────────────────────────────────────────────────────────

def _product_spec(raw: Any, n: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise CatalogueError(f"product {n}: must be an object")
    ref = str(raw.get("reference") or "").strip()
    name = str(raw.get("name") or "").strip()
    if not ref or not name:
        raise CatalogueError(f"product {n}: reference and name are required")
    if len(ref) > MAX_REFERENCE_LEN:
        raise CatalogueError(f"product {n} ({ref}): reference longer than {MAX_REFERENCE_LEN} characters")
    try:
        cat = int(raw.get("category_id"))
        pvp = float(str(raw.get("pvp_with_vat")).replace(",", "."))
    except (TypeError, ValueError):
        raise CatalogueError(f"product {n} ({ref}): category_id and pvp_with_vat must be numbers") from None
    if pvp <= 0:
        raise CatalogueError(f"product {n} ({ref}): pvp_with_vat must be > 0")
    rate = _tax_rate(raw.get("tax"))
    if raw.get("has_stock", True) is not True:
        raise CatalogueError(f"product {n} ({ref}): products are always created with stock tracking "
                             "(has_stock true); leave has_stock out")
    price = round(pvp / (1 + rate / 100), 4)
    return {
        "reference": ref,
        "name": name,
        "summary": str(raw.get("summary") or "").strip(),
        "ean": str(raw.get("ean") or "").strip(),
        "category_id": cat,
        "subcategory_name": str(raw.get("subcategory_name") or "").strip().upper(),
        "pvp_with_vat": pvp,
        "tax": rate,
        "has_stock": True,
        "price_no_vat": price,
        "pvp_check": round(price * (1 + rate / 100), 2),
    }


async def create_products(m: MoloniClient, cid: int, items: list[Any], *, dry_run: bool) -> dict[str, Any]:
    if not items:
        raise CatalogueError("nothing to create: send one product or a list")
    if len(items) > MAX_BATCH:
        raise CatalogueError(f"at most {MAX_BATCH} products at a time")
    specs = [_product_spec(raw, i + 1) for i, raw in enumerate(items)]
    seen: set[str] = set()
    for s in specs:
        key = s["reference"].upper()
        if key in seen:
            raise CatalogueError(f"reference {s['reference']} appears twice in the list")
        seen.add(key)

    # Categories: the parent must exist; a subcategory is found by name or created under it.
    cats: dict[int, dict[str, Any]] = {}
    subcats: dict[int, dict[str, int]] = {}
    for cat_id in sorted({s["category_id"] for s in specs}):
        c = await m.post("productCategories/getOne", {"company_id": cid, "category_id": cat_id})
        if not isinstance(c, dict) or not c.get("category_id"):
            raise CatalogueError(f"category {cat_id} does not exist in Moloni")
        cats[cat_id] = c
        subcats[cat_id] = {
            str(x.get("name", "")).strip().upper(): int(x["category_id"])
            for x in await fetch_categories_level(m, cid, cat_id) or []
        }

    results: list[dict[str, Any]] = []
    to_create: list[dict[str, Any]] = []
    for s in specs:
        existing = await find_by_reference(m, cid, s["reference"])
        if existing:
            results.append({"reference": s["reference"], "created": False,
                            "reason": "reference already exists", "existing": _product_out(existing)})
        else:
            to_create.append(s)

    new_subcats = sorted({(s["category_id"], s["subcategory_name"]) for s in to_create
                          if s["subcategory_name"] and s["subcategory_name"] not in subcats[s["category_id"]]})

    def plan(s: dict[str, Any]) -> dict[str, Any]:
        parent = cats[s["category_id"]]["name"]
        return {
            "reference": s["reference"], "name": s["name"],
            "category": f"{parent} / {s['subcategory_name']}" if s["subcategory_name"] else parent,
            "price_no_vat": s["price_no_vat"], "tax": f"{s['tax']:g}%",
            "pvp_with_vat": s["pvp_with_vat"], "pvp_check": s["pvp_check"], "has_stock": s["has_stock"],
        }

    if dry_run:
        return {
            "dry_run": True,
            "would_create": [plan(s) for s in to_create],
            "would_create_subcategories": [f"{cats[c]['name']} / {n}" for c, n in new_subcats],
            "refused": results,
        }

    for cat_id, sub in new_subcats:
        res = await m.post("productCategories/insert", {"company_id": cid, "parent_id": cat_id, "name": sub,
                                                       "description": "", "pos_enabled": 1})
        new_id = int(res.get("category_id", 0)) if isinstance(res, dict) else 0
        if not new_id:
            raise CatalogueError(f"Moloni did not create subcategory {sub}: {_moloni_error_detail(res)}")
        subcats[cat_id][sub] = new_id

    for s in to_create:
        target = subcats[s["category_id"]].get(s["subcategory_name"], s["category_id"])
        body = _build_product_insert_body(
            cid, reference=s["reference"], name=s["name"], summary=s["summary"], price=s["price_no_vat"],
            category_id=target, unit_id=UNIT_ID, tax_id=TAXES[s["tax"]], tax_value=s["tax"],
        )
        body["ean"] = s["ean"]
        body["has_stock"] = 1  # always: products without stock tracking can't take stock movements
        try:
            res = await m.post("products/insert", body)
        except Exception as e:  # noqa: BLE001 — report per product, keep going
            res = str(e)
        pid = int(res.get("product_id", 0)) if isinstance(res, dict) else 0
        if pid:
            results.append({"created": True, "product_id": pid, **plan(s)})
        else:
            results.append({"reference": s["reference"], "created": False,
                            "reason": f"Moloni refused: {_moloni_error_detail(res)}"})
    return {
        "dry_run": False,
        "created": sum(1 for r in results if r.get("created")),
        "subcategories_created": [f"{cats[c]['name']} / {n}" for c, n in new_subcats],
        "products": results,
    }


# ── stock-adjust ───────────────────────────────────────────────────────────────

EXIT_TYPES = {"saida_inventario": "Saída de inventário", "nota_quebra": "Nota de quebra"}


async def _check_lines(m: MoloniClient, cid: int, lines: Any, what: str) -> list[tuple[dict[str, Any], float]]:
    """Every line checked before any write: reference exists, tracks stock, whole qty > 0, no repeats."""
    if not isinstance(lines, list) or not lines:
        raise CatalogueError('"lines" must be a list like [{"reference": "...", "qty": 1}]')
    if len(lines) > MAX_BATCH:
        raise CatalogueError(f"at most {MAX_BATCH} lines at a time")
    checked: list[tuple[dict[str, Any], float]] = []
    seen: set[str] = set()
    for n, ln in enumerate(lines, 1):
        ln = ln if isinstance(ln, dict) else {}
        ref = str(ln.get("reference") or "").strip()
        if not ref:
            raise CatalogueError(f"line {n}: reference is required")
        try:
            qty = float(str(ln.get("qty")).replace(",", "."))
        except ValueError:
            raise CatalogueError(f"line {n} ({ref}): qty must be a number") from None
        if qty <= 0 or qty != int(qty):
            raise CatalogueError(f"line {n} ({ref}): qty must be a whole number > 0 ({what})")
        if ref.upper() in seen:
            raise CatalogueError(f"reference {ref} appears twice")
        seen.add(ref.upper())
        p = await find_by_reference(m, cid, ref)
        if not p:
            raise CatalogueError(f"line {n}: reference {ref} does not exist in Moloni")
        if int(p.get("has_stock") or 0) != 1:
            raise CatalogueError(f"{p.get('reference') or ref} does not track stock: run stock-tracking first")
        checked.append((p, qty))
    return checked


async def _move(m: MoloniClient, cid: int, checked: list[tuple[dict[str, Any], float]], sign: int,
                notes: str, *, dry_run: bool) -> tuple[str, list[dict[str, Any]]]:
    when = datetime.now(LISBON).strftime("%Y-%m-%d %H:%M:%S")
    out: list[dict[str, Any]] = []
    for p, qty in checked:
        before = float(p.get("stock") or 0)
        row: dict[str, Any] = {"reference": p["reference"], "name": p.get("name", ""), "qty": qty,
                               "stock_before": before}
        if dry_run:
            row["stock_after"] = before + sign * qty
        else:
            res = await m.post("productStocks/insert", {
                "company_id": cid, "product_id": int(p["product_id"]), "movement_date": when,
                "qty": sign * qty, "notes": notes,
            })
            if isinstance(res, dict) and res.get("valid"):
                row["movement_id"] = res.get("product_stock_id")
            else:
                row["error"] = f"Moloni refused: {_moloni_error_detail(res)}"
            after = await m.post("products/getOne", {"company_id": cid, "product_id": int(p["product_id"])})
            row["stock_after"] = float(after.get("stock") or 0) if isinstance(after, dict) else None
        out.append(row)
    return when, out


async def stock_adjust(m: MoloniClient, cid: int, body: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    notes = str(body.get("notes") or "").strip()
    if not notes:
        raise CatalogueError("notes are required (why the stock comes in, e.g. 'entrada Algarve Candle sem fatura')")
    checked = await _check_lines(m, cid, body.get("lines"), "only stock entries")
    when, out = await _move(m, cid, checked, +1, notes, dry_run=dry_run)
    return {"dry_run": dry_run, "date": when, "notes": notes, "lines": out}


async def stock_exit(m: MoloniClient, cid: int, body: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Stock out. The Moloni API has no "Saída de Inventário" / "Nota de Quebra" documents, so this is
    a manual stock movement with negative qty (how Moloni itself stores exits), and the type is written
    at the start of its notes. There is no document number: each line returns its movement_id."""
    kind = str(body.get("type") or "").strip()
    if kind not in EXIT_TYPES:
        raise CatalogueError(f'type must be one of {sorted(EXIT_TYPES)}')
    notes = str(body.get("notes") or "").strip()
    if not notes:
        raise CatalogueError("notes are required (why the stock goes out)")
    allow_negative = body.get("allow_negative", False)
    if not isinstance(allow_negative, bool):
        raise CatalogueError("allow_negative must be true or false")
    checked = await _check_lines(m, cid, body.get("lines"), "what goes out")
    short = [f"{p['reference']} (stock {float(p.get('stock') or 0):g}, sai {q:g})"
             for p, q in checked if float(p.get("stock") or 0) - q < 0]
    if short and not allow_negative:
        raise CatalogueError("stock would go below 0 for: " + ", ".join(short)
                             + ' — nothing written; send "allow_negative": true to force')
    full_notes = f"{EXIT_TYPES[kind]}: {notes}"
    when, out = await _move(m, cid, checked, -1, full_notes, dry_run=dry_run)
    for row in out:
        if row.get("stock_after") is not None and row["stock_after"] < 0:
            row["warning"] = "stock below 0"
    return {"dry_run": dry_run, "type": kind, "date": when, "notes": full_notes, "lines": out,
            "document": "none: the Moloni API has no inventory-exit/breakage documents; see movement_id per line"}


# ── stock-tracking ─────────────────────────────────────────────────────────────

_VOLATILE = {"has_stock", "at_product_category", "stock"}


def _fields(p: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in p.items() if k not in _VOLATILE}
    out["taxes"] = [{k: v for k, v in t.items() if k != "product_tax_id"} for t in p.get("taxes") or []]
    return out


async def _get_one(m: MoloniClient, cid: int, product_id: int) -> dict[str, Any]:
    p = await m.post("products/getOne", {"company_id": cid, "product_id": product_id})
    if not isinstance(p, dict) or not p.get("product_id"):
        raise CatalogueError(f"Moloni did not return product {product_id}: {_moloni_error_detail(p)}")
    return p


async def stock_tracking(m: MoloniClient, cid: int, body: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Turn stock tracking on (has_stock = 1) and optionally set the starting stock with a movement."""
    lines = body.get("lines")
    if not isinstance(lines, list) or not lines:
        raise CatalogueError('"lines" must be a list like [{"reference": "...", "qty": 1}] (qty optional)')
    if len(lines) > MAX_BATCH:
        raise CatalogueError(f"at most {MAX_BATCH} lines at a time")
    notes = str(body.get("notes") or "").strip()
    cats = Categories(m, cid)
    plan: list[tuple[dict[str, Any], int | None]] = []
    seen: set[str] = set()
    for n, ln in enumerate(lines, 1):
        ln = ln if isinstance(ln, dict) else {}
        ref = str(ln.get("reference") or "").strip()
        if not ref:
            raise CatalogueError(f"line {n}: reference is required")
        qty: int | None = None
        if ln.get("qty") is not None:
            try:
                q = float(str(ln["qty"]).replace(",", "."))
            except ValueError:
                raise CatalogueError(f"line {n} ({ref}): qty must be a whole number >= 0") from None
            if q < 0 or q != int(q):
                raise CatalogueError(f"line {n} ({ref}): qty must be a whole number >= 0")
            qty = int(q)
        if ref.upper() in seen:
            raise CatalogueError(f"reference {ref} appears twice")
        seen.add(ref.upper())
        p = await find_by_reference(m, cid, ref)
        if not p:
            raise CatalogueError(f"line {n}: reference {ref} does not exist in Moloni")
        stock = float(p.get("stock") or 0)
        kind, why = await cats.kind(p)
        if kind != "mercadoria":
            raise CatalogueError(f"{p['reference']} is not merchandise ({kind}: {why}): it never tracks stock")
        if int(p.get("has_stock") or 0) == 1 and qty is not None and qty != stock:
            raise CatalogueError(f"{p['reference']} already tracks stock (stock {stock:g}): "
                                 "use stock-adjust / stock-exit to change it")
        plan.append((p, qty))
    if not notes and any(q for p, q in plan if int(p.get("has_stock") or 0) != 1):
        raise CatalogueError("notes are required when a qty sets stock (why, e.g. 'contagem loja 2026-12-02')")

    when = datetime.now(LISBON).strftime("%Y-%m-%d %H:%M:%S")
    out: list[dict[str, Any]] = []
    for p, qty in plan:
        tracked = int(p.get("has_stock") or 0) == 1
        before = float(p.get("stock") or 0)
        row: dict[str, Any] = {"reference": p["reference"], "name": p.get("name", ""),
                               "has_stock_before": tracked, "stock_before": before}
        if tracked:
            row.update(has_stock_after=True, stock_after=before, unchanged="already tracks stock")
            out.append(row)
            continue
        move = (qty - before) if qty is not None else 0
        if dry_run:
            row.update(has_stock_after=True, stock_after=before + move)
            if not p.get("at_product_category"):
                row["at_product_category"] = '"" → "M" (Moloni needs it to track stock)'
            out.append(row)
            continue
        try:
            full = await _get_one(m, cid, int(p["product_id"]))
            res = await m.post("products/update", build_enable_stock_body(cid, full))
            if not (isinstance(res, dict) and res.get("valid")):
                raise CatalogueError(f"products/update refused: {_moloni_error_detail(res)}")
            after = await _get_one(m, cid, int(p["product_id"]))
            row["has_stock_after"] = int(after.get("has_stock") or 0) == 1
            if full.get("at_product_category") != after.get("at_product_category"):
                row["at_product_category"] = f'{full.get("at_product_category")!r} → {after.get("at_product_category")!r}'
            fa, fb = _fields(full), _fields(after)
            changed = sorted(k for k in set(fa) | set(fb) if fa.get(k) != fb.get(k))
            if changed:
                row["warning"] = f"other fields changed in Moloni: {', '.join(changed)}"
            stock_now = float(after.get("stock") or 0)
            if qty is not None and row["has_stock_after"] and qty != stock_now:
                mv = await m.post("productStocks/insert", {
                    "company_id": cid, "product_id": int(p["product_id"]), "movement_date": when,
                    "qty": qty - stock_now, "notes": notes,
                })
                if isinstance(mv, dict) and mv.get("valid"):
                    row["movement_id"] = mv.get("product_stock_id")
                else:
                    row["error"] = f"stock movement refused: {_moloni_error_detail(mv)}"
                stock_now = float((await _get_one(m, cid, int(p["product_id"]))).get("stock") or 0)
            row["stock_after"] = stock_now
        except Exception as e:  # noqa: BLE001 — report per line, keep going
            row["error"] = str(e)
        out.append(row)
    return {"dry_run": dry_run, "date": when, "notes": notes or None, "lines": out,
            ("would_enable" if dry_run else "enabled"): sum(1 for r in out if not r["has_stock_before"] and r.get("has_stock_after")
                           and "error" not in r)}


# ── product-update ─────────────────────────────────────────────────────────────

PRODUCT_UPDATE_FIELDS = {"reference", "pvp_with_vat", "name", "summary", "ean", "category_id", "subcategory_name"}


async def _ean_owner(m: MoloniClient, cid: int, ean: str) -> list[dict[str, Any]]:
    hits = await m.post("products/getByEAN", {"company_id": cid, "ean": ean})
    return [h for h in hits if str(h.get("ean", "")).strip() == ean] if isinstance(hits, list) else []


async def product_update(m: MoloniClient, cid: int, body: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Change PVP, name, summary, EAN or category of existing products; every other field is resent
    as it is. The whole list is checked before the first write."""
    lines = body.get("lines")
    if not isinstance(lines, list) or not lines:
        raise CatalogueError('"lines" must be a list like [{"reference": "...", "pvp_with_vat": 265}]')
    if len(lines) > MAX_BATCH:
        raise CatalogueError(f"at most {MAX_BATCH} lines at a time")
    notes = str(body.get("notes") or "").strip()
    if not notes:
        raise CatalogueError("notes are required (why the product changes)")
    cats = Categories(m, cid)
    seen_refs: set[str] = set()
    seen_eans: dict[str, str] = {}
    plans: list[dict[str, Any]] = []
    new_subcats: dict[tuple[int, str], str] = {}  # (parent id, name) → parent path
    for n, ln in enumerate(lines, 1):
        if not isinstance(ln, dict):
            raise CatalogueError(f"line {n}: must be an object")
        unknown = set(ln) - PRODUCT_UPDATE_FIELDS
        if unknown:
            raise CatalogueError(f"line {n}: unknown field(s) {sorted(unknown)}; allowed: "
                                 "pvp_with_vat, name, summary, ean, category_id, subcategory_name")
        ref = str(ln.get("reference") or "").strip()
        if not ref:
            raise CatalogueError(f"line {n}: reference is required")
        if ref.upper() in seen_refs:
            raise CatalogueError(f"reference {ref} appears twice")
        seen_refs.add(ref.upper())
        if len(ln) == 1:
            raise CatalogueError(f"line {n} ({ref}): nothing to change")
        if "category_id" in ln and "subcategory_name" in ln:
            raise CatalogueError(f"line {n} ({ref}): give category_id or subcategory_name, not both")
        hit = await find_by_reference(m, cid, ref)
        if not hit:
            raise CatalogueError(f"line {n}: reference {ref} does not exist in Moloni")
        full = await _get_one(m, cid, int(hit["product_id"]))
        ref = full["reference"]
        rate = product_vat_rate(full)
        cur_pvp = round(float(full.get("price") or 0) * (1 + rate / 100), 2)
        new: dict[str, Any] = {}
        plan: dict[str, Any] = {"full": full, "reference": ref, "name": full.get("name", ""), "changes": {}}
        if "pvp_with_vat" in ln:
            try:
                pvp = round(float(str(ln["pvp_with_vat"]).replace(",", ".")), 2)
            except ValueError:
                raise CatalogueError(f"line {n} ({ref}): pvp_with_vat must be a number") from None
            if pvp <= 0:
                raise CatalogueError(f"line {n} ({ref}): pvp_with_vat must be > 0")
            price = round(pvp / (1 + rate / 100), 4)
            plan["pvp_check"] = round(price * (1 + rate / 100), 2)
            plan["vat_rate"] = rate
            if pvp != cur_pvp:
                new["price"] = price
                plan["changes"]["pvp_with_vat"] = {"before": cur_pvp, "after": pvp}
                plan["changes"]["price_no_vat"] = {"before": float(full.get("price") or 0), "after": price}
        for f in ("name", "summary"):
            if f in ln:
                v = str(ln[f] if ln[f] is not None else "").strip()
                if f == "name" and not v:
                    raise CatalogueError(f"line {n} ({ref}): name can't be empty")
                if v != (full.get(f) or ""):
                    new[f] = v
                    plan["changes"][f] = {"before": full.get(f) or "", "after": v}
        if "ean" in ln:
            ean = str(ln["ean"] if ln["ean"] is not None else "").strip()
            if ean and not ean.isdigit():
                raise CatalogueError(f"line {n} ({ref}): ean must be digits only (or \"\" to clear it)")
            if ean:
                if ean in seen_eans:
                    raise CatalogueError(f"EAN {ean} appears twice ({seen_eans[ean]} and {ref})")
                seen_eans[ean] = ref
                others = [h for h in await _ean_owner(m, cid, ean) if int(h["product_id"]) != int(full["product_id"])]
                if others:
                    raise CatalogueError(f"line {n} ({ref}): EAN {ean} is already used by "
                                         + ", ".join(str(o.get("reference")) for o in others))
            if ean != (full.get("ean") or ""):
                new["ean"] = ean
                plan["changes"]["ean"] = {"before": full.get("ean") or "", "after": ean}
        cur_cat = int(full.get("category_id") or 0)
        cur_path = " / ".join(await cats.path(cur_cat))
        if "category_id" in ln:
            try:
                cat = int(ln["category_id"])
            except (TypeError, ValueError):
                raise CatalogueError(f"line {n} ({ref}): category_id must be a number") from None
            if not await cats.get(cat):
                raise CatalogueError(f"line {n} ({ref}): category {cat} does not exist in Moloni")
            if cat != cur_cat:
                new["category_id"] = cat
                plan["changes"]["category"] = {"before": cur_path, "after": " / ".join(await cats.path(cat))}
        if "subcategory_name" in ln:
            sub = str(ln["subcategory_name"] or "").strip().upper()
            if not sub:
                raise CatalogueError(f"line {n} ({ref}): subcategory_name is empty")
            c = await cats.get(cur_cat)
            parent = int(c.get("parent_id") or 0) or cur_cat
            existing = {str(x.get("name", "")).strip().upper(): int(x["category_id"])
                        for x in await fetch_categories_level(m, cid, parent) or []}
            parent_name = " / ".join(await cats.path(parent))
            if sub in existing:
                if existing[sub] != cur_cat:
                    new["category_id"] = existing[sub]
                    plan["changes"]["category"] = {"before": cur_path, "after": f"{parent_name} / {sub}"}
            else:
                new_subcats[(parent, sub)] = parent_name
                plan["new_subcategory"] = (parent, sub)
                plan["changes"]["category"] = {"before": cur_path, "after": f"{parent_name} / {sub} (nova)"}
        plan["new"] = new
        plans.append(plan)

    def out(pl: dict[str, Any]) -> dict[str, Any]:
        row = {"reference": pl["reference"], "name": pl["name"], "changes": pl["changes"]}
        if "pvp_check" in pl:
            row["pvp_check"] = pl["pvp_check"]
        if not pl["changes"]:
            row["unchanged"] = "already as asked"
        return row

    if dry_run:
        return {"dry_run": True, "notes": notes, "lines": [out(pl) for pl in plans],
                "would_create_subcategories": [f"{path} / {n}" for (_, n), path in new_subcats.items()]}

    created_subcats: dict[tuple[int, str], int] = {}
    for parent, sub in new_subcats:
        res = await m.post("productCategories/insert", {"company_id": cid, "parent_id": parent, "name": sub,
                                                       "description": "", "pos_enabled": 1})
        new_id = int(res.get("category_id", 0)) if isinstance(res, dict) else 0
        if not new_id:
            raise CatalogueError(f"Moloni did not create subcategory {sub}: {_moloni_error_detail(res)} — "
                                 "no product was changed")
        created_subcats[(parent, sub)] = new_id
    results = []
    for pl in plans:
        row = out(pl)
        if "new_subcategory" in pl:
            pl["new"]["category_id"] = created_subcats[pl["new_subcategory"]]
        if not pl["new"]:
            results.append(row)
            continue
        try:
            full = await _get_one(m, cid, int(pl["full"]["product_id"]))
            res = await m.post("products/update", build_product_resend_body(cid, full, **pl["new"]))
            if not (isinstance(res, dict) and res.get("valid")):
                raise CatalogueError(f"products/update refused: {_moloni_error_detail(res)}")
            after = await _get_one(m, cid, int(full["product_id"]))
            row["updated"] = True
            expect = set(pl["new"]) | {"category"}
            fa, fb = _fields(full), _fields(after)
            other = sorted(k for k in set(fa) | set(fb) if k not in expect and k != "taxes" and fa.get(k) != fb.get(k))
            if [(t["tax_id"], t["tax"]["value"]) for t in full.get("taxes") or []] != \
                    [(t["tax_id"], t["tax"]["value"]) for t in after.get("taxes") or []]:
                other.append("taxes")
            if other:
                row["warning"] = f"other fields changed in Moloni: {', '.join(other)}"
            rate = product_vat_rate(after)
            row["after"] = {"pvp_with_vat": round(float(after.get("price") or 0) * (1 + rate / 100), 2),
                            "name": after.get("name"), "summary": after.get("summary"), "ean": after.get("ean"),
                            "category": " / ".join(await cats.path(int(after.get("category_id") or 0)))}
        except Exception as e:  # noqa: BLE001 — report per line, keep going
            row["error"] = str(e)
        results.append(row)
    return {"dry_run": False, "notes": notes, "lines": results,
            "subcategories_created": [f"{new_subcats[k]} / {k[1]}" for k in created_subcats],
            "updated": sum(1 for r in results if r.get("updated"))}


async def stock_get(m: MoloniClient, cid: int, body: dict[str, Any]) -> dict[str, Any]:
    refs = body.get("references")
    if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r.strip() for r in refs):
        raise CatalogueError('stdin must be {"references": ["AL06", ...]}')
    if len(refs) > MAX_BATCH:
        raise CatalogueError(f"at most {MAX_BATCH} references at a time")
    found, missing = [], []
    for r in dict.fromkeys(x.strip() for x in refs):
        p = await find_by_reference(m, cid, r)
        if p:
            found.append(_product_out(p))
        else:
            missing.append(r)
    return {"products": found, "missing": missing}


# ── draft-edit / draft-delete ──────────────────────────────────────────────────

async def _draft(m: MoloniClient, cid: int, document_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"\d+", document_id or ""):
        raise CatalogueError("document id must be a number")
    doc = await m.post("supplierInvoices/getOne", {"company_id": cid, "document_id": int(document_id)})
    if not isinstance(doc, dict) or not doc.get("document_id"):
        raise CatalogueError(f"supplier invoice {document_id} not found")
    if int(doc.get("status") or 0) != 0:
        raise CatalogueError(f"supplier invoice {document_id} is closed: only drafts can be changed or deleted")
    return doc


def _draft_out(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "document_id": int(doc["document_id"]),
        "supplier": (doc.get("entity_name") or (doc.get("supplier") or {}).get("name") or ""),
        "supplier_id": int(doc.get("supplier_id") or 0),
        "your_reference": doc.get("your_reference", ""),
        "date": str(doc.get("date", ""))[:10],
        "net_value": doc.get("net_value"),
        "notes": doc.get("notes", ""),
        "lines": [
            {"product_id": int(p["product_id"]), "reference": p.get("reference", ""), "name": p.get("name", ""),
             "qty": p.get("qty"), "price": p.get("price"), "discount": p.get("discount")}
            for p in doc.get("products") or []
        ],
    }


async def draft_edit(m: MoloniClient, cid: int, document_id: str, body: dict[str, Any], *,
                     dry_run: bool) -> dict[str, Any]:
    doc = await _draft(m, cid, document_id)
    header = body.get("header") or {}
    lines = body.get("lines") or []
    remove = body.get("remove_lines") or []
    if not (header or lines or remove):
        raise CatalogueError('stdin must have "header": {...}, "lines": [{"product_id", ...}] and/or '
                             '"remove_lines": [product_id, ...]')
    bad = set(header) - DRAFT_HEADER_FIELDS
    if bad:
        raise CatalogueError(f"header fields not allowed: {sorted(bad)} (allowed: {sorted(DRAFT_HEADER_FIELDS)})")
    if "supplier_id" in header:
        s = await m.post("suppliers/getOne", {"company_id": cid, "supplier_id": int(header["supplier_id"])})
        if not isinstance(s, dict) or not s.get("supplier_id"):
            raise CatalogueError(f"supplier {header['supplier_id']} does not exist")
    pids = {int(p["product_id"]) for p in doc.get("products") or []}
    overrides: dict[int, dict[str, Any]] = {}
    for ln in lines:
        pid = int((ln or {}).get("product_id") or 0)
        if pid not in pids:
            raise CatalogueError(f"product_id {pid} is not a line of this draft")
        extra = set(ln) - DRAFT_LINE_FIELDS - {"product_id"}
        if extra:
            raise CatalogueError(f"line fields not allowed: {sorted(extra)} (allowed: {sorted(DRAFT_LINE_FIELDS)})")
        overrides[pid] = {k: v for k, v in ln.items() if k != "product_id"}
    drop = {int(x) for x in remove}
    if drop - pids:
        raise CatalogueError(f"remove_lines not in this draft: {sorted(drop - pids)}")
    if drop and drop == pids:
        raise CatalogueError("that would remove every line: use draft-delete instead")

    new_doc = {**doc, "products": [p for p in doc["products"] if int(p["product_id"]) not in drop]}
    update = build_supplier_invoice_update(new_doc, header=header, line_overrides=overrides)
    update["status"] = 0  # never closes the document
    before = _draft_out(doc)
    if dry_run:
        return {"dry_run": True, "before": before, "header_changes": header, "line_changes": overrides,
                "remove_lines": sorted(drop)}
    res = await m.post("supplierInvoices/update", update)
    if not (isinstance(res, dict) and res.get("valid")):
        raise CatalogueError(f"Moloni refused the update: {_moloni_error_detail(res)}")
    after = await m.post("supplierInvoices/getOne", {"company_id": cid, "document_id": int(document_id)})
    return {"dry_run": False, "before": before, "after": _draft_out(after)}


async def draft_delete(m: MoloniClient, cid: int, document_id: str, *, dry_run: bool) -> dict[str, Any]:
    doc = await _draft(m, cid, document_id)
    summary = _draft_out(doc)
    if dry_run:
        return {"dry_run": True, "would_delete": summary,
                "note": "products created for this draft stay in the catalogue"}
    res = await m.post("supplierInvoices/delete", {"company_id": cid, "document_id": int(document_id)})
    if not (isinstance(res, dict) and res.get("valid")):
        raise CatalogueError(f"Moloni refused the delete: {_moloni_error_detail(res)}")
    return {"dry_run": False, "deleted": summary,
            "note": "products created for this draft stay in the catalogue"}
