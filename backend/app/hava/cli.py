"""Hava's tools, as a command line that prints JSON.

Hava herself is a Claude Code session on Pedro's Mac with the Telegram channel
plugin. She reaches Moloni and the invoice pipeline only through this CLI,
run inside the `hava` container over SSH by ~/hava-bot/tools/hava.sh:

    hava.sh <command> [args...]      (JSON input, when needed, on stdin)

Nothing here calls an AI model: Hava (on the Mac) does the thinking and Codex
reads the PDFs; this CLI only reads and writes data (rulebooks, jobs, Moloni).

Invoices:
    suppliers                         known rulebooks (slug, title, VAT, draft?)
    rules <slug>                      a rulebook's Markdown
    detect <pdf>                      VAT match against the rulebooks + the PDF's text
    extract-input <pdf> <slug>        prompt + text layer for Codex to read it
    import-extraction <pdf> <slug>    stdin {"raw": model output} → job + doubts
    job <job_id>                      current extraction + doubts of a job
    edit-job <job_id>                 stdin {line_edits, header_edits, remove_lines, add_lines}
    apply <job_id>                    create products + draft invoice in Moloni; every product tracks
                                      stock (reused ones switched on → tracking_enabled)
New supplier:
    onboard <pdf>                     stdin {supplier_name, supplier_vat, supplier_country, brand}
                                      → Moloni facts, examples and the rulebook guide
    create-category <name>            new top-level product category (a write!)
    save-rules <slug>                 stdin {markdown, config, config_notes, supplier_vat, supplier_name}
                                      → saves a draft rulebook (never overwrites an approved one)
    approve-rules <slug>              drop the draft mark
    add-rules <slug>                  stdin {"rules": [...]} → append team corrections
Sales and catalogue (read-only):
    sales [YYYY-MM-DD]                day summary (default today, Lisbon)
    sold <from> <to> [filter]         products sold in a date range (up to 366 days, read in 31-day blocks)
    stock                             whole catalogue: products in stock and negative
    moloni <endpoint>                 stdin JSON body; read-only endpoints only
Customers (customers.db, built from Moloni; contacts only in `customer`):
    customers [text]                  search by name, phone or NIF
    customer <id>                     file: contacts, spend, visits, preferences, last purchases
    customer-note <id>                stdin {"note": "...", "birthday": "DD/MM"} (a write)
    customer-consent <id>             stdin {"consent": true} (a write)
    customer-contacted <id>           stdin {"date": "YYYY-MM-DD", "canal": "whatsapp", "nota": "..."} (a write)
    customer-trends [from] [to]       brands/categories growth, seasonality, new vs repeat, lapsed
    customer-suggestions [date]       who to contact that day and why (consent only)
    customers-sync [full|reclassify]  refresh from Moloni (runs daily by itself)
Moloni writes outside invoices (only after a clear "sim" in the group; --dry-run first shows the plan).
Every real (not --dry-run) write is logged in /app/hava-data/writes.jsonl: when, command, input, result.
    create-product [--dry-run]        stdin one product or a list: {reference, name, category_id,
                                      subcategory_name, pvp_with_vat, tax: "23%"}
                                      price = round(PVP/1.23, 4); refuses existing references;
                                      always created with stock tracking (has_stock = 1)
    stock-adjust [--dry-run]          stdin {"lines": [{"reference", "qty"}], "notes"} → stock entry, before/after
    stock-exit [--dry-run]            stdin {"type": "saida_inventario"|"nota_quebra", "lines": [...], "notes",
                                      "allow_negative": false} → stock out, before/after
    stock-get                         stdin {"references": [...]} → stock and PVP (read-only)
    stock-tracking [--dry-run]        stdin {"lines": [{"reference", "qty"?}], "notes"} → has_stock = 1,
                                      every other field kept; qty sets the starting stock (movement)
    stock-untracked [text]            products with has_stock = 0, merchandise apart from services and
                                      non-merchandise categories (read-only; hava.sh writes the CSV)
    stock-reconcile <text> [--since YYYY-MM-DD]
                                      expected stock = closed supplier invoices − sales + credit notes,
                                      plus generic "roupa/acessorios" sales that mention the brand/model
                                      (read-only; hava.sh writes the CSVs)
    product-update [--dry-run]        stdin {"lines": [{"reference", "pvp_with_vat"?, "name"?, "summary"?,
                                      "ean"?, "category_id"? | "subcategory_name"?}], "notes"} → before/after
    draft-edit <doc_id> [--dry-run]   stdin {"header": {...}, "lines": [{"product_id", "qty"|"price"|...}],
                                      "remove_lines": [product_id]} → only supplier-invoice drafts
    draft-delete <doc_id> [--dry-run] delete a supplier-invoice draft (never a closed one)

PDF paths are inside the container: uploads land in /app/hava-data/inbox/.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.agent.applier import apply_invoice
from app.agent.prompts import load_supplier_rules, save_supplier_rules
from app.agent.pdf_text import PdfTextUnavailable, extract_positioned_text
from app.agent.prompts import build_system_blocks
from app.agent.runner import _extract_json_object
from app.agent.schema import ExtractedInvoice
from app.config import get_settings
from app.hava import onboarding as onb
from app.hava import catalogue as catl
from app.hava import customers as cust
from app.hava import reconcile as rec
from app.hava.config import get_hava_settings
from app.hava.detect import known_suppliers, pdf_plain_text, vat_in_text
from app.hava.doubts import Corrections, _apply, find_doubts
from app.hava.sales import SALE_TYPES, day_sales, format_report
from app.hava.store import Store
from app.moloni_client import MoloniClient

# Read-only Moloni endpoints Hava may call freely: anything named get*/count*.
_READ_ENDPOINT = re.compile(r"^[a-zA-Z]+/(get[A-Za-z]*|count[A-Za-z]*)$")
_INBOX = "/app/hava-data/inbox"


class CliError(Exception):
    pass


def _plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _pdf(path: str) -> tuple[bytes, Path]:
    p = Path(path)
    if not p.is_absolute():
        p = Path(_INBOX) / p
    p = p.resolve()
    if not str(p).startswith("/app/hava-data/"):
        raise CliError("PDF must be under /app/hava-data/")
    if not p.is_file():
        raise CliError(f"PDF not found: {p}")
    data = p.read_bytes()
    if not data.startswith(b"%PDF"):
        raise CliError("file is not a PDF")
    return data, p


def _stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise CliError(f"stdin is not valid JSON: {e}") from e


def _doubts_out(inv: ExtractedInvoice, slug: str, *, hard_only: bool) -> list[dict[str, Any]]:
    return [
        {"kind": d.kind, "question": _plain(d.text), "suggested_answers": [o["label"] for o in d.options]}
        for d in find_doubts(inv, draft_rules=onb.is_draft(slug) and not hard_only, hard_only=hard_only)
    ]


def _invoice_out(inv: ExtractedInvoice) -> dict[str, Any]:
    h = inv.header
    return {
        "invoice_number": h.invoice_number,
        "date": h.date,
        "lines": len(inv.lines),
        "units": sum(l.qty for l in inv.lines),
        "subtotal": h.subtotal,
        "grand_total": h.grand_total,
        "calculated_subtotal": inv.reconciliation.calculated_subtotal,
        "totals_match": inv.reconciliation.matches_invoice_total,
        "line_table": [
            {
                "i": i,
                "reference": l.reference,
                "name": l.name,
                "color": l.color,
                "size": l.size,
                "qty": l.qty,
                "unit_cost": l.unit_cost,
                "pvp_with_vat": l.pvp_with_vat,
                "subcategory": l.subcategory_name,
                "discount_pct": l.discount_pct,
            }
            for i, l in enumerate(inv.lines)
        ],
    }


class Tools:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.hs = get_hava_settings()
        self.hs.data_path.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.hs.data_path / "hava.db")
        self.model = self.hs.hava_model
        self.company_id = self.settings.moloni_company_id
        self._moloni: MoloniClient | None = None

    @property
    def moloni(self) -> MoloniClient:
        if self._moloni is None:
            s = self.settings
            self._moloni = MoloniClient(
                developer_id=s.moloni_developer_id,
                client_key=s.moloni_client_key,
                username=s.moloni_username,
                password=s.moloni_password,
                company_id=s.moloni_company_id,
            )
        return self._moloni

    async def close(self) -> None:
        if self._moloni is not None:
            await self._moloni.aclose()

    def _job_invoice(self, job_id: str) -> tuple[Any, ExtractedInvoice]:
        job = self.store.get_job(int(job_id))
        if job is None or not job.extracted_json:
            raise CliError(f"job {job_id} not found or not extracted")
        return job, ExtractedInvoice.model_validate_json(job.extracted_json)

    # ── invoices ──────────────────────────────────────────────────────────────

    async def suppliers(self) -> Any:
        return [
            {"slug": s.slug, "title": s.title, "vat": s.vat, "draft": s.is_draft} for s in known_suppliers()
        ]

    async def rules(self, slug: str) -> Any:
        text = load_supplier_rules(slug)
        if text is None:
            raise CliError(f"no rulebook {slug!r}")
        return {"slug": slug, "markdown": text}

    async def detect(self, pdf: str) -> Any:
        """VAT match only. Undecided → Hava reads `text` and decides (or asks the group)."""
        data, _ = _pdf(pdf)
        text = pdf_plain_text(data)
        known = known_suppliers()
        hits = [s.slug for s in known if s.vat and vat_in_text(s.vat, text)]
        decided = len(hits) == 1
        return {
            "decided_slug": hits[0] if decided else None,
            "candidates": hits,
            "known": await self.suppliers() if decided else [
                {"slug": s.slug, "title": s.title, "vat": s.vat, "draft": s.is_draft, "summary": s.summary}
                for s in known
            ],
            "text": None if decided else text[:8000],
            "text_layer_missing": not text.strip(),
        }

    async def extract_input(self, pdf: str, slug: str) -> Any:
        """Everything another model needs to read this invoice exactly as `extract` does."""
        data, path = _pdf(pdf)
        if load_supplier_rules(slug) is None:
            raise CliError(f"no rulebook {slug!r}")
        try:
            text_layer = extract_positioned_text(data)
        except PdfTextUnavailable:
            text_layer = None
        return {
            "pdf": str(path),
            "slug": slug,
            "system": "\n\n".join(b["text"] for b in build_system_blocks(slug)),
            "text_layer": text_layer,
            "schema": ExtractedInvoice.model_json_schema(),
        }

    async def import_extraction(self, pdf: str, slug: str) -> Any:
        """Validate a model's JSON reading of this invoice and open a job, as `extract` does."""
        _, path = _pdf(pdf)
        if load_supplier_rules(slug) is None:
            raise CliError(f"no rulebook {slug!r}")
        raw = str(_stdin_json().get("raw") or "")
        if not raw.strip():
            raise CliError('stdin must be {"raw": "<model output>"}')
        try:
            inv = ExtractedInvoice.model_validate(json.loads(_extract_json_object(raw)))
        except Exception as e:  # noqa: BLE001 — report what was wrong with the reading
            raise CliError(f"the reading is not a valid invoice JSON: {e}") from e
        return self._new_job(path, slug, inv)

    def _new_job(self, path: Path, slug: str, inv: ExtractedInvoice) -> Any:
        job_id = self.store.create_job(
            chat_id=0, pdf_message_id=0, filename=path.name, pdf_path=str(path), sender="hava"
        )
        self.store.update_job(job_id, supplier_slug=slug, status="awaiting_doubts", extracted_json=inv.model_dump_json())
        return {
            "job_id": job_id,
            "supplier": slug,
            "draft_rules": onb.is_draft(slug),
            "invoice": _invoice_out(inv),
            "notes": inv.reconciliation.warnings,
            "doubts": _doubts_out(inv, slug, hard_only=False),
        }

    async def job(self, job_id: str) -> Any:
        job, inv = self._job_invoice(job_id)
        slug = job.supplier_slug or ""
        return {
            "job_id": job.id,
            "status": job.status,
            "supplier": slug,
            "document_id": job.document_id,
            "invoice": _invoice_out(inv),
            "doubts": _doubts_out(inv, slug, hard_only=False),
        }

    async def edit_job(self, job_id: str) -> Any:
        """Apply Hava's structured edits (from the team's answers) to a job's extraction."""
        job, inv = self._job_invoice(job_id)
        if job.document_id:
            raise CliError(f"job {job.id} was already applied (document {job.document_id})")
        try:
            corr = Corrections.model_validate(_stdin_json())
        except ValueError as e:
            raise CliError(f"stdin is not a valid set of edits: {e}") from e
        bad = [i for i in corr.remove_lines if not 0 <= i < len(inv.lines)]
        bad += [e.index for e in corr.line_edits if not 0 <= e.index < len(inv.lines)]
        if bad:
            raise CliError(f"line index out of range: {sorted(set(bad))} (job has {len(inv.lines)} lines)")
        try:
            fixed = _apply(inv, corr)
        except ValueError as e:
            raise CliError(f"an edit has an invalid value: {e}") from e
        self.store.update_job(job.id, extracted_json=fixed.model_dump_json())
        return {
            "job_id": job.id,
            "invoice": _invoice_out(fixed),
            "remaining_doubts": _doubts_out(fixed, job.supplier_slug or "", hard_only=True),
        }

    async def apply(self, job_id: str) -> Any:
        job, inv = self._job_invoice(job_id)
        if job.document_id:
            raise CliError(f"job {job.id} was already applied (document {job.document_id})")
        hard = _doubts_out(inv, job.supplier_slug or "", hard_only=True)
        if hard:
            return {"applied": False, "blocking_doubts": hard}
        self.store.update_job(job.id, status="applying")
        created, matched, tracking, errors, document_id = [], [], [], [], None
        async for ev in apply_invoice(inv, self.moloni, self.settings):
            t = ev.get("type")
            if t == "line_created":
                created.append(ev["reference"])
            elif t == "line_matched":
                matched.append(ev["reference"])
            elif t == "line_tracking_enabled":
                tracking.append(ev["reference"])
            elif t in ("line_error", "invoice_error"):
                errors.append(f"{ev.get('reference', 'fatura')}: {ev.get('message')}")
            elif t == "invoice_created":
                document_id = int(ev["document_id"])
        self.store.update_job(
            job.id, status="done" if document_id else "failed", document_id=document_id, error="; ".join(errors) or None
        )
        return {
            "applied": document_id is not None,
            "document_id": document_id,
            "console_url": f"{self.hs.console_base_url}/invoices/{document_id}" if document_id else None,
            "products_created": len(created),
            "products_existing": len(matched),
            "tracking_enabled": tracking,
            "errors": errors,
        }

    # ── new supplier ──────────────────────────────────────────────────────────

    async def onboard(self, pdf: str) -> Any:
        """Facts for a new supplier. Hava proposes the conventions and writes the rulebook."""
        data, _ = _pdf(pdf)
        body = _stdin_json()
        name = str(body.get("supplier_name") or "").strip()
        vat = str(body.get("supplier_vat") or "").strip()
        country = str(body.get("supplier_country") or "").strip().upper()
        brand = str(body.get("brand") or "").strip()
        if not name:
            raise CliError('stdin needs {"supplier_name", "supplier_vat", "supplier_country", "brand"}')
        cats = await onb.top_categories(self.moloni, self.company_id)
        try:
            text_layer = extract_positioned_text(data)
        except PdfTextUnavailable:
            text_layer = None
        return {
            "suggested_slug": onb._safe_slug(brand or name),
            "moloni_suppliers": await onb.find_moloni_suppliers(self.moloni, self.company_id, vat, name),
            "similar_categories": onb.similar_categories(cats, brand, name),
            "maturity_dates": await onb.maturity_dates(self.moloni, self.company_id),
            "shared_defaults": onb.shared_defaults(),
            "pricing_examples": [f"custo × {m}" for m in onb.pricing_examples()],
            "vat_hint": "exemption_reason M10 (intra-community)" if country not in ("", "PT") else "taxed at 23% (exemption_reason empty)",
            "rulebook_guide": onb._WRITE_SYSTEM,
            "example_rulebooks": onb._example_rulebooks(),
            "text_layer": text_layer,
        }

    async def create_category(self, *name_parts: str) -> Any:
        name = " ".join(name_parts).strip().upper()
        if not name:
            raise CliError("usage: create-category <name>")
        cats = await onb.top_categories(self.moloni, self.company_id)
        existing = next((c for c in cats if c["name"].strip().upper() == name), None)
        if existing:
            return {"created": False, **existing}
        res = await self.moloni.post(
            "productCategories/insert",
            {"company_id": self.company_id, "parent_id": 0, "name": name, "description": "", "pos_enabled": 1},
        )
        new_id = int(res.get("category_id", 0)) if isinstance(res, dict) else 0
        if not new_id:
            raise CliError(f"Moloni did not create the category: {res!r}")
        return {"created": True, "id": new_id, "name": name}

    async def save_rules(self, slug: str) -> Any:
        """Save Hava's rulebook as a draft, with the Moloni configuration block pinned."""
        if not re.fullmatch(r"[a-z0-9_]{2,40}", slug):
            raise CliError("slug must be lowercase letters, digits and _")
        if load_supplier_rules(slug) is not None and not onb.is_draft(slug):
            raise CliError(f"{slug!r} is an approved rulebook: use add-rules to change it")
        body = _stdin_json()
        markdown = str(body.get("markdown") or "")
        cfg_in = body.get("config") or {}
        required = ("supplier_id", "parent_category_id", "maturity_date_id", "exemption_reason")
        missing = [k for k in required if k not in cfg_in]
        if len(markdown) < 200 or missing:
            raise CliError(f"stdin needs markdown and config with {list(required)}; missing {missing}")
        cfg = {**onb.shared_defaults(), **{k: cfg_in[k] for k in required}}
        notes = {k: str(v) for k, v in (body.get("config_notes") or {}).items()}
        block = onb.render_config_block(cfg, notes)
        bad = onb.finalize_and_save(
            slug, markdown, config_block=block,
            vat=str(body.get("supplier_vat") or ""), name=str(body.get("supplier_name") or ""),
        )
        return {
            "slug": slug,
            "saved": True,
            "draft": True,
            "config_problems": bad,
            "console_url": f"{self.hs.console_base_url}/agent/suppliers/{slug}",
        }

    async def approve_rules(self, slug: str) -> Any:
        return {"slug": slug, "approved": onb.approve_rulebook(slug)}

    async def add_rules(self, slug: str) -> Any:
        rules = [str(r).strip() for r in _stdin_json().get("rules", []) if str(r).strip()]
        text = load_supplier_rules(slug)
        if text is None or not rules:
            raise CliError("unknown slug or no rules given")
        heading = "## Team Corrections"
        addition = "\n".join(f"- {r}" for r in rules)
        if heading in text:
            text = text.rstrip() + "\n" + addition + "\n"
        else:
            text = text.rstrip() + f"\n\n{heading}\n\nRules added from the team's answers in Telegram.\n\n{addition}\n"
        save_supplier_rules(slug, text)
        return {"slug": slug, "added": len(rules)}

    # ── sales and catalogue ───────────────────────────────────────────────────

    def _today(self) -> date:
        return datetime.now(ZoneInfo(self.hs.hava_timezone)).date()

    async def sales(self, day: str = "") -> Any:
        d = date.fromisoformat(day) if day else self._today()
        s = await day_sales(self.moloni, self.company_id, d, exclude_refs=self.hs.sales_exclude_refs)
        return {
            "date": d.isoformat(),
            "sales": s.sales,
            "items": s.items,
            "total_with_vat": round(s.with_vat, 2),
            "total_without_vat": round(s.without_vat, 2),
            "vat": round(s.vat, 2),
            "returns": s.returns,
            "returns_with_vat": round(s.returns_with_vat, 2),
            "errors": s.errors,
            "message": _plain(format_report(s, today=d == self._today())),
        }

    async def sold(self, start: str, end: str, *filter_parts: str) -> Any:
        d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
        if d1 < d0 or (d1 - d0).days > 365:
            raise CliError("range must be 1–366 days, start <= end")
        needle = " ".join(filter_parts).strip().lower()
        agg: dict[str, dict[str, Any]] = {}
        docs = 0

        async def day_docs(day: date, doc_type: str) -> list[dict[str, Any]]:
            rows = await self.moloni.post_all_pages(
                f"{doc_type}/getAll", {"company_id": self.company_id, "date": day.isoformat()}
            )
            listed = [d for d in rows or []
                      if str(d.get("date", "")).startswith(day.isoformat()) and int(d.get("status") or 0) == 1]
            return list(await asyncio.gather(*(
                self.moloni.post(f"{doc_type}/getOne", {"company_id": self.company_id, "document_id": d["document_id"]})
                for d in listed)))

        block0 = d0
        while block0 <= d1:  # 31-day blocks, the days of a block read in parallel
            block1 = min(block0 + timedelta(days=30), d1)
            days = [block0 + timedelta(days=k) for k in range((block1 - block0).days + 1)]
            for fulls in await asyncio.gather(*(day_docs(dy, t) for dy in days for t in SALE_TYPES)):
                for full in fulls:
                    docs += 1
                    for p in (full or {}).get("products", []) if isinstance(full, dict) else []:
                        ref, name = str(p.get("reference", "")), str(p.get("name", ""))
                        if needle and needle not in f"{ref} {name}".lower():
                            continue
                        qty = float(p.get("qty") or 0)
                        net = qty * float(p.get("price") or 0) * (1 - float(p.get("discount") or 0) / 100)
                        row = agg.setdefault(ref + "|" + name, {"reference": ref, "name": name, "qty": 0.0, "net_value": 0.0})
                        row["qty"] += qty
                        row["net_value"] += net
            block0 = block1 + timedelta(days=1)
        items = sorted(agg.values(), key=lambda r: -r["qty"])
        for r in items:
            r["net_value"] = round(r["net_value"], 2)
        return {"from": start, "to": end, "filter": needle or None, "documents": docs, "products": items[:200]}

    async def stock(self) -> Any:
        """Page through the whole catalogue and split stock-tracked products by stock."""
        body = {"company_id": self.company_id}
        expected = await self.moloni.post("products/count", body)
        rows = await self.moloni.post_all_pages("products/getAll", body)
        products = {r["product_id"]: r for r in rows}

        def out(p: dict[str, Any]) -> dict[str, Any]:
            price = float(p.get("price") or 0)
            vat = sum(float(t.get("value") or 0) for t in p.get("taxes") or [])
            return {
                "reference": p.get("reference", ""),
                "name": p.get("name", ""),
                "ean": p.get("ean", ""),
                "stock": float(p.get("stock") or 0),
                "pvp_with_vat": round(price + vat, 2),
            }

        tracked = [out(p) for p in products.values() if int(p.get("has_stock") or 0) == 1]
        return {
            "catalogue_count": int(expected["count"]),
            "products_read": len(products),
            "tracked": len(tracked),
            "in_stock": sorted((p for p in tracked if p["stock"] > 0), key=lambda p: p["reference"]),
            "negative": sorted((p for p in tracked if p["stock"] < 0), key=lambda p: (p["stock"], p["reference"])),
        }

    # ── customers ─────────────────────────────────────────────────────────────

    def _cdb(self):
        return cust.connect(self.hs.data_path / "customers.db")

    def _cid(self, customer_id: str) -> int:
        if not customer_id.isdigit():
            raise CliError("customer id must be a number (use `customers <text>` to find it)")
        return int(customer_id)

    def _cust_call(self, fn, *args):
        db = self._cdb()
        try:
            return fn(db, *args)
        except (KeyError, ValueError) as e:
            raise CliError(str(e).strip("'\"")) from e
        finally:
            db.close()

    async def customers(self, *text: str) -> Any:
        return self._cust_call(cust.search, " ".join(text))

    async def customer(self, customer_id: str) -> Any:
        return self._cust_call(cust.profile, self._cid(customer_id))

    async def customer_note(self, customer_id: str) -> Any:
        body = _stdin_json()
        note, birthday = str(body.get("note") or "").strip(), str(body.get("birthday") or "").strip() or None
        if not note and not birthday:
            raise CliError('stdin must be {"note": "..."} and/or {"birthday": "DD/MM"}')
        return self._cust_call(cust.add_note, self._cid(customer_id), note, birthday)

    async def customer_consent(self, customer_id: str) -> Any:
        body = _stdin_json()
        if not isinstance(body.get("consent"), bool):
            raise CliError('stdin must be {"consent": true} or {"consent": false}')
        return self._cust_call(cust.set_consent, self._cid(customer_id), body["consent"])

    async def customer_contacted(self, customer_id: str) -> Any:
        body = _stdin_json()
        return self._cust_call(
            cust.add_contact, self._cid(customer_id), str(body.get("date") or ""),
            str(body.get("canal") or body.get("channel") or ""), str(body.get("nota") or body.get("note") or ""),
        )

    async def customer_trends(self, start: str = "", end: str = "") -> Any:
        today = self._today()
        d1 = date.fromisoformat(end) if end else today
        d0 = date.fromisoformat(start) if start else d1 - timedelta(days=89)
        if d0 > d1:
            raise CliError("from must be <= to")
        return self._cust_call(cust.trends, d0, d1)

    async def customer_suggestions(self, day: str = "") -> Any:
        d = date.fromisoformat(day) if day else self._today()
        db = self._cdb()
        try:
            arrivals = await cust.recent_arrivals(self.moloni, self.company_id, db, d - timedelta(days=7))
            return {"date": d.isoformat(), "arrivals": arrivals, "suggestions": cust.suggestions(db, d, arrivals)}
        finally:
            db.close()

    async def customers_sync(self, mode: str = "") -> Any:
        db = self._cdb()
        try:
            sync = cust.Sync(db, self.moloni, self.company_id)
            if mode == "reclassify":
                return {"lines": sync.reclassify()}
            return await sync.run(full=mode == "full")
        finally:
            db.close()

    # ── Moloni writes outside invoices ────────────────────────────────────────

    @staticmethod
    def _dry(flags: tuple[str, ...]) -> tuple[bool, list[str]]:
        rest = [f for f in flags if f != "--dry-run"]
        if any(f.startswith("--") for f in rest):
            raise CliError(f"unknown option {next(f for f in rest if f.startswith('--'))}")
        return len(rest) != len(flags), rest

    async def _catl(self, coro) -> Any:
        try:
            return await coro
        except catl.CatalogueError as e:
            raise CliError(str(e)) from e

    async def create_product(self, *flags: str) -> Any:
        dry, rest = self._dry(flags)
        if rest:
            raise CliError("usage: create-product [--dry-run] (products as JSON on stdin)")
        raw = sys.stdin.read().strip()
        try:
            body = json.loads(raw) if raw else []
        except json.JSONDecodeError as e:
            raise CliError(f"stdin is not valid JSON: {e}") from e
        items = body.get("products", [body]) if isinstance(body, dict) else body
        return await self._catl(catl.create_products(self.moloni, self.company_id, items, dry_run=dry))

    async def stock_adjust(self, *flags: str) -> Any:
        dry, rest = self._dry(flags)
        if rest:
            raise CliError("usage: stock-adjust [--dry-run] (lines as JSON on stdin)")
        return await self._catl(catl.stock_adjust(self.moloni, self.company_id, _stdin_json(), dry_run=dry))

    async def stock_exit(self, *flags: str) -> Any:
        dry, rest = self._dry(flags)
        if rest:
            raise CliError("usage: stock-exit [--dry-run] (type, lines and notes as JSON on stdin)")
        return await self._catl(catl.stock_exit(self.moloni, self.company_id, _stdin_json(), dry_run=dry))

    async def stock_get(self) -> Any:
        return await self._catl(catl.stock_get(self.moloni, self.company_id, _stdin_json()))

    async def stock_tracking(self, *flags: str) -> Any:
        dry, rest = self._dry(flags)
        if rest:
            raise CliError("usage: stock-tracking [--dry-run] (lines and notes as JSON on stdin)")
        return await self._catl(catl.stock_tracking(self.moloni, self.company_id, _stdin_json(), dry_run=dry))

    async def stock_untracked(self, *text: str) -> Any:
        """Whole catalogue → products that don't track stock (has_stock = 0), optional text filter."""
        needle = " ".join(text).strip().lower()
        body = {"company_id": self.company_id}
        expected = await self.moloni.post("products/count", body)
        rows = {r["product_id"]: r for r in await self.moloni.post_all_pages("products/getAll", body)}
        cats = catl.Categories(self.moloni, self.company_id)
        out = []
        for p in rows.values():
            if int(p.get("has_stock") or 0) == 1:
                continue
            ref, name = str(p.get("reference", "")), str(p.get("name", ""))
            if needle and needle not in f"{ref} {name}".lower():
                continue
            names = await cats.path(int(p.get("category_id") or 0)) or ["(sem categoria)"]
            kind, why = await cats.kind(p)
            t = int(p.get("type") or 1)
            price = float(p.get("price") or 0)
            out.append({
                "reference": ref, "name": name, "top_category": names[0], "category": " / ".join(names),
                "pvp_with_vat": round(price + sum(float(t.get("value") or 0) for t in p.get("taxes") or []), 2),
                "created": str(p.get("created") or "")[:10],
                "kind": kind, "kind_reason": why, "type": catl.PRODUCT_TYPES.get(t, str(t)),
                "at_product_category": p.get("at_product_category") or "",
            })
        out.sort(key=lambda r: (r["kind"] != "mercadoria", r["category"], r["reference"]))
        return {"catalogue_count": int(expected["count"]), "products_read": len(rows),
                "filter": needle or None, "untracked": out}

    async def product_update(self, *flags: str) -> Any:
        dry, rest = self._dry(flags)
        if rest:
            raise CliError("usage: product-update [--dry-run] (lines and notes as JSON on stdin)")
        return await self._catl(catl.product_update(self.moloni, self.company_id, _stdin_json(), dry_run=dry))

    async def stock_reconcile(self, *args: str) -> Any:
        args_l = list(args)
        since = None
        if "--since" in args_l:
            i = args_l.index("--since")
            if i + 1 >= len(args_l):
                raise CliError("--since needs a date YYYY-MM-DD")
            try:
                since = date.fromisoformat(args_l[i + 1])
            except ValueError:
                raise CliError("--since needs a date YYYY-MM-DD") from None
            del args_l[i:i + 2]
        if any(a.startswith("--") for a in args_l) or not args_l:
            raise CliError("usage: stock-reconcile <text> [--since YYYY-MM-DD]")
        r = rec.Reconciler(self.moloni, self.company_id, self.hs.data_path)
        try:
            return await r.run(" ".join(args_l), since)
        except rec.ReconcileError as e:
            raise CliError(str(e)) from e
        finally:
            r.close()

    async def draft_edit(self, *args: str) -> Any:
        dry, rest = self._dry(args)
        if len(rest) != 1:
            raise CliError("usage: draft-edit <document_id> [--dry-run] (changes as JSON on stdin)")
        return await self._catl(catl.draft_edit(self.moloni, self.company_id, rest[0], _stdin_json(), dry_run=dry))

    async def draft_delete(self, *args: str) -> Any:
        dry, rest = self._dry(args)
        if len(rest) != 1:
            raise CliError("usage: draft-delete <document_id> [--dry-run]")
        return await self._catl(catl.draft_delete(self.moloni, self.company_id, rest[0], dry_run=dry))

    async def moloni_read(self, endpoint: str) -> Any:
        if not _READ_ENDPOINT.match(endpoint):
            raise CliError("only read endpoints (…/get*, …/count*) are allowed")
        body = _stdin_json()
        body["company_id"] = self.company_id
        return await self.moloni.post(endpoint, body)


COMMANDS = {
    "suppliers": "suppliers",
    "rules": "rules",
    "detect": "detect",
    "extract-input": "extract_input",
    "import-extraction": "import_extraction",
    "job": "job",
    "edit-job": "edit_job",
    "apply": "apply",
    "onboard": "onboard",
    "create-category": "create_category",
    "save-rules": "save_rules",
    "approve-rules": "approve_rules",
    "add-rules": "add_rules",
    "sales": "sales",
    "sold": "sold",
    "stock": "stock",
    "moloni": "moloni_read",
    "customers": "customers",
    "customer": "customer",
    "customer-note": "customer_note",
    "customer-consent": "customer_consent",
    "customer-contacted": "customer_contacted",
    "customer-trends": "customer_trends",
    "customer-suggestions": "customer_suggestions",
    "customers-sync": "customers_sync",
    "create-product": "create_product",
    "stock-adjust": "stock_adjust",
    "stock-exit": "stock_exit",
    "stock-get": "stock_get",
    "stock-tracking": "stock_tracking",
    "stock-untracked": "stock_untracked",
    "stock-reconcile": "stock_reconcile",
    "product-update": "product_update",
    "draft-edit": "draft_edit",
    "draft-delete": "draft_delete",
}


# Commands that write to Moloni: every real run (no --dry-run) is appended to writes.jsonl.
WRITE_COMMANDS = {"apply", "create-category", "create-product", "stock-adjust", "stock-exit", "stock-tracking",
                  "product-update", "draft-edit", "draft-delete"}


def _log_write(tools: "Tools", argv: list[str], stdin: str, answer: dict[str, Any]) -> None:
    try:
        entry = {"at": datetime.now(ZoneInfo("Europe/Lisbon")).isoformat(timespec="seconds"),
                 "command": argv[0], "args": argv[1:], "input": stdin, **answer}
        with open(tools.hs.data_path / "writes.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception as e:  # noqa: BLE001 — never lose the answer because of the log
        print(f"write log failed: {e}", file=sys.stderr)


async def main(argv: list[str]) -> int:
    if not argv or argv[0] not in COMMANDS:
        print(json.dumps({"error": "unknown command", "commands": sorted(COMMANDS), "help": __doc__}, ensure_ascii=False))
        return 2
    logged = argv[0] in WRITE_COMMANDS and "--dry-run" not in argv[1:]
    stdin = ""
    if logged:
        import io

        stdin = sys.stdin.read()
        sys.stdin = io.StringIO(stdin)
    tools = Tools()
    answer: dict[str, Any]
    code = 0
    try:
        answer = {"ok": True, "result": await getattr(tools, COMMANDS[argv[0]])(*argv[1:])}
    except TypeError as e:
        answer, code = {"ok": False, "error": f"wrong arguments: {e}"}, 2
    except Exception as e:  # noqa: BLE001 — always answer in JSON
        answer, code = {"ok": False, "error": f"{type(e).__name__}: {e}"}, 1
    finally:
        await tools.close()
    if logged:
        _log_write(tools, argv, stdin, answer)
    print(json.dumps(answer, ensure_ascii=False, default=str))
    return code


if __name__ == "__main__":
    import logging

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    sys.exit(asyncio.run(main(sys.argv[1:])))
