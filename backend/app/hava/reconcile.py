"""stock-reconcile: what the stock of a set of products should be, from the documents.

    expected = qty in closed supplier invoices − qty sold (FR, FT, FS) + qty in credit notes

Read-only. Sales and credit notes come from customers.db (every closed sale, line by line,
refreshed daily; the last 7 days are refreshed first). Supplier invoices are read from Moloni;
their lines are cached in reconcile.db by document_id + lastmodified, so only new or changed
documents are fetched again. Manual stock movements (stock-adjust, stock-exit, inventory) are
not part of `expected`: compare it with the counted stock, not with Moloni's stock.

Generic till sales ("roupa/acessorios") carry brand and model only in the line's name or
summary: those whose text mentions a brand or model of the products are listed apart, for the
team to confirm. Their documents are cached the same way.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from app.hava import customers as cust
from app.hava.catalogue import GENERIC_REFS, NON_MERCH_CATEGORIES, PRODUCT_TYPES, fold
from app.moloni_client import MoloniAPIError, MoloniClient

SALE_TYPES = cust.SALE_TYPES
RETURN_TYPE = cust.RETURN_TYPE
DOC_CODES = {"invoiceReceipts": "FR", "invoices": "FT", "simplifiedInvoices": "FS", "creditNotes": "NC"}
SIZES = {fold(s) for s in cust.LETTER_SIZES} | cust.NUMERIC_SIZES

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sup_docs (
    document_id INTEGER PRIMARY KEY, lastmodified TEXT, status INTEGER, date TEXT, number TEXT, lines TEXT
);
CREATE TABLE IF NOT EXISTS sale_docs (
    document_id INTEGER PRIMARY KEY, lastmodified TEXT, number TEXT, lines TEXT
);
"""


class ReconcileError(Exception):
    pass


def _number(doc_type: str, doc: dict[str, Any]) -> str:
    serie = str(doc.get("document_set_name") or (doc.get("document_set") or {}).get("name") or "").strip()
    num = str(doc.get("number") or "")
    code = DOC_CODES.get(doc_type, "SF" if doc_type == "supplierInvoices" else doc_type)
    return f"{code} {serie}/{num}".replace(" /", " ") if serie else f"{code} {num}"


def _lines(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"product_id": int(p.get("product_id") or 0), "reference": str(p.get("reference") or ""),
             "name": str(p.get("name") or ""), "summary": str(p.get("summary") or ""),
             "qty": float(p.get("qty") or 0),
             "value": round(float(p.get("qty") or 0) * float(p.get("price") or 0)
                            * (1 - float(p.get("discount") or 0) / 100), 2)}
            for p in (doc or {}).get("products") or []]


def _keywords(text: str, products: list[dict[str, Any]]) -> list[str]:
    """Brands (top categories), the searched text and the model part of each reference."""
    words = {fold(p["top_category"]) for p in products}
    words |= {w for b in list(words) for w in re.split(r"[^a-z0-9]+", b) if len(w) >= 4}
    t = fold(text).strip("-_ ")
    if len(t) >= 3:
        words.add(t)
    for p in products:
        parts = [x for x in re.split(r"[-_/ ]+", fold(p["reference"])) if x]
        if len(parts) >= 3:
            model = parts[1]
            if len(model) >= 3 and model not in SIZES:
                words.add(model)
                digits = re.match(r"(\d{4,})[a-z]", model)  # 67341V26W is sold as "67341"
                if digits:
                    words.add(digits.group(1))
    return sorted(w for w in words if w and fold(w) not in GENERIC_REFS)


class Reconciler:
    def __init__(self, m: MoloniClient, cid: int, data_path: Path):
        self.m, self.cid = m, cid
        self.cdb = cust.connect(data_path / "customers.db")
        self.rdb = sqlite3.connect(data_path / "reconcile.db")
        self.rdb.executescript(_SCHEMA)

    def close(self) -> None:
        self.cdb.close()
        self.rdb.close()

    # ── category paths from customers.db (synced), Moloni for any missing id ──
    async def _path(self, cat_id: int) -> list[str]:
        names: list[str] = []
        while cat_id and len(names) < 10:
            row = self.cdb.execute("SELECT parent_id, name FROM categories WHERE category_id=?", (cat_id,)).fetchone()
            if row is None:
                c = await self.m.post("productCategories/getOne", {"company_id": self.cid, "category_id": cat_id})
                if not isinstance(c, dict) or not c.get("category_id"):
                    names.insert(0, f"#{cat_id}")
                    break
                row = (int(c.get("parent_id") or 0), str(c.get("name") or ""))
                with self.cdb:
                    self.cdb.execute("INSERT OR REPLACE INTO categories VALUES (?,?,?)", (cat_id, *row))
            names.insert(0, str(row[1]))
            cat_id = int(row[0] or 0)
        return names

    async def _products(self, text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        needle = fold(text)
        rows = await self.m.post_all_pages("products/getAll", {"company_id": self.cid})
        found, skipped = [], []
        for p in rows:
            path = await self._path(int(p.get("category_id") or 0))
            top = path[0] if path else ""
            if needle not in fold(p.get("reference", "")) and needle not in fold(top):
                continue
            t = int(p.get("type") or 1)
            item = {
                "product_id": int(p["product_id"]), "reference": str(p.get("reference", "")),
                "name": str(p.get("name", "")), "top_category": top, "category": " / ".join(path),
                "type": PRODUCT_TYPES.get(t, str(t)), "at_product_category": p.get("at_product_category") or "",
                "has_stock": int(p.get("has_stock") or 0) == 1, "stock": float(p.get("stock") or 0),
                "created": str(p.get("created") or "")[:10],
            }
            if (t == 2 or item["at_product_category"] in ("S", "T") or fold(top) in NON_MERCH_CATEGORIES
                    or fold(item["reference"]) in GENERIC_REFS):
                skipped.append(item)
            else:
                found.append(item)
        return found, skipped

    async def _supplier_docs(self) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        listed = await self.m.post_all_pages("supplierInvoices/getAll", {"company_id": self.cid})
        cached = {r[0]: r for r in self.rdb.execute("SELECT document_id, lastmodified, status, date, number, lines "
                                                     "FROM sup_docs")}
        out = []
        for r in listed or []:
            did, lm = int(r["document_id"]), str(r.get("lastmodified") or "")
            c = cached.get(did)
            if c is None or c[1] != lm:
                doc = await self.m.post("supplierInvoices/getOne", {"company_id": self.cid, "document_id": did})
                if not isinstance(doc, dict):
                    continue
                c = (did, lm, int(doc.get("status") or 0), str(doc.get("date") or "")[:10],
                     _number("supplierInvoices", doc), json.dumps(_lines(doc), ensure_ascii=False))
                with self.rdb:
                    self.rdb.execute("INSERT OR REPLACE INTO sup_docs VALUES (?,?,?,?,?,?)", c)
            out.append(({"document_id": did, "status": c[2], "date": c[3], "number": c[4]}, json.loads(c[5])))
        return out

    async def _sale_doc(self, did: int, doc_type: str, lm: str) -> dict[str, Any] | None:
        c = self.rdb.execute("SELECT lastmodified, number, lines FROM sale_docs WHERE document_id=?", (did,)).fetchone()
        if c is None or c[0] != lm:
            try:
                doc = await self.m.post(f"{doc_type}/getOne", {"company_id": self.cid, "document_id": did})
            except MoloniAPIError:
                return None
            if not isinstance(doc, dict):
                return None
            c = (lm, _number(doc_type, doc), json.dumps(_lines(doc), ensure_ascii=False))
            with self.rdb:
                self.rdb.execute("INSERT OR REPLACE INTO sale_docs VALUES (?,?,?,?)", (did, *c))
        return {"number": c[1], "lines": json.loads(c[2])}

    async def run(self, text: str, since: date | None) -> dict[str, Any]:
        text = text.strip()
        if len(fold(text)) < 2:
            raise ReconcileError("give a text of at least 2 characters (e.g. OSK-, YRS-, RAINS)")
        sync = await cust.Sync(self.cdb, self.m, self.cid).documents(full=False, days=7)
        products, skipped = await self._products(text)
        if not products:
            raise ReconcileError(f"no merchandise product has {text!r} in its reference or brand")
        s = since.isoformat() if since else "0000-00-00"
        by_id = {p["product_id"]: p for p in products}
        by_ref = {p["reference"].upper(): p for p in products}

        def match(line: dict[str, Any]) -> dict[str, Any] | None:
            return by_id.get(int(line.get("product_id") or 0)) or by_ref.get(str(line.get("reference", "")).upper())

        acc: dict[int, dict[str, Any]] = defaultdict(lambda: {"in_closed": 0.0, "in_drafts": 0.0, "sold": 0.0,
                                                              "credited": 0.0, "invoices": set(), "drafts": set()})
        for doc, lines in await self._supplier_docs():
            if doc["date"] < s:
                continue
            for ln in lines:
                p = match(ln)
                if not p:
                    continue
                a = acc[p["product_id"]]
                if doc["status"] == 1:
                    a["in_closed"] += ln["qty"]
                    a["invoices"].add(doc["number"])
                else:
                    a["in_drafts"] += ln["qty"]
                    a["drafts"].add(doc["number"])

        q = ("SELECT l.product_id, l.reference, l.qty, d.doc_type FROM lines l JOIN documents d "
             "ON d.document_id = l.document_id WHERE l.date >= ?")
        for pid, ref, qty, doc_type in self.cdb.execute(q, (s,)):
            p = match({"product_id": pid, "reference": ref})
            if not p:
                continue
            if doc_type == RETURN_TYPE:
                acc[p["product_id"]]["credited"] += -float(qty)  # stored negative
            elif doc_type in SALE_TYPES:
                acc[p["product_id"]]["sold"] += float(qty)

        rows = []
        flags = defaultdict(int)
        for p in sorted(products, key=lambda x: x["reference"]):
            a = acc[p["product_id"]]
            exp = a["in_closed"] - a["sold"] + a["credited"]
            fl = []
            if a["in_closed"] == 0 and a["in_drafts"] == 0:
                fl.append("sem fatura")
            elif a["in_closed"] == 0:
                fl.append("só em rascunho")
            if exp < 0:
                fl.append("esperado < 0")
            for f in fl:
                flags[f] += 1
            rows.append({
                "reference": p["reference"], "name": p["name"], "category": p["category"], "created": p["created"],
                "in_closed": a["in_closed"], "in_drafts": a["in_drafts"], "sold": a["sold"],
                "credited": a["credited"], "expected": exp, "has_stock": p["has_stock"], "stock": p["stock"],
                "supplier_invoices": " ".join(sorted(a["invoices"])), "drafts": " ".join(sorted(a["drafts"])),
                "flags": ", ".join(fl),
            })

        # Generic till sales that mention a brand or model of these products.
        g_since = s if since else min(p["created"] for p in products if p["created"]) or "0000-00-00"
        words = _keywords(text, products)
        refs = tuple(GENERIC_REFS)
        q = (f"SELECT DISTINCT d.document_id, d.doc_type, d.date, d.lastmodified FROM lines l JOIN documents d "
             f"ON d.document_id = l.document_id WHERE l.date >= ? AND lower(l.reference) IN ({','.join('?' * len(refs))})")
        generic = []
        for did, doc_type, day, lm in self.cdb.execute(q, (g_since, *refs)).fetchall():
            doc = await self._sale_doc(int(did), doc_type, str(lm or ""))
            if not doc:
                continue
            for ln in doc["lines"]:
                if fold(ln["reference"]) not in GENERIC_REFS:
                    continue
                txt = fold(f"{ln['name']} {ln['summary']}")
                hit = [w for w in words if re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", txt)]
                if hit:
                    generic.append({"date": day, "document": doc["number"], "doc_type": DOC_CODES.get(doc_type, doc_type),
                                    "name": ln["name"], "summary": ln["summary"], "qty": ln["qty"],
                                    "value_no_vat": ln["value"], "matched": ", ".join(hit)})
        generic.sort(key=lambda g: (g["date"], g["document"]))

        return {
            "text": text, "since": since.isoformat() if since else None, "generic_since": g_since,
            "products": len(rows),
            "totals": {k: sum(r[k] for r in rows) for k in ("in_closed", "in_drafts", "sold", "credited", "expected")},
            "flags": dict(flags),
            "tracking": {"has_stock": sum(1 for r in rows if r["has_stock"]),
                         "no_stock_tracking": sum(1 for r in rows if not r["has_stock"])},
            "not_merchandise_skipped": [f"{x['reference']} ({x['category']}, {x['type']})" for x in skipped][:50],
            "generic_keywords": words,
            "sync": sync,
            "rows": rows,
            "generic_sales": generic,
            "note": "expected ignores manual stock movements (stock-adjust/stock-exit/inventory)",
        }
