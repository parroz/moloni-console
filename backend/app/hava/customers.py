"""Customer base for Hava: every sale from Moloni, by customer, with preferences.

Data lives in `customers.db` next to Hava's jobs (data/hava on the server) and never
leaves the server: the CLI only answers Hava's questions.

Sync (read-only on Moloni):
  * customers/getAll — contact details refreshed every run; consent, birthday and the
    team's notes are local and never overwritten.
  * sale documents (invoice-receipts, simplified invoices, invoices) and credit notes —
    getAll for the list, getOne for the lines of every closed document not yet stored
    (or modified since). The first run loads the whole history; afterwards only the
    last days are checked.

Each line is stored with the brand, category and size Hava can reason about. At the till
many lines use the generic reference `roupa/acessorios` with brand and model only in the
name ("american vintage calça ref-orz10b s"), so the brand is also looked up in the name
against the shop's brands (the top-level product categories in Moloni). Paper bags
(GC-SACO) are left out. Line values are the document's total with VAT spread over its
lines, so document-level discounts are included.

Generic buyers ("Consumidor Final", "Cliente") are not customers: their sales count in
the store-wide trends but have no customer file.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.moloni_client import MoloniAPIError, MoloniClient

log = logging.getLogger("hava.customers")

SALE_TYPES = ("invoiceReceipts", "simplifiedInvoices", "invoices")
RETURN_TYPE = "creditNotes"
TZ = ZoneInfo("Europe/Lisbon")
GENERIC_NAMES = {"consumidor final", "cliente", "cliente final", "consumidor"}
SKIP_REF_PREFIXES = ("GC-SACO",)
NOT_BRANDS = {"alojamento", "vale", "saco", "portes", "roupa", "carro", "fw25"}
BRAND_ALIASES = {
    "INDI AND COLD": ["indi and cold", "indi & cold", "indi&cold", "indi cold", "indi e cold", "ind cold", "undi cold", "indicold", "indi"],
    "AMERICAN VINTAGE": ["american vintage", "americam vintage", "amv", "av"],
    "ESSENTIEL ANTWERP": ["essentiel antwerp", "essentiel"],
    "SKUNK FUNK": ["skunk funk", "skunkfunk"],
    "RAINS": ["rains"],
    "MAISON KIZO": ["maison kizo", "maizon kizo", "maizon"],
}
# Words in till line names → category, for lines without a real product.
CATEGORY_WORDS = {
    "CALCAS": ["calca", "calcas", "jeans", "pantalon", "pantalones", "pants", "trouser", "trousers", "leggings"],
    "CALCOES": ["calcoes", "shorts", "bermuda"],
    "SAIA": ["saia", "skirt"],
    "VESTIDO": ["vestido", "dress"],
    "MACACAO": ["macacao", "jumpsuit"],
    "CAMISA": ["camisa", "shirt"],
    "BLUSA": ["blusa", "top", "body"],
    "T-SHIRT": ["t-shirt", "tshirt", "tee", "t shirt"],
    "POLO": ["polo"],
    "MALHA": ["camisola", "malha", "pull", "sweater", "jersey", "jumper", "cardigan", "casaquinho", "sweat", "hoodie"],
    "CASACO": ["casaco", "blusao", "parka", "jacket", "jackets", "blazer", "coat", "coats", "abrigo", "sobretudo", "gabardine", "kispo", "colete", "chaqueta"],
    "CALCADO": ["sapato", "sapatos", "sapatilha", "sapatilhas", "bota", "botas", "sandalia", "sandalias", "tenis"],
    "MALA": ["mala", "bolsa", "saco", "bag", "mochila", "backpack", "carteira", "tote"],
    "ACESSORIOS": ["cinto", "lenco", "echarpe", "gorro", "chapeu", "luvas", "brinco", "brincos", "colar", "pulseira", "anel", "meias", "oculos"],
    "CASA": ["vela", "velas", "cesto", "tabua", "caneca", "copo", "prato", "taca", "cha"],
}
LETTER_SIZES = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL", "3XL", "TU", "OS"]
NUMERIC_SIZES = {str(n) for n in range(32, 50, 2)} | {str(n) for n in range(35, 47)}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id INTEGER PRIMARY KEY,
    number TEXT, name TEXT NOT NULL, vat TEXT, email TEXT, phone TEXT,
    generic INTEGER NOT NULL DEFAULT 0,
    consent INTEGER NOT NULL DEFAULT 0, consent_date TEXT,
    birthday TEXT,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL, date TEXT NOT NULL, channel TEXT, note TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    document_id INTEGER PRIMARY KEY,
    doc_type TEXT NOT NULL, customer_id INTEGER, date TEXT NOT NULL, time TEXT,
    value REAL NOT NULL, lastmodified TEXT
);
CREATE TABLE IF NOT EXISTS lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL, customer_id INTEGER, date TEXT NOT NULL, time TEXT,
    product_id INTEGER, category_id INTEGER, reference TEXT, name TEXT, brand TEXT, category TEXT, size TEXT,
    qty REAL NOT NULL, value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS lines_customer ON lines(customer_id, date);
CREATE INDEX IF NOT EXISTS lines_date ON lines(date);
CREATE INDEX IF NOT EXISTS documents_customer ON documents(customer_id, date);
CREATE TABLE IF NOT EXISTS categories (
    category_id INTEGER PRIMARY KEY, parent_id INTEGER NOT NULL, name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def fold(text: str) -> str:
    """Lowercase, no accents, single spaces."""
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", t).strip()


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(_SCHEMA)
    return db


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


# ── classifying a sale line ──────────────────────────────────────────────────


class Classifier:
    """Brand, category and size of a line, from the product's category tree or its name."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.cats = {r["category_id"]: (r["parent_id"], r["name"]) for r in db.execute("SELECT * FROM categories")}
        brands: dict[str, str] = {}
        for cid, (parent, name) in self.cats.items():
            if parent == 0 and fold(name) not in NOT_BRANDS:
                brands[fold(name)] = name.upper()
        for brand, aliases in BRAND_ALIASES.items():
            for a in aliases:
                brands[fold(a)] = brand
        # Longest first, so "american vintage" wins over a shorter overlapping name.
        self.brand_patterns = [
            (re.compile(r"(?<![a-z0-9])" + re.escape(k) + (r"(?![a-z0-9])" if len(k) < 4 else r"(?![a-z])")), v)
            for k, v in sorted(brands.items(), key=lambda kv: -len(kv[0]))
        ]
        self.cat_patterns = [
            (re.compile(r"(?<![a-z0-9])" + re.escape(w) + r"s?(?![a-z0-9])"), cat)
            for cat, words in CATEGORY_WORDS.items()
            for w in words
        ]

    def _top(self, category_id: int | None) -> tuple[str | None, str | None]:
        """(top-level name, direct category name) for a category id."""
        if not category_id or category_id not in self.cats:
            return None, None
        own = self.cats[category_id][1]
        cid, seen = category_id, 0
        while self.cats.get(cid, (0, ""))[0] and seen < 10:
            cid, seen = self.cats[cid][0], seen + 1
        return self.cats.get(cid, (0, None))[1], own

    def classify(self, reference: str, name: str, category_id: int | None) -> tuple[str, str, str]:
        folded = fold(name)
        top, own = self._top(category_id)
        brand = ""
        if top and fold(top) not in NOT_BRANDS:
            brand = top.upper()
        else:
            for pat, b in self.brand_patterns:
                if pat.search(folded):
                    brand = b
                    break
        category = ""
        # The product's own subcategory if it has one (names vary by supplier: JACKET, ABRIGO,
        # CASACO… → one canonical name), otherwise words in the till line.
        source = fold(own) if own and top and own != top else folded
        for pat, c in self.cat_patterns:
            if pat.search(source):
                category = c
                break
        if not category and own and top and own != top and not re.fullmatch(r"(fw|ss|aw)\d{2}", fold(own)):
            category = own.upper()
        return brand, category, size_of(reference, name)


def size_of(reference: str, name: str) -> str:
    last = (reference or "").rsplit("-", 1)[-1].upper()
    if "-" in (reference or "") and (last in LETTER_SIZES or last in NUMERIC_SIZES):
        return last
    tokens = re.findall(r"[a-z0-9]+", fold(name))
    for i, t in enumerate(tokens):
        if t.upper() in LETTER_SIZES and t not in ("os",):
            return t.upper()
    for i, t in enumerate(tokens):
        prev = tokens[i - 1] if i else ""
        if t in NUMERIC_SIZES and prev not in ("cor", "ref", "c"):
            return t
        if re.fullmatch(r"no?\d{2}", t) and t.lstrip("no") in NUMERIC_SIZES:  # "nº34" → "n34"
            return t.lstrip("no")
    return ""


# ── sync ─────────────────────────────────────────────────────────────────────


class Sync:
    def __init__(self, db: sqlite3.Connection, client: MoloniClient, company_id: int) -> None:
        self.db, self.m, self.cid = db, client, company_id

    async def categories(self) -> int:
        rows: list[dict[str, Any]] = []
        queue, seen = [0], set()
        while queue:
            parent = queue.pop()
            if parent in seen:
                continue
            seen.add(parent)
            items = await self.m.post_all_pages("productCategories/getAll", {"company_id": self.cid, "parent_id": parent})
            for c in items or []:
                rows.append(c)
                if int(c.get("num_categories") or 0) > 0:
                    queue.append(int(c["category_id"]))
        with self.db:
            self.db.execute("DELETE FROM categories")
            self.db.executemany(
                "INSERT OR REPLACE INTO categories VALUES (?,?,?)",
                [(int(c["category_id"]), int(c.get("parent_id") or 0), str(c.get("name", ""))) for c in rows],
            )
        return len(rows)

    async def customers(self) -> int:
        rows = await self.m.post_all_pages("customers/getAll", {"company_id": self.cid}, max_pages=400)
        with self.db:
            for c in rows or []:
                name = str(c.get("name", "")).strip()
                phone = str(c.get("phone") or "").strip() or str(c.get("contact_phone") or "").strip()
                email = str(c.get("email") or "").strip() or str(c.get("contact_email") or "").strip()
                self.db.execute(
                    """INSERT INTO customers (customer_id, number, name, vat, email, phone, generic, updated_at)
                       VALUES (?,?,?,?,?,?,?,?)
                       ON CONFLICT(customer_id) DO UPDATE SET number=excluded.number, name=excluded.name,
                         vat=excluded.vat, email=excluded.email, phone=excluded.phone,
                         generic=excluded.generic, updated_at=excluded.updated_at""",
                    (int(c["customer_id"]), str(c.get("number", "")), name, str(c.get("vat", "")), email, phone,
                     1 if fold(name) in GENERIC_NAMES else 0, time.time()),
                )
        return len(rows or [])

    async def documents(self, *, full: bool, days: int = 7) -> dict[str, int]:
        """Store every closed sale/return not stored yet or modified since."""
        listed: list[tuple[str, dict[str, Any]]] = []
        for doc_type in (*SALE_TYPES, RETURN_TYPE):
            if full:
                rows = await self.m.post_all_pages(f"{doc_type}/getAll", {"company_id": self.cid}, max_pages=2000)
                listed += [(doc_type, r) for r in rows or []]
            else:
                today = datetime.now(TZ).date()
                for k in range(days + 1):
                    d = (today - timedelta(days=k)).isoformat()
                    rows = await self.m.post_all_pages(f"{doc_type}/getAll", {"company_id": self.cid, "date": d})
                    listed += [(doc_type, r) for r in rows or [] if str(r.get("date", "")).startswith(d)]
        known = {r["document_id"]: r["lastmodified"] for r in self.db.execute("SELECT document_id, lastmodified FROM documents")}
        todo = [
            (t, r) for t, r in listed
            if int(r.get("status") or 0) == 1 and known.get(int(r["document_id"])) != str(r.get("lastmodified", ""))
        ]
        clf = Classifier(self.db)
        stored, failed = 0, 0
        for i, (doc_type, r) in enumerate(todo):
            try:
                doc = await self.m.post(f"{doc_type}/getOne", {"company_id": self.cid, "document_id": int(r["document_id"])})
                self._store(doc_type, doc, clf)
                stored += 1
            except MoloniAPIError as e:
                failed += 1
                log.warning("getOne %s %s failed: %s", doc_type, r.get("document_id"), e)
            if i % 200 == 199:
                log.info("customers sync: %d/%d documents", i + 1, len(todo))
        return {"listed": len(listed), "to_fetch": len(todo), "stored": stored, "failed": failed}

    def _store(self, doc_type: str, doc: dict[str, Any], clf: Classifier) -> None:
        sign = -1.0 if doc_type == RETURN_TYPE else 1.0
        did = int(doc["document_id"])
        cust = int(doc.get("customer_id") or 0) or None
        day = str(doc.get("date", ""))[:10]
        hour = ""
        lm = str(doc.get("lastmodified") or "")
        try:
            hour = datetime.fromisoformat(lm.replace("Z", "+00:00")).astimezone(TZ).strftime("%H:%M")
        except ValueError:
            pass
        total = sign * float(doc.get("net_value") or 0)
        products = doc.get("products") or []
        bases = [
            float(p.get("qty") or 0) * float(p.get("price") or 0) * (1 - float(p.get("discount") or 0) / 100)
            for p in products
        ]
        base_sum = sum(bases) or 1.0
        rows = []
        for p, base in zip(products, bases):
            ref = str(p.get("reference") or "")
            if ref.upper().startswith(SKIP_REF_PREFIXES):
                continue
            name = str(p.get("name") or "")
            cat_id = int(p.get("category_id") or 0) or None
            brand, category, size = clf.classify(ref, name, cat_id)
            rows.append((did, cust, day, hour, int(p.get("product_id") or 0), cat_id, ref, name, brand, category, size,
                         sign * float(p.get("qty") or 0), round(total * base / base_sum, 2)))
        with self.db:
            self.db.execute("DELETE FROM lines WHERE document_id=?", (did,))
            self.db.execute(
                "INSERT OR REPLACE INTO documents VALUES (?,?,?,?,?,?,?)",
                (did, doc_type, cust, day, hour, round(total, 2), lm),
            )
            self.db.executemany(
                "INSERT INTO lines (document_id, customer_id, date, time, product_id, category_id, reference, name,"
                " brand, category, size, qty, value) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )

    def reclassify(self) -> int:
        clf = Classifier(self.db)
        rows = self.db.execute("SELECT id, reference, name, category_id FROM lines").fetchall()
        with self.db:
            self.db.executemany(
                "UPDATE lines SET brand=?, category=?, size=? WHERE id=?",
                [(*clf.classify(r["reference"] or "", r["name"] or "", r["category_id"]), r["id"]) for r in rows],
            )
        return len(rows)

    async def run(self, *, full: bool = False) -> dict[str, Any]:
        t0 = time.monotonic()
        first = self.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
        out: dict[str, Any] = {"full": full or first}
        if full or first or not self.db.execute("SELECT 1 FROM categories LIMIT 1").fetchone():
            out["categories"] = await self.categories()
        out["customers"] = await self.customers()
        out["documents"] = await self.documents(full=full or first)
        out["seconds"] = round(time.monotonic() - t0)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES ('last_sync', ?)", (now_iso(),))
        return out


class DailySync:
    """Runs the incremental sync once a day (default 04:00 Lisbon) inside the hava container."""

    def __init__(self, path: Path, client: MoloniClient, company_id: int, at: str = "04:00") -> None:
        self.path, self.client, self.cid = path, client, company_id
        self.hour, self.minute = (int(x) for x in at.split(":"))

    async def run(self) -> None:
        while True:
            now = datetime.now(TZ)
            target = now.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            await asyncio.sleep((target - now).total_seconds())
            try:
                db = connect(self.path)
                try:
                    res = await Sync(db, self.client, self.cid).run()
                finally:
                    db.close()
                log.info("customers daily sync: %s", res)
            except Exception:  # noqa: BLE001 — never kill the container over a sync
                log.exception("customers daily sync failed")


# ── analysis ─────────────────────────────────────────────────────────────────

_WEEKDAYS = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]
_MONTHS = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
           "setembro", "outubro", "novembro", "dezembro"]


def _top(counter: Counter, n: int = 5) -> list[dict[str, Any]]:
    return [{"name": k, "value": round(v, 2)} for k, v in counter.most_common(n) if k]


def search(db: sqlite3.Connection, text: str, limit: int = 15) -> list[dict[str, Any]]:
    """Customers matching a name, phone or NIF. No contact details in the result."""
    q = fold(text)
    digits = re.sub(r"\D", "", text)
    rows = db.execute("SELECT * FROM customers WHERE generic=0").fetchall()
    hits = []
    for r in rows:
        name_ok = q and all(w in fold(r["name"]) for w in q.split())
        num_ok = len(digits) >= 4 and (digits in re.sub(r"\D", "", r["phone"] or "") or digits in (r["vat"] or ""))
        if name_ok or num_ok or not q:
            hits.append(r)
    stats = {
        r["customer_id"]: r
        for r in db.execute(
            "SELECT customer_id, COUNT(*) AS visits, MAX(date) AS last, ROUND(SUM(value),2) AS total "
            "FROM documents WHERE doc_type!='creditNotes' GROUP BY customer_id"
        )
    }
    out = []
    for r in hits:
        s = stats.get(r["customer_id"])
        out.append({
            "id": r["customer_id"], "name": r["name"], "nif": r["vat"] if r["vat"] != "999999990" else "",
            "visits": s["visits"] if s else 0, "last_purchase": s["last"] if s else None,
            "total_spent": s["total"] if s else 0, "consent": bool(r["consent"]),
        })
    out.sort(key=lambda x: (-(x["visits"]), x["name"]))
    return out[:limit]


def profile(db: sqlite3.Connection, customer_id: int, today: date | None = None) -> dict[str, Any]:
    c = db.execute("SELECT * FROM customers WHERE customer_id=?", (customer_id,)).fetchone()
    if c is None:
        raise KeyError(f"no customer {customer_id}")
    if c["generic"]:
        raise KeyError(f"{c['name']} is the generic buyer, not a customer")
    docs = db.execute(
        "SELECT * FROM documents WHERE customer_id=? ORDER BY date, time", (customer_id,)
    ).fetchall()
    lines = db.execute("SELECT * FROM lines WHERE customer_id=? ORDER BY date DESC, time DESC", (customer_id,)).fetchall()
    sales = [d for d in docs if d["doc_type"] != RETURN_TYPE]
    brands, cats, sizes = Counter(), Counter(), Counter()
    for l in lines:
        brands[l["brand"]] += l["value"]
        cats[l["category"]] += l["value"]
        if l["qty"] > 0:
            sizes[l["size"]] += l["qty"]
    wd = Counter(_WEEKDAYS[date.fromisoformat(d["date"]).weekday()] for d in sales)
    mo = Counter(_MONTHS[date.fromisoformat(d["date"]).month - 1] for d in sales)
    hours = Counter(int(d["time"][:2]) for d in sales if d["time"])
    today = today or datetime.now(TZ).date()
    last = sales[-1]["date"] if sales else None
    return {
        "id": c["customer_id"],
        "name": c["name"],
        "nif": c["vat"] if c["vat"] != "999999990" else "",
        "number": c["number"],
        "contacts": {"phone": c["phone"] or "", "email": c["email"] or ""},
        "consent": bool(c["consent"]),
        "consent_date": c["consent_date"],
        "birthday": c["birthday"],
        "total_spent": round(sum(d["value"] for d in docs), 2),
        "returns": round(-sum(d["value"] for d in docs if d["doc_type"] == RETURN_TYPE), 2),
        "visits": len(sales),
        "average_ticket": round(sum(d["value"] for d in sales) / len(sales), 2) if sales else 0,
        "first_purchase": sales[0]["date"] if sales else None,
        "last_purchase": last,
        "days_since_last": (today - date.fromisoformat(last)).days if last else None,
        "items": round(sum(l["qty"] for l in lines), 0),
        "favourite_brands": _top(brands),
        "favourite_categories": _top(cats),
        "sizes": [{"name": k, "qty": v} for k, v in sizes.most_common(3) if k],
        "usual_weekday": wd.most_common(1)[0][0] if wd else None,
        "usual_month": mo.most_common(1)[0][0] if mo else None,
        "usual_hour": f"{hours.most_common(1)[0][0]:02d}h" if hours else None,
        "recent_purchases": [
            {"date": l["date"], "reference": l["reference"], "name": l["name"], "brand": l["brand"],
             "size": l["size"], "qty": l["qty"], "value": l["value"]}
            for l in lines[:12]
        ],
        "notes": [dict(r) for r in db.execute(
            "SELECT created_at, note FROM notes WHERE customer_id=? ORDER BY id", (customer_id,))],
        "contacts_made": [dict(r) for r in db.execute(
            "SELECT date, channel, note FROM contacts WHERE customer_id=? ORDER BY date DESC LIMIT 5", (customer_id,))],
    }


def add_note(db: sqlite3.Connection, customer_id: int, note: str, birthday: str | None = None) -> dict[str, Any]:
    _real_customer(db, customer_id)
    with db:
        if note:
            db.execute("INSERT INTO notes (customer_id, note, created_at) VALUES (?,?,?)", (customer_id, note, now_iso()))
        if birthday:
            db.execute("UPDATE customers SET birthday=? WHERE customer_id=?", (_birthday(birthday), customer_id))
    return {"id": customer_id, "notes": db.execute("SELECT COUNT(*) FROM notes WHERE customer_id=?", (customer_id,)).fetchone()[0]}


def set_consent(db: sqlite3.Connection, customer_id: int, consent: bool) -> dict[str, Any]:
    _real_customer(db, customer_id)
    with db:
        db.execute("UPDATE customers SET consent=?, consent_date=? WHERE customer_id=?",
                   (1 if consent else 0, now_iso(), customer_id))
    return {"id": customer_id, "consent": consent, "consent_date": now_iso()}


def add_contact(db: sqlite3.Connection, customer_id: int, day: str, channel: str, note: str) -> dict[str, Any]:
    _real_customer(db, customer_id)
    d = date.fromisoformat(day) if day else datetime.now(TZ).date()
    with db:
        db.execute("INSERT INTO contacts (customer_id, date, channel, note, created_at) VALUES (?,?,?,?,?)",
                   (customer_id, d.isoformat(), channel, note, now_iso()))
    return {"id": customer_id, "date": d.isoformat(), "channel": channel}


def _real_customer(db: sqlite3.Connection, customer_id: int) -> None:
    c = db.execute("SELECT generic FROM customers WHERE customer_id=?", (customer_id,)).fetchone()
    if c is None:
        raise KeyError(f"no customer {customer_id}")
    if c["generic"]:
        raise KeyError("that is the generic buyer, not a customer")


def _birthday(text: str) -> str:
    """'1985-03-12', '12/03' or '03-12' → 'MM-DD'."""
    t = text.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return t[5:]
    m = re.fullmatch(r"(\d{1,2})[/.](\d{1,2})(?:[/.]\d{2,4})?", t)
    if m:
        return f"{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    if re.fullmatch(r"\d{2}-\d{2}", t):
        return t
    raise ValueError("birthday must be YYYY-MM-DD, DD/MM or MM-DD")


def trends(db: sqlite3.Connection, start: date, end: date) -> dict[str, Any]:
    span = (end - start).days + 1
    p0, p1 = start - timedelta(days=span), start - timedelta(days=1)

    def by(field: str, a: date, b: date) -> Counter:
        c = Counter()
        for r in db.execute(f"SELECT {field} AS k, SUM(value) AS v FROM lines WHERE date BETWEEN ? AND ? GROUP BY {field}",
                            (a.isoformat(), b.isoformat())):
            c[r["k"] or ""] += r["v"] or 0
        return c

    def growth(field: str) -> list[dict[str, Any]]:
        now, before = by(field, start, end), by(field, p0, p1)
        out = []
        for k in set(now) | set(before):
            if not k:
                continue
            a, b = now.get(k, 0), before.get(k, 0)
            out.append({"name": k, "period": round(a, 2), "previous": round(b, 2),
                        "change_pct": round((a - b) / b * 100) if b > 0 else None})
        out.sort(key=lambda x: -x["period"])
        return out[:12]

    months = Counter()
    years = set()
    for r in db.execute("SELECT substr(date,1,7) AS ym, SUM(value) AS v FROM lines GROUP BY ym"):
        months[int(r["ym"][5:7])] += r["v"] or 0
        years.add(r["ym"][:4])
    season = [{"month": _MONTHS[m - 1], "average": round(months[m] / max(len(years), 1), 2)} for m in range(1, 13)]

    today = datetime.now(TZ).date()
    last = {
        r["customer_id"]: r["last"]
        for r in db.execute(
            "SELECT d.customer_id, MAX(d.date) AS last FROM documents d JOIN customers c ON c.customer_id=d.customer_id "
            "WHERE c.generic=0 AND d.doc_type!='creditNotes' GROUP BY d.customer_id")
    }
    lapsed = [cid for cid, d in last.items() if 60 <= (today - date.fromisoformat(d)).days <= 90]
    consenting = {r["customer_id"]: r["name"] for r in db.execute("SELECT customer_id, name FROM customers WHERE consent=1")}

    period_docs = db.execute(
        "SELECT d.customer_id, d.value, c.generic FROM documents d LEFT JOIN customers c ON c.customer_id=d.customer_id "
        "WHERE d.doc_type!='creditNotes' AND d.date BETWEEN ? AND ?", (start.isoformat(), end.isoformat())).fetchall()
    first = {r["customer_id"]: r["first"] for r in db.execute(
        "SELECT customer_id, MIN(date) AS first FROM documents WHERE doc_type!='creditNotes' GROUP BY customer_id")}
    new, repeat, anon = set(), set(), 0.0
    val = defaultdict(float)
    for r in period_docs:
        if r["generic"] or r["generic"] is None:
            anon += r["value"]
            continue
        kind = "new" if first.get(r["customer_id"], "") >= start.isoformat() else "repeat"
        (new if kind == "new" else repeat).add(r["customer_id"])
        val[kind] += r["value"]
    return {
        "from": start.isoformat(), "to": end.isoformat(),
        "compared_with": {"from": p0.isoformat(), "to": p1.isoformat()},
        "brands": growth("brand"),
        "categories": growth("category"),
        "seasonality": season,
        "customers": {
            "new": len(new), "new_value": round(val["new"], 2),
            "repeat": len(repeat), "repeat_value": round(val["repeat"], 2),
            "anonymous_value": round(anon, 2),
        },
        "lapsed_60_90_days": {
            "total": len(lapsed),
            "with_consent": [
                {"id": cid, "name": consenting[cid], "last_purchase": last[cid]}
                for cid in sorted(lapsed, key=lambda x: last[x]) if cid in consenting
            ],
        },
    }


async def recent_arrivals(client: MoloniClient, company_id: int, db: sqlite3.Connection, since: date) -> dict[str, str]:
    """Brands whose supplier invoice was closed since `since` → closing date."""
    rows = await client.post("supplierInvoices/getAll", {"company_id": company_id, "qty": 50, "offset": 0})
    clf = Classifier(db)
    out: dict[str, str] = {}
    for r in rows or []:
        lm = str(r.get("lastmodified") or r.get("date") or "")[:10]
        if int(r.get("status") or 0) != 1 or lm < since.isoformat():
            continue
        doc = await client.post("supplierInvoices/getOne", {"company_id": company_id, "document_id": int(r["document_id"])})
        brands = Counter(clf.classify(str(p.get("reference") or ""), str(p.get("name") or ""),
                                      int(p.get("category_id") or 0) or None)[0] for p in (doc or {}).get("products", []))
        brands.pop("", None)
        if brands:
            b = brands.most_common(1)[0][0]
            out[b] = max(out.get(b, ""), lm)
    return out


def suggestions(db: sqlite3.Connection, day: date, arrivals: dict[str, str]) -> list[dict[str, Any]]:
    """Who to contact on `day` and why. Only customers with consent, not contacted in the last 15 days."""
    consenting = db.execute("SELECT * FROM customers WHERE consent=1 AND generic=0").fetchall()
    out = []
    for c in consenting:
        cid = c["customer_id"]
        recent = db.execute("SELECT MAX(date) FROM contacts WHERE customer_id=?", (cid,)).fetchone()[0]
        if recent and (day - date.fromisoformat(recent)).days < 15:
            continue
        sales = [r["date"] for r in db.execute(
            "SELECT date FROM documents WHERE customer_id=? AND doc_type!='creditNotes' ORDER BY date", (cid,))]
        reasons = []
        if (day - timedelta(days=7)).isoformat() in sales:
            reasons.append("pós-venda: comprou há 7 dias")
        if sales:
            gap = (day - date.fromisoformat(sales[-1])).days
            if 60 <= gap <= 90:
                reasons.append(f"não volta há {gap} dias")
        if c["birthday"] and c["birthday"] == day.strftime("%m-%d"):
            reasons.append("faz anos hoje")
        if arrivals:
            fav = [r["k"] for r in db.execute(
                "SELECT brand AS k, SUM(value) AS v FROM lines WHERE customer_id=? AND brand!='' "
                "GROUP BY brand ORDER BY v DESC LIMIT 3", (cid,))]
            for b in fav:
                if b in arrivals:
                    reasons.append(f"chegou {b} ({arrivals[b]}), uma das marcas preferidas")
        if reasons:
            out.append({"id": cid, "name": c["name"], "reasons": reasons, "last_purchase": sales[-1] if sales else None})
    out.sort(key=lambda x: (-len(x["reasons"]), x["name"]))
    return out
