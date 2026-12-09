from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import threading
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

from config import (
    HEADERS, MAX_PAGES, MAX_RETRIES, MAX_WORKERS, PAGE_QUERY_PARAMS,
    REFETCH_KNOWN_DETAIL_PAGES, REQUEST_DELAY, REQUEST_TIMEOUT,
    RETRY_BACKOFF, RETRY_STATUS_CODES, TRACKING_PARAMS,
)
from database import parse_price


class ScrapeCancelled(Exception):
    pass


class StoreScraper:
    _NAMED_PAGE_RE = re.compile(r"/(?:page|pg|lapa)/(\d+)(?=/|$)", re.IGNORECASE)
    _TITLE_SEP_RE = re.compile(r"\s+(?:-|–|—|\|)\s+")

    def __init__(self, retailer_name, retailer_config, database, cancel_event=None):
        self.retailer_name = retailer_name
        self.config = retailer_config
        self.database = database
        self.cancel_event = cancel_event or threading.Event()
        self._local = threading.local()
        self._sessions = []
        self._sessions_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._next_request_at = 0.0
        self._pool = None
        self._pool_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Cancellation, rate limiting, HTTP
    # ------------------------------------------------------------------
    def _check_cancelled(self):
        if self.cancel_event.is_set():
            raise ScrapeCancelled

    def _sleep(self, seconds):
        if seconds > 0 and self.cancel_event.wait(seconds):
            raise ScrapeCancelled
        self._check_cancelled()

    def _throttle(self):
        """Global limit: at most one request every REQUEST_DELAY seconds."""
        self._check_cancelled()
        if not REQUEST_DELAY or REQUEST_DELAY <= 0:
            return
        with self._rate_lock:
            now = time.monotonic()
            wait_for = max(0.0, self._next_request_at - now)
            self._next_request_at = max(now, self._next_request_at) + REQUEST_DELAY
        if wait_for > 0:
            self._sleep(wait_for)

    def _session(self):
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers.update(HEADERS)
            self._local.session = s
            with self._sessions_lock:
                self._sessions.append(s)
        return s

    def _get_pool(self):
        # One pool for the whole scraper. Its threads (and their thread-local
        # sessions) are reused; a new pool per page leaked a session per thread.
        with self._pool_lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)
            return self._pool

    def close(self):
        with self._pool_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            try:
                pool.shutdown(wait=True, cancel_futures=True)
            except TypeError:  # Python < 3.9
                pool.shutdown(wait=True)
        with self._sessions_lock:
            for s in self._sessions:
                try:
                    s.close()
                except Exception:
                    pass
            self._sessions.clear()

    def _get_soup(self, url):
        session = self._session()
        last_err = None
        for attempt in range(MAX_RETRIES + 1):
            self._throttle()
            retry_after = None
            try:
                resp = session.get(url, timeout=REQUEST_TIMEOUT)
                try:
                    resp.raise_for_status()
                    html = resp.text
                finally:
                    resp.close()
                return BeautifulSoup(html, "lxml")
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_err = exc
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else None
                if code not in RETRY_STATUS_CODES:
                    raise
                last_err = exc
                retry_after = exc.response.headers.get("Retry-After")
            if attempt < MAX_RETRIES:
                delay = (
                    min(float(retry_after), 60.0)
                    if retry_after and retry_after.replace(".", "", 1).isdigit()
                    else RETRY_BACKOFF * (2 ** attempt)
                )
                self._sleep(delay)
        raise last_err

    def _run_pool(self, items, fn, on_error=None):
        """Run fn(item) for every item in parallel; failed items are reported
        through on_error(item, exc) and skipped."""
        results = []
        if not items:
            return results
        pool = self._get_pool()
        futs = {pool.submit(fn, item): item for item in items}
        try:
            for fut in as_completed(futs):
                try:
                    results.append(fut.result())
                except ScrapeCancelled:
                    raise
                except Exception as exc:
                    if on_error:
                        on_error(futs[fut], exc)
        except BaseException:
            for f in futs:
                f.cancel()
            raise
        return results

    # ------------------------------------------------------------------
    # URL / text helpers
    # ------------------------------------------------------------------
    def _abs(self, href):
        return urljoin(self.config["base_url"].rstrip("/") + "/", href.strip())

    @staticmethod
    def _clean(val):
        return " ".join(val.replace("\xa0", " ").split()) if val else ""

    @staticmethod
    def _usable_href(href):
        """False for empty hrefs, '#', javascript:, mailto: and tel: links
        (they would otherwise resolve to the site's home page)."""
        h = (href or "").strip().lower()
        return bool(h) and not h.startswith(("#", "javascript:", "mailto:", "tel:"))

    @staticmethod
    def _norm_url(url):
        p = urlsplit(url.strip())
        pairs = parse_qsl(p.query, keep_blank_values=True)
        kept = [(k, v) for k, v in pairs if k.lower() not in TRACKING_PARAMS]
        q = urlencode(kept) if len(kept) != len(pairs) else p.query
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), q, ""))

    def _norm_link(self, href):
        return self._norm_url(self._abs(href))

    # ------------------------------------------------------------------
    # Categories
    # ------------------------------------------------------------------
    def _category_from_link(self, link):
        href = (link.get("href") or "").strip()
        if not self._usable_href(href):
            return None
        sel = self.config.get("category_name_selector")
        el = link.select_one(sel) if sel else None
        name = self._clean((el or link).get_text(" ", strip=True))
        return {"name": name, "url": self._norm_link(href)} if name else None

    def discover_categories(self, log_callback=None):
        log = log_callback or (lambda _: None)
        soup = self._get_soup(self.config["category_index_url"])
        found, seen_urls, seen_frags = [], set(), set()
        depth_req = self.config.get("category_url_depth")

        def add(cat):
            if not cat:
                return
            if depth_req is not None:
                parts = [x for x in urlsplit(cat["url"]).path.split("/") if x]
                if len(parts) != depth_req:
                    return
            key = cat["url"].casefold()
            if key not in seen_urls:
                seen_urls.add(key)
                found.append(cat)

        for link in soup.select(self.config["category_link_selector"]):
            add(self._category_from_link(link))

        # Baltic Data lazy-loads each category branch through fragment URLs;
        # walk them all (breadth first). The hrefs inside are the store's own.
        frag_sel = self.config.get("category_fragment_selector")
        pending = []
        if frag_sel:
            pending = [
                self._abs(n.get("data-tree-fragment-url"))
                for n in soup.select(frag_sel) if n.get("data-tree-fragment-url")
            ]
        del soup

        if pending:
            link_sel = self.config.get("fragment_category_link_selector", "a[href]")

            def fetch_frag(u):
                s = self._get_soup(u)
                cats = [self._category_from_link(a) for a in s.select(link_sel)]
                children = [
                    n.get("data-tree-fragment-url")
                    for n in s.select(frag_sel) if n.get("data-tree-fragment-url")
                ]
                del s
                return [c for c in cats if c], children

            while pending:
                self._check_cancelled()
                batch = list(dict.fromkeys(u for u in pending if u not in seen_frags))
                seen_frags.update(batch)
                pending = []
                for cats, children in self._run_pool(
                    batch, fetch_frag,
                    on_error=lambda u, exc: log(f"  Skipped category branch {u}: {exc}"),
                ):
                    for cat in cats:
                        add(cat)
                    pending.extend(self._abs(c) for c in children)

        return found

    # ------------------------------------------------------------------
    # Pagination
    #
    # Page numbers are only read from EXPLICIT markers: /page/N, /pg/N,
    # /lapa/N, a ?page=N style parameter, a data-page attribute, or "/N"
    # appended to the category's own path. A trailing number on its own is
    # NOT a page number: it is usually the category's ID.
    # ------------------------------------------------------------------
    @staticmethod
    def _path_page(path, base_path):
        """N if path is exactly '<base_path>/N', else None."""
        path = path.rstrip("/").lower()
        prefix = base_path + "/"
        if path.startswith(prefix):
            rest = path[len(prefix):]
            if rest.isdigit():
                return int(rest)
        return None

    @classmethod
    def _page_number(cls, url, base_path=None, link=None):
        p = urlsplit(url)
        m = cls._NAMED_PAGE_RE.search(p.path)
        if m:
            return int(m.group(1))
        for k, v in parse_qsl(p.query):
            if k.lower() in PAGE_QUERY_PARAMS and v.isdigit():
                return int(v)
        if base_path is not None:
            n = cls._path_page(p.path, base_path)
            if n is not None:
                return n
        if link is not None:
            for attr in ("data-product-listing-page", "data-page"):
                raw = (link.get(attr) or "").strip()
                if raw.isdigit():
                    return int(raw)
        return 1

    @classmethod
    def _page_family(cls, url, base_path=None):
        """The URL with its page number removed: identifies 'the same listing'."""
        p = urlsplit(url)
        path = cls._NAMED_PAGE_RE.sub("", p.path).rstrip("/").lower()
        if base_path is not None and cls._path_page(path, base_path) is not None:
            path = base_path
        query = sorted(
            (k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
            if k.lower() not in PAGE_QUERY_PARAMS
        )
        return path, tuple(query)

    @staticmethod
    def _disabled(link):
        classes = " ".join(link.get("class") or []).lower().split()
        return (
            link.has_attr("disabled")
            or (link.get("aria-disabled") or "").strip().lower() == "true"
            or "disabled" in classes
        )

    def _next_page(self, soup, current_url, base_path):
        sel = self.config.get("next_page_selector")
        match_type = self.config.get("next_page_match")
        expected = self._clean(self.config.get("next_page_text", "")).casefold()
        candidates, seen = [], set()

        def add(link):
            if self._disabled(link):
                return
            href = (link.get("href") or "").strip()
            if self._usable_href(href) and href not in seen:
                seen.add(href)
                candidates.append((href, link))

        if sel:
            for link in soup.select(sel):
                if match_type in ("text", "span_text") and expected:
                    txt = self._clean(link.get_text(" ", strip=True)).casefold()
                    span = link.select_one("span")
                    stxt = self._clean(span.get_text(" ", strip=True)).casefold() if span else ""
                    if expected not in txt and expected not in stxt:
                        continue
                add(link)

        for link in soup.select(
            'a[rel~="next"][href], a[data-product-listing-page][href], '
            'a[href*="/page/"], a[href*="/pg/"], a[href*="/lapa/"], '
            'a[href*="page="], a[href*="p="], a[href*="lapa="], a[href*="offset="]'
        ):
            add(link)

        cur = urlsplit(current_url)
        cur_path = cur.path.rstrip("/").lower()
        cur_fam = self._page_family(current_url, base_path)
        cur_num = self._page_number(current_url, base_path)
        strict, loose = [], []

        for href, link in candidates:
            if href.startswith(("http://", "https://", "//", "/")):
                nxt = urljoin(self.config["base_url"].rstrip("/") + "/", href)
            elif href.startswith(("categories/", "cenas/", "products/", "lv/")):
                nxt = self._abs(href)
            else:
                nxt = urljoin(current_url, href)

            nxt = self._norm_url(nxt)
            if nxt.rstrip("/") == current_url.rstrip("/"):
                continue
            nxt_parts = urlsplit(nxt)
            if nxt_parts.netloc.lower() != cur.netloc.lower():
                continue
            nxt_num = self._page_number(nxt, base_path, link)
            if nxt_num <= cur_num:
                continue
            if self._page_family(nxt, base_path) == cur_fam:
                strict.append((nxt_num, nxt))
            elif nxt_parts.path.rstrip("/").lower() == cur_path:
                loose.append((nxt_num, nxt))

        pool = strict or loose
        if not pool:
            return None
        pool.sort(key=lambda item: item[0])
        return pool[0][1]

    # ------------------------------------------------------------------
    # Products
    # ------------------------------------------------------------------
    def _cards(self, soup):
        """The product cards of a listing page.

        With "product_card_anchor_selector" configured, a card is found from its
        own product link: the largest surrounding element that still contains
        just that one product (one such link, and no second price). That does
        not depend on the class of the card's outer element.

        "product_card_selector" is used when no anchor selector is set, and
        otherwise adds any card the anchors missed (e.g. a card without a title
        link).
        """
        cfg = self.config
        anchor_sel = cfg.get("product_card_anchor_selector")
        card_sel = cfg.get("product_card_selector")
        cards = []
        if anchor_sel:
            price_sel = cfg.get("product_price_selector")
            seen = set()
            for anchor in soup.select(anchor_sel):
                card = anchor
                for _ in range(8):
                    parent = card.parent
                    if parent is None or parent.name in ("body", "html", "[document]"):
                        break
                    if len(parent.select(anchor_sel)) > 1:
                        break
                    if price_sel and len(parent.select(price_sel)) > 1:
                        break
                    card = parent
                if id(card) not in seen:
                    seen.add(id(card))
                    cards.append(card)
        if card_sel:
            covered = {id(c) for c in cards}
            for extra in soup.select(card_sel):
                if id(extra) in covered:
                    continue
                if any(id(parent) in covered for parent in extra.parents):
                    continue                      # inside a card found via its anchor
                if anchor_sel and extra.select_one(anchor_sel) is not None:
                    continue                      # contains one: that card is already known
                cards.append(extra)
        return cards

    def _listing_products(self, soup):
        cfg = self.config
        out = []
        for card in self._cards(soup):
            link = card.select_one(cfg["product_link_selector"])
            if not link or not self._usable_href(link.get("href")):
                continue
            name_attr = cfg.get("product_name_attribute")
            name = (name_attr and (link.get(name_attr) or card.get(name_attr))) or ""
            name_sels = cfg.get("product_name_selector") or []
            if isinstance(name_sels, str):
                name_sels = [name_sels]
            for sel in name_sels:          # tried in order until one gives a name
                if name:
                    break
                el = card.select_one(sel)
                if el:
                    name = (
                        (el.get(name_attr, "") if name_attr else "")
                        or el.get_text(" ", strip=True)
                        or el.get("title") or el.get("alt") or el.get("aria-label") or ""
                    )

            price_attr = cfg.get("product_price_attribute")
            price = card.get(price_attr, "") if price_attr else ""
            if not price and cfg.get("product_price_selector"):
                el = card.select_one(cfg["product_price_selector"])
                if el:
                    price = el.get_text(" ", strip=True)

            name = self._clean(name)
            price = self._clean(price)
            if name:
                out.append({
                    "url": self._norm_link(link["href"]),
                    "name": name,
                    "price": price or None,
                    "price_value": parse_price(price),
                })
        return out

    @classmethod
    def _name_from_title(cls, title):
        """'<name> - <site>' -> '<name>'. Only the LAST separator is removed, so
        separators inside the product name are kept exactly as written."""
        seps = list(cls._TITLE_SEP_RE.finditer(title))
        if not seps:
            return title
        return title[:seps[-1].start()].strip() or title

    def _detail_product(self, product_url):
        soup = self._get_soup(product_url)
        name = ""
        for sel in (s.strip() for s in self.config["detail_name_selector"].split(",") if s.strip()):
            el = soup.select_one(sel)
            if not el:
                continue
            txt = self._clean(el.get_text(" ", strip=True))
            if not txt:
                continue
            name = self._name_from_title(txt) if el.name == "title" else txt
            if name:
                break

        price_el = soup.select_one(self.config["detail_price_selector"])
        price = self._clean(price_el.get_text(" ", strip=True)) if price_el else ""
        del soup
        if not name:
            return None
        return {
            "url": product_url,
            "name": name,
            "price": price or None,
            "price_value": parse_price(price),
        }

    def scrape_category(self, category_id, category_url, max_products=0,
                        progress_callback=None, log_callback=None):
        log = log_callback or (lambda _: None)
        page_url = category_url
        base_path = urlsplit(category_url).path.rstrip("/").lower()
        visited_pages = set()
        seen_products = set()   # every product URL already handled in this category
        saved = 0

        def left():
            return None if not max_products else max(0, max_products - saved)

        def record(names):
            nonlocal saved
            for name in names:
                saved += 1
                if progress_callback:
                    progress_callback(saved, name)
                if max_products and saved >= max_products:
                    return True
            return False

        for _ in range(MAX_PAGES):
            self._check_cancelled()
            if left() == 0 or not page_url or page_url in visited_pages:
                break
            visited_pages.add(page_url)

            try:
                soup = self._get_soup(page_url)
            except ScrapeCancelled:
                raise
            except requests.RequestException as exc:
                log(f"  Could not load {page_url}: {exc} (stopping this category here)")
                break

            nxt = self._next_page(soup, page_url, base_path)
            first_page = len(visited_pages) == 1

            if self.config["product_method"] == "listing":
                lim = left()
                batch = []
                for prod in self._listing_products(soup):
                    if lim is not None and len(batch) >= lim:
                        break
                    if prod["url"] not in seen_products:
                        seen_products.add(prod["url"])
                        batch.append(prod)
                if first_page and not batch:
                    title = self._clean(soup.title.get_text()) if soup.title else "(no title)"
                    log(f"  No products matched on {page_url} "
                        f"(page title: {title!r}, {len(str(soup))} characters of HTML; "
                        f"a very short page usually means the site blocked the request)")
                del soup
                if batch:
                    self.database.save_products_batch(category_id, batch)
                    if record([p["name"] for p in batch]):
                        return saved
            else:
                urls = []
                for link in soup.select(self.config["product_link_selector"]):
                    href = (link.get("href") or "").strip()
                    if self._usable_href(href):
                        u = self._norm_link(href)
                        if u not in seen_products:
                            seen_products.add(u)
                            urls.append(u)
                if first_page and not urls:
                    title = self._clean(soup.title.get_text()) if soup.title else "(no title)"
                    log(f"  No product links matched on {page_url} (page title: {title!r})")
                del soup

                to_fetch = urls
                if not REFETCH_KNOWN_DETAIL_PAGES and urls:
                    known = self.database.get_known_product_names(urls)
                    if known:
                        lim = left()
                        known_urls = [u for u in urls if u in known]
                        if lim is not None:
                            known_urls = known_urls[:lim]
                        if known_urls:
                            linked = self.database.link_existing_products_batch(category_id, known_urls)
                            if record([known[u] for u in known_urls if u in linked]):
                                return saved
                        to_fetch = [u for u in urls if u not in known]

                lim = left()
                if lim is not None:
                    to_fetch = to_fetch[:lim]

                if to_fetch:
                    fetched = {
                        p["url"]: p
                        for p in self._run_pool(
                            to_fetch,
                            self._detail_product,
                            on_error=lambda u, exc: log(f"  Skipped {u}: {exc}"),
                        )
                        if p
                    }
                    ordered = [fetched[u] for u in to_fetch if u in fetched]
                    del fetched
                    if ordered:
                        self.database.save_products_batch(category_id, ordered)
                        if record([p["name"] for p in ordered]):
                            return saved

            if left() == 0 or not nxt or nxt in visited_pages:
                break
            page_url = nxt

        return saved