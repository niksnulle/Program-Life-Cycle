from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
import re
import sqlite3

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
        scraped_at TEXT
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


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_price(text):
    """Turn '1 299,00 €' / '1,299.00' / '12,50' into a float (None if no number)."""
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
    """LIKE pattern for a case-insensitive (Unicode) 'contains' search."""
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
        """Commit on success, roll back on error, always close."""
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
            if "scraped_at" not in cols:
                db.execute("ALTER TABLE products ADD COLUMN scraped_at TEXT")
            db.execute("UPDATE products SET price = NULL WHERE price = ''")
            db.commit()
            table_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'categories'"
            ).fetchone()[0]

        if re.search(r"UNIQUE\s*\(\s*retailer_id\s*,\s*name\s*\)", table_sql, re.I):
            self._rebuild_categories_table()

    def _rebuild_categories_table(self):
        """Drop the old UNIQUE (retailer_id, name) constraint.

        SQLite cannot drop a constraint in place, so the table is rebuilt.
        Foreign keys are off meanwhile; otherwise DROP TABLE would cascade-delete
        every row of product_categories.
        """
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

    def _upsert_product(self, db, category_id, product, scraped_at):
        price = product.get("price") or None
        price_val = product.get("price_value")
        if price_val is None and price:
            price_val = parse_price(price)
        ts = product.get("scraped_at") or scraped_at

        db.execute(
            """INSERT INTO products(product_url, name, price, price_value, scraped_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(product_url) DO UPDATE SET
                   name=excluded.name, price=excluded.price,
                   price_value=excluded.price_value, scraped_at=excluded.scraped_at""",
            (product["url"], product["name"], price, price_val, ts),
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
        ts = _now()
        with self.connect() as db:
            for p in products:
                self._upsert_product(db, category_id, p, ts)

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

    def search_products(self, name_search="", url_search="", category_search="",
                        retailer_id=None, limit=None):
        """Rows: (id, retailers, categories, name, price, scraped_at, url).

        `limit` keeps the GUI fast on large databases; use count_products()
        for the real total.
        """
        where, params = self._product_filters(name_search, url_search, category_search, retailer_id)
        sql = f"""
            SELECT p.id, GROUP_CONCAT(DISTINCT r.name), GROUP_CONCAT(c.name, char(31)),
                   p.name, p.price, p.scraped_at, p.product_url
            {self._JOINS}
            WHERE {where}
            GROUP BY p.id
            ORDER BY p.name COLLATE NOCASE
        """
        if limit:
            sql += " LIMIT ?"
            params = params + [int(limit)]
        with self.connect() as db:
            rows = db.execute(sql, params).fetchall()
        return [
            (pid, retailers,
             ", ".join(sorted((cats or "").split(_SEP), key=str.casefold)),
             name, price, scraped_at, url)
            for pid, retailers, cats, name, price, scraped_at, url in rows
        ]
