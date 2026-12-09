from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from config import DATABASE_PATH

_PRICE_NUMBER = re.compile(r"\d+(?:[\s.,]\d{3})*(?:[.,]\d+)?")

_SEP = "\x1f" 

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS retailers (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        base_url TEXT NOT NULL
    );
    -- Category names are NOT unique (the same name can appear under different
    -- parents); the URL identifies a category.
    CREATE TABLE IF NOT EXISTS categories (
        id INTEGER PRIMARY KEY,
        retailer_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        FOREIGN KEY (retailer_id) REFERENCES retailers(id) ON DELETE CASCADE,
        UNIQUE (retailer_id, url)
    );
    CREATE TABLE IF NOT EXISTS products (
        id INTEGER PRIMARY KEY,
        product_url TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        price TEXT,
        price_value REAL,
        scraped_date TEXT,   -- YYYY-MM-DD
        scraped_time TEXT    -- HH:MM:SS
    );
    CREATE TABLE IF NOT EXISTS product_categories (
        product_id INTEGER NOT NULL,
        category_id INTEGER NOT NULL,
        PRIMARY KEY (product_id, category_id),
        FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
        FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
    );
    CREATE INDEX IF NOT EXISTS idx_products_name ON products(name COLLATE NOCASE);
    CREATE INDEX IF NOT EXISTS idx_pc_category ON product_categories(category_id, product_id);
"""


def _now_stamp():
    now = datetime.now()
    return (
        now.strftime("%Y-%m-%d"),
        now.strftime("%H:%M:%S"),
        now.strftime("%Y-%m-%d %H:%M:%S"),
    )


def _has_column(db, table, column):
    return any(row[1] == column for row in db.execute(f"PRAGMA table_info({table})"))


def parse_price(text):
    if text is None:
        return None
    match = _PRICE_NUMBER.search(str(text).replace("\xa0", " "))
    if not match:
        return None
    num = re.sub(r"\s+", "", match.group(0)).rstrip(".,")
    if not num:
        return None

    if "," in num and "." in num:
        dec = "," if num.rfind(",") > num.rfind(".") else "."
        thou = "." if dec == "," else ","
        num = num.replace(thou, "").replace(dec, ".")
    elif "," in num:
        head, _, tail = num.rpartition(",")
        if num.count(",") == 1 and len(tail) != 3:
            num = head + "." + tail
        else:
            num = num.replace(",", "")
    elif num.count(".") > 1:
        num = num.replace(".", "")

    try:
        return float(num)
    except ValueError:
        return None


def _like(term):
    escaped = (
        term.strip().casefold()
        .replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


def _casefold(val):
    return val.casefold() if isinstance(val, str) else val


class Database:
    def __init__(self, path=DATABASE_PATH):
        db_path = Path(path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.path = str(db_path)
        with self.connect() as db:
            db.executescript(_SCHEMA)
        self._migrate()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.create_function("CASEFOLD", 1, _casefold, deterministic=True)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA temp_store = MEMORY")
            with conn:
                yield conn
        finally:
            conn.close()

    def _migrate(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            cols = {row[1] for row in db.execute("PRAGMA table_info(products)")}
            if "price_value" not in cols:
                db.execute("ALTER TABLE products ADD COLUMN price_value REAL")
                rows = db.execute(
                    "SELECT id, price FROM products WHERE price IS NOT NULL AND price <> ''"
                ).fetchall()
                db.executemany(
                    "UPDATE products SET price_value = ? WHERE id = ?",
                    [(parse_price(price), pid) for pid, price in rows],
                )
            for column in ("scraped_date", "scraped_time"):
                if column not in cols:
                    db.execute(f"ALTER TABLE products ADD COLUMN {column} TEXT")
            db.execute("UPDATE products SET price = NULL WHERE price = ''")
            db.commit()
            table_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'categories'"
            ).fetchone()[0]

        if re.search(r"UNIQUE\s*\(\s*retailer_id\s*,\s*name\s*\)", table_sql, re.I):
            self._rebuild_categories_table()

    def _rebuild_categories_table(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN")
            try:
                db.execute("""
                    CREATE TABLE categories_new (
                        id INTEGER PRIMARY KEY,
                        retailer_id INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        url TEXT NOT NULL,
                        FOREIGN KEY (retailer_id) REFERENCES retailers(id) ON DELETE CASCADE,
                        UNIQUE (retailer_id, url)
                    )
                """)
                db.execute(
                    "INSERT INTO categories_new (id, retailer_id, name, url) "
                    "SELECT id, retailer_id, name, url FROM categories"
                )
                db.execute("DROP TABLE categories")
                db.execute("ALTER TABLE categories_new RENAME TO categories")
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        finally:
            db.execute("PRAGMA foreign_keys = ON")
            db.close()

    def get_or_create_retailer(self, name, base_url):
        with self.connect() as db:
            db.execute(
                """INSERT INTO retailers(name, base_url) VALUES (?, ?)
                   ON CONFLICT(name) DO UPDATE SET base_url=excluded.base_url""",
                (name, base_url),
            )
            return db.execute("SELECT id FROM retailers WHERE name = ?", (name,)).fetchone()[0]

    def save_categories(self, retailer_id, categories):
        with self.connect() as db:
            db.executemany(
                """INSERT INTO categories(retailer_id, name, url) VALUES (?, ?, ?)
                   ON CONFLICT(retailer_id, url) DO UPDATE SET name=excluded.name""",
                [(retailer_id, c["name"], c["url"]) for c in categories],
            )

    def get_categories(self, retailer_id, name_search="", url_search=""):
        sql = "SELECT id, name, url FROM categories WHERE retailer_id = ?"
        params = [retailer_id]
        if name_search.strip():
            sql += " AND CASEFOLD(name) LIKE ? ESCAPE '\\'"
            params.append(_like(name_search))
        if url_search.strip():
            sql += " AND CASEFOLD(url) LIKE ? ESCAPE '\\'"
            params.append(_like(url_search))
        sql += " ORDER BY name COLLATE NOCASE, url"
        with self.connect() as db:
            rows = db.execute(sql, params).fetchall()
        return [{"id": r[0], "name": r[1], "url": r[2]} for r in rows]

    def _upsert_product(self, db, category_id, product, stamp, legacy_column):
        price = product.get("price") or None
        price_val = product.get("price_value")
        if price_val is None and price:
            price_val = parse_price(price)
        date_s, time_s, full = stamp

        columns = ["product_url", "name", "price", "price_value", "scraped_date", "scraped_time"]
        values = [product["url"], product["name"], price, price_val, date_s, time_s]
        if legacy_column:
            columns.append("scraped_at")
            values.append(full)
        updates = ", ".join(f"{c}=excluded.{c}" for c in columns[1:])
        db.execute(
            f"INSERT INTO products({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)}) "
            f"ON CONFLICT(product_url) DO UPDATE SET {updates}",
            values,
        )
        pid = db.execute(
            "SELECT id FROM products WHERE product_url = ?", (product["url"],)
        ).fetchone()[0]
        db.execute(
            "INSERT OR IGNORE INTO product_categories(product_id, category_id) VALUES (?, ?)",
            (pid, category_id),
        )

    def save_products_batch(self, category_id, products):
        if not products:
            return
        stamp = _now_stamp()
        with self.connect() as db:
            legacy = _has_column(db, "products", "scraped_at")
            for p in products:
                self._upsert_product(db, category_id, p, stamp, legacy)

    def get_known_product_names(self, product_urls):
        if not product_urls:
            return {}
        found = {}
        urls = list(product_urls)
        with self.connect() as db:
            for i in range(0, len(urls), 400):
                chunk = urls[i:i + 400]
                ph = ",".join("?" for _ in chunk)
                for url, name in db.execute(
                    f"SELECT product_url, name FROM products WHERE product_url IN ({ph})", chunk
                ):
                    found[url] = name
        return found

    def link_existing_products_batch(self, category_id, product_urls):
        if not product_urls:
            return set()
        linked = set()
        urls = list(product_urls)
        with self.connect() as db:
            for i in range(0, len(urls), 400):
                chunk = urls[i:i + 400]
                ph = ",".join("?" for _ in chunk)
                rows = db.execute(
                    f"SELECT id, product_url FROM products WHERE product_url IN ({ph})", chunk
                ).fetchall()
                if rows:
                    db.executemany(
                        "INSERT OR IGNORE INTO product_categories(product_id, category_id) VALUES (?, ?)",
                        [(pid, category_id) for pid, _ in rows],
                    )
                    linked.update(url for _, url in rows)
        return linked

    @staticmethod
    def _effective_stamp_expr(db):
        if _has_column(db, "products", "scraped_at"):
            date_expr = "COALESCE(p.scraped_date, substr(p.scraped_at, 1, 10))"
            time_expr = "COALESCE(NULLIF(p.scraped_time, ''), substr(p.scraped_at, 12, 8), '00:00:00')"
        else:
            date_expr = "p.scraped_date"
            time_expr = "COALESCE(NULLIF(p.scraped_time, ''), '00:00:00')"
        return f"trim({date_expr} || ' ' || {time_expr})"

    @staticmethod
    def _retailer_id_from_url(url, retailers_by_host):
        host = (urlsplit(url or "").netloc or "").lower()
        if not host:
            return None
        if host in retailers_by_host:
            return retailers_by_host[host]
        for r_host, rid in retailers_by_host.items():
            if host == r_host or host.endswith("." + r_host):
                return rid
        return None

    def get_stale_products(self, max_age_days=7, product_ids=None):
        cutoff = (datetime.now() - timedelta(days=max_age_days)).strftime("%Y-%m-%d %H:%M:%S")
        with self.connect() as db:
            stamp_expr = self._effective_stamp_expr(db)
            retailers_by_host = {}
            retailer_names = {}
            for rid, rname, base_url in db.execute("SELECT id, name, base_url FROM retailers"):
                retailer_names[rid] = rname
                r_host = (urlsplit(base_url or "").netloc or "").lower()
                if r_host:
                    retailers_by_host[r_host] = rid

            where = [f"{stamp_expr} <> ''", f"{stamp_expr} < ?"]
            params = [cutoff]
            if product_ids is not None:
                ids = list(product_ids)
                if not ids:
                    return []
                ph = ",".join("?" for _ in ids)
                where.append(f"p.id IN ({ph})")
                params.extend(ids)

            stale_rows = db.execute(
                f"SELECT p.id, p.product_url, p.name FROM products p WHERE {' AND '.join(where)}",
                params,
            ).fetchall()
            if not stale_rows:
                return []

            stale_ids = [r[0] for r in stale_rows]
            cats_by_prod = {pid: [] for pid in stale_ids}
            linked_rids_by_prod = {pid: [] for pid in stale_ids}

            for i in range(0, len(stale_ids), 400):
                chunk = stale_ids[i:i + 400]
                ph = ",".join("?" for _ in chunk)
                cat_rows = db.execute(
                    f"""
                    SELECT pc.product_id, c.id, c.name, c.url, c.retailer_id
                    FROM product_categories pc
                    JOIN categories c ON c.id = pc.category_id
                    WHERE pc.product_id IN ({ph})
                    """,
                    chunk,
                ).fetchall()
                for pid, cid, cname, curl, crid in cat_rows:
                    cats_by_prod[pid].append({
                        "id": cid, "name": cname, "url": curl, "retailer_id": crid
                    })
                    if crid not in linked_rids_by_prod[pid]:
                        linked_rids_by_prod[pid].append(crid)

        results = []
        for pid, purl, pname in stale_rows:
            rid = self._retailer_id_from_url(purl, retailers_by_host)
            if rid is None and linked_rids_by_prod[pid]:
                rid = linked_rids_by_prod[pid][0]
            rname = retailer_names.get(rid) or "Unknown store"
            p_cats = [
                {"id": c["id"], "name": c["name"], "url": c["url"]}
                for c in cats_by_prod[pid]
                if rid is None or c["retailer_id"] == rid
            ] or [
                {"id": c["id"], "name": c["name"], "url": c["url"]}
                for c in cats_by_prod[pid]
            ]
            results.append({
                "id": pid,
                "product_url": purl,
                "name": pname,
                "retailer_id": rid,
                "retailer_name": rname,
                "categories": p_cats,
            })
        return results

    def delete_products_by_ids(self, product_ids):
        ids = list(product_ids)
        if not ids:
            return 0
        deleted = 0
        with self.connect() as db:
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                ph = ",".join("?" for _ in chunk)
                cur = db.execute(f"DELETE FROM products WHERE id IN ({ph})", chunk)
                deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        return deleted

    @staticmethod
    def _product_filters(name_search, url_search, category_search, retailer_id):
        where, params = [], []
        if retailer_id is not None:
            where.append("r.id = ?")
            params.append(retailer_id)
        if name_search.strip():
            where.append("CASEFOLD(p.name) LIKE ? ESCAPE '\\'")
            params.append(_like(name_search))
        if url_search.strip():
            where.append("CASEFOLD(p.product_url) LIKE ? ESCAPE '\\'")
            params.append(_like(url_search))
        if category_search.strip():
            where.append("""p.id IN (
                SELECT pc2.product_id FROM product_categories pc2
                JOIN categories c2 ON c2.id = pc2.category_id
                WHERE CASEFOLD(c2.name) LIKE ? ESCAPE '\\')""")
            params.append(_like(category_search))
        return (" AND ".join(where) or "1 = 1"), params

    _JOINS = """
        FROM products p
        JOIN product_categories pc ON pc.product_id = p.id
        JOIN categories c ON c.id = pc.category_id
        JOIN retailers r ON r.id = c.retailer_id
    """

    def count_products(self, name_search="", url_search="", category_search="", retailer_id=None):
        where, params = self._product_filters(name_search, url_search, category_search, retailer_id)
        with self.connect() as db:
            return db.execute(
                f"SELECT COUNT(DISTINCT p.id) {self._JOINS} WHERE {where}", params
            ).fetchone()[0]

    def search_products(self, name_search="", url_search="", category_search="", retailer_id=None, limit=None):
        
        where, params = self._product_filters(name_search, url_search, category_search, retailer_id)
        if limit:
            params = params + [int(limit)]
        with self.connect() as db:
            if _has_column(db, "products", "scraped_at"):
                date_expr = "COALESCE(p.scraped_date, substr(p.scraped_at, 1, 10))"
                time_expr = "COALESCE(p.scraped_time, substr(p.scraped_at, 12, 8))"
            else:
                date_expr, time_expr = "p.scraped_date", "p.scraped_time"
            sql = f"""
                SELECT p.id, GROUP_CONCAT(DISTINCT r.name), GROUP_CONCAT(c.name, char(31)),
                       p.name, p.price, {date_expr}, {time_expr}, p.product_url
                {self._JOINS}
                WHERE {where}
                GROUP BY p.id
                ORDER BY p.name COLLATE NOCASE
            """
            if limit:
                sql += " LIMIT ?"
            rows = db.execute(sql, params).fetchall()
        return [
            (pid, retailers,
             ", ".join(sorted((cats or "").split(_SEP), key=str.casefold)),
             name, price, date_s, time_s, url)
            for pid, retailers, cats, name, price, date_s, time_s, url in rows
        ]