import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import urlsplit
import webbrowser

from automation import StaleProductAutomation
from config import AUTO_CHECK_INTERVAL_MINUTES, RETAILERS
from database import Database
from scraper import ScrapeCancelled, StoreScraper

DISPLAY_LIMIT = 500
MAX_LOG_LINES = 1000
LIVE_REFRESH_SECONDS = 3.0   
FILTER_DEBOUNCE_MS = 250 
_SELECTION_MODIFIERS = 0x0001 | 0x0004 | (0x0008 if sys.platform == "darwin" else 0)

class ScraperApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Store Scraper")
        self.root.geometry("1120x760")
        self.root.minsize(850, 600)

        self.database = Database()
        self.events = queue.Queue()
        self.displayed_categories = []
        self.selected_category_urls = set()
        self._syncing_selection = False
        self.retailer_ids = {}

        self._products_dirty = False
        self._last_product_refresh = 0.0
        self._refresh_job = None
        self._loading_categories = False
        self._manual_scraping = False
        self._auto_running = False
        self._auto_timer_job = None
        self._app_closing = threading.Event()
        self._cancel_scrape = threading.Event()

        self.retailer_var = tk.StringVar(value=list(RETAILERS)[0])
        self.product_retailer_var = tk.StringVar(value="All retailers")
        self.max_products_var = tk.StringVar(value="0")
        self.status_var = tk.StringVar(value="Ready")

        self.category_name_var = tk.StringVar()
        self.category_url_var = tk.StringVar()
        self.product_name_var = tk.StringVar()
        self.product_url_var = tk.StringVar()
        self.product_category_var = tk.StringVar()

        for name, cfg in RETAILERS.items():
            self.retailer_ids[name] = self.database.get_or_create_retailer(name, cfg["base_url"])

        self._build_ui()
        self._filter_categories()
        self._refresh_products()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._process_events)
        self.root.after(1000, self._trigger_auto_check)

    def _on_close(self):
        self._app_closing.set()
        self._cancel_scrape.set()
        if self._auto_timer_job is not None:
            self.root.after_cancel(self._auto_timer_job)
            self._auto_timer_job = None
        self.root.destroy()

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)

        top = ttk.Frame(outer)
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Retailer to scrape:").pack(side="left")
        box = ttk.Combobox(
            top, textvariable=self.retailer_var, values=list(RETAILERS), state="readonly", width=25
        )
        box.pack(side="left", padx=8)
        box.bind("<<ComboboxSelected>>", lambda _e: self._on_retailer_changed())
        self.load_button = ttk.Button(top, text="Load / refresh categories", command=self.load_categories)
        self.load_button.pack(side="left", padx=5)

        self.pages = ttk.Notebook(outer)
        self.pages.pack(fill="both", expand=True)
        self.pages.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self.categories_page = ttk.Frame(self.pages, padding=10)
        self.products_page = ttk.Frame(self.pages, padding=10)
        self.pages.add(self.categories_page, text="Categories")
        self.pages.add(self.products_page, text="All products")

        self._build_categories_page()
        self._build_products_page()

        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(8, 0))
        ttk.Label(footer, text="Max products per category (0 = unlimited):").pack(side="left")
        ttk.Entry(footer, textvariable=self.max_products_var, width=9).pack(side="left", padx=8)
        self.start_button = ttk.Button(footer, text="Start scraping", command=self.start_scraping)
        self.start_button.pack(side="left", padx=(4, 6))
        self.stop_button = ttk.Button(footer, text="Stop", command=self.stop_scraping, state="disabled")
        self.stop_button.pack(side="left", padx=(0, 12))
        self.progress = ttk.Progressbar(footer, mode="indeterminate", length=180)
        self.progress.pack(side="left", padx=5, fill="x", expand=True)

        ttk.Label(outer, textvariable=self.status_var).pack(anchor="w", pady=(6, 2))
        log_frame = ttk.Frame(outer)
        log_frame.pack(fill="both", expand=False)
        self.log = tk.Text(log_frame, height=6, wrap="word", state="disabled")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _build_categories_page(self):
        frame = self.categories_page
        filters = ttk.LabelFrame(frame, text="Category search", padding=8)
        filters.pack(fill="x", pady=(0, 8))

        ttk.Label(filters, text="Name contains:").grid(row=0, column=0, sticky="w")
        e_name = ttk.Entry(filters, textvariable=self.category_name_var)
        e_name.grid(row=0, column=1, sticky="ew", padx=(5, 14))
        e_name.bind("<KeyRelease>", lambda _e: self._filter_categories())

        ttk.Label(filters, text="URL contains:").grid(row=0, column=2, sticky="w")
        e_url = ttk.Entry(filters, textvariable=self.category_url_var)
        e_url.grid(row=0, column=3, sticky="ew", padx=5)
        e_url.bind("<KeyRelease>", lambda _e: self._filter_categories())
        filters.columnconfigure(1, weight=1)
        filters.columnconfigure(3, weight=2)

        self.category_list = tk.Listbox(frame, selectmode=tk.EXTENDED, height=16, exportselection=False)
        self.category_list.bind("<Button-1>", self._on_category_click)
        self.category_list.bind("<<ListboxSelect>>", self._on_listbox_select)

        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.category_list.yview)
        self.category_list.configure(yscrollcommand=scroll.set)
        self.category_list.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        actions = ttk.Frame(frame)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Button(actions, text="Select all shown", command=self._select_all).pack(side="left")
        ttk.Button(actions, text="Clear selection", command=self._clear_selection).pack(side="left", padx=6)
        ttk.Label(actions, text="Click to toggle (Shift+Click for range)").pack(side="left", padx=(8, 0))
        self.category_count_var = tk.StringVar(value="0 selected / 0 categories")
        ttk.Label(actions, textvariable=self.category_count_var).pack(side="right")

    def _build_products_page(self):
        frame = self.products_page
        filters = ttk.LabelFrame(frame, text="Product search options", padding=8)
        filters.pack(fill="x", pady=(0, 8))

        ttk.Label(filters, text="Retailer:").grid(row=0, column=0, sticky="w")
        r_box = ttk.Combobox(
            filters, textvariable=self.product_retailer_var,
            values=["All retailers"] + list(RETAILERS), state="readonly", width=22
        )
        r_box.grid(row=0, column=1, sticky="w", padx=5)
        r_box.bind("<<ComboboxSelected>>", lambda _e: self._refresh_products())

        ttk.Label(filters, text="Product name:").grid(row=0, column=2, sticky="w")
        e_name = ttk.Entry(filters, textvariable=self.product_name_var)
        e_name.grid(row=0, column=3, sticky="ew", padx=5)
        e_name.bind("<KeyRelease>", self._schedule_product_refresh)

        ttk.Label(filters, text="Category:").grid(row=1, column=0, sticky="w", pady=(7, 0))
        e_cat = ttk.Entry(filters, textvariable=self.product_category_var)
        e_cat.grid(row=1, column=1, sticky="ew", padx=5, pady=(7, 0))
        e_cat.bind("<KeyRelease>", self._schedule_product_refresh)

        ttk.Label(filters, text="Product URL:").grid(row=1, column=2, sticky="w", pady=(7, 0))
        e_url = ttk.Entry(filters, textvariable=self.product_url_var)
        e_url.grid(row=1, column=3, sticky="ew", padx=5, pady=(7, 0))
        e_url.bind("<KeyRelease>", self._schedule_product_refresh)

        filters.columnconfigure(1, weight=1)
        filters.columnconfigure(3, weight=2)

        table_frame = ttk.Frame(frame)
        table_frame.pack(fill="both", expand=True)
        cols = ("retailer", "category", "name", "price", "scraped_date", "scraped_time", "url")
        self.product_tree = ttk.Treeview(table_frame, columns=cols, show="headings", height=20)
        headers = {
            "retailer": "Retailer", "category": "Category", "name": "Product",
            "price": "Price", "scraped_date": "Date", "scraped_time": "Time", "url": "Product URL",
        }
        widths = {
            "retailer": 120, "category": 150, "name": 220,
            "price": 85, "scraped_date": 90, "scraped_time": 70, "url": 280,
        }
        for c in cols:
            self.product_tree.heading(c, text=headers[c])
            self.product_tree.column(c, width=widths[c], minwidth=80, anchor="e" if c == "price" else "w")

        self.product_tree.bind("<Double-1>", self._on_product_double_click)
        self.product_tree.bind("<Button-3>", self._on_product_right_click)
        self.product_tree.bind("<Button-2>", self._on_product_right_click)

        self.product_menu = tk.Menu(self.product_tree, tearoff=0)
        self.product_menu.add_command(label="Open in browser", command=self._open_selected_url)
        self.product_menu.add_command(label="Copy URL", command=self._copy_selected_url)

        y_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.product_tree.yview)
        x_scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.product_tree.xview)
        self.product_tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.product_tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        bottom = ttk.Frame(frame)
        bottom.pack(fill="x", pady=(6, 0))
        ttk.Label(bottom, text="Double-click a row to open its product page in your browser.").pack(side="left")
        self.product_count_var = tk.StringVar(value="0 products")
        ttk.Label(bottom, textvariable=self.product_count_var).pack(side="right")

    def _selected_row_url(self, item_id=None):
        if item_id is None:
            sel = self.product_tree.selection()
            if not sel:
                return ""
            item_id = sel[0]
        vals = self.product_tree.item(item_id, "values")
        url = (vals[6] or "").strip() if vals and len(vals) >= 7 else ""
        return url if urlsplit(url).scheme.lower() in ("http", "https") else ""

    def _open_selected_url(self, item_id=None):
        url = self._selected_row_url(item_id)
        if url:
            webbrowser.open(url, new=2)
            self.status_var.set(f"Opened in browser: {url}")

    def _copy_selected_url(self):
        url = self._selected_row_url()
        if url:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            self.status_var.set(f"Copied URL: {url}")

    def _on_product_double_click(self, event):
        row = self.product_tree.identify_row(event.y)
        if row:
            self.product_tree.selection_set(row)
            self._open_selected_url(row)

    def _on_product_right_click(self, event):
        row = self.product_tree.identify_row(event.y)
        if row:
            self.product_tree.selection_set(row)
            if self._selected_row_url(row):
                try:
                    self.product_menu.tk_popup(event.x_root, event.y_root)
                finally:
                    self.product_menu.grab_release()

    def _update_category_count(self):
        shown = len(self.displayed_categories)
        shown_urls = {c["url"] for c in self.displayed_categories}
        sel_shown = len(self.selected_category_urls & shown_urls)
        total_sel = len(self.selected_category_urls)
        extra = f" ({sel_shown} shown)" if total_sel != sel_shown else ""
        self.category_count_var.set(f"{total_sel} selected{extra} / {shown} categories shown")

    def _set_listbox_selection(self, fn):
        self._syncing_selection = True
        try:
            fn()
        finally:
            self._syncing_selection = False
        self._update_category_count()

    def _on_category_click(self, event):
        if event.state & _SELECTION_MODIFIERS:
            return
        idx = self.category_list.nearest(event.y)
        if not (0 <= idx < len(self.displayed_categories)):
            return
        box = self.category_list.bbox(idx)
        if not box or not (box[1] <= event.y < box[1] + box[3]):
            return "break"
        self.category_list.focus_set()
        url = self.displayed_categories[idx]["url"]

        def toggle():
            if idx in self.category_list.curselection():
                self.category_list.selection_clear(idx)
                self.selected_category_urls.discard(url)
            else:
                self.category_list.selection_set(idx)
                self.selected_category_urls.add(url)

        self._set_listbox_selection(toggle)
        return "break"

    def _on_listbox_select(self, _event=None):
        if self._syncing_selection:
            return
        shown_urls = {c["url"] for c in self.displayed_categories}
        self.selected_category_urls -= shown_urls
        for idx in self.category_list.curselection():
            if 0 <= idx < len(self.displayed_categories):
                self.selected_category_urls.add(self.displayed_categories[idx]["url"])
        self._update_category_count()

    def _on_retailer_changed(self):
        self.selected_category_urls.clear()
        self._filter_categories()

    def _filter_categories(self):
        rid = self.retailer_ids[self.retailer_var.get()]
        self.displayed_categories = self.database.get_categories(
            rid, self.category_name_var.get(), self.category_url_var.get()
        )
        counts = {}
        for c in self.displayed_categories:
            k = c["name"].casefold()
            counts[k] = counts.get(k, 0) + 1

        def rebuild():
            self.category_list.delete(0, tk.END)
            for idx, c in enumerate(self.displayed_categories):
                label = c["name"]
                if counts[c["name"].casefold()] > 1:
                    label += f"   ({urlsplit(c['url']).path or c['url']})"
                self.category_list.insert(tk.END, label)
                if c["url"] in self.selected_category_urls:
                    self.category_list.selection_set(idx)

        self._set_listbox_selection(rebuild)

    def _select_all(self):
        def select():
            self.category_list.select_set(0, tk.END)
            self.selected_category_urls.update(c["url"] for c in self.displayed_categories)
        self._set_listbox_selection(select)

    def _clear_selection(self):
        def clear():
            self.category_list.selection_clear(0, tk.END)
            self.selected_category_urls -= {c["url"] for c in self.displayed_categories}
        self._set_listbox_selection(clear)

    def _schedule_product_refresh(self, _event=None):
        """Search shortly after typing stops instead of on every key press."""
        if self._refresh_job is not None:
            self.root.after_cancel(self._refresh_job)
        self._refresh_job = self.root.after(FILTER_DEBOUNCE_MS, self._refresh_products)

    def _refresh_products(self):
        if self._refresh_job is not None:
            self.root.after_cancel(self._refresh_job)
            self._refresh_job = None
        rid = self.retailer_ids.get(self.product_retailer_var.get())
        filters = (
            self.product_name_var.get(),
            self.product_url_var.get(),
            self.product_category_var.get(),
        )
        total = self.database.count_products(*filters, retailer_id=rid)
        rows = self.database.search_products(*filters, retailer_id=rid, limit=DISPLAY_LIMIT)
        self.product_tree.delete(*self.product_tree.get_children())
        for _pid, retailer, category, name, price, scraped_date, scraped_time, url in rows:
            self.product_tree.insert(
                "", tk.END,
                values=(retailer or "", category or "", name, price or "",
                        scraped_date or "", scraped_time or "", url),
            )
        if total > DISPLAY_LIMIT:
            self.product_count_var.set(f"Showing {DISPLAY_LIMIT} of {total} products")
        else:
            self.product_count_var.set(f"{total} products shown")
        self._products_dirty = False
        self._last_product_refresh = time.monotonic()

    def _on_tab_changed(self, _event=None):
        if self._products_dirty and self.pages.select() == str(self.products_page):
            self._refresh_products()

    def _log(self, msg):
        self.log.configure(state="normal")
        self.log.insert(tk.END, msg + "\n")
        lines = int(self.log.index("end-1c").split(".")[0])
        if lines > MAX_LOG_LINES:
            self.log.delete("1.0", f"{lines - MAX_LOG_LINES + 1}.0")
        self.log.see(tk.END)
        self.log.configure(state="disabled")

    def _run_bg(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _sync_scrape_controls(self):
        busy = self._manual_scraping or self._auto_running
        self.start_button.configure(state="disabled" if busy else "normal")
        self.stop_button.configure(state="normal" if busy else "disabled")
        if busy:
            self.progress.start(10)
        else:
            self.progress.stop()

    def _schedule_next_auto_check(self):
        if self._app_closing.is_set():
            return
        if self._auto_timer_job is not None:
            self.root.after_cancel(self._auto_timer_job)
        interval_ms = max(60_000, int(AUTO_CHECK_INTERVAL_MINUTES * 60 * 1000))
        self._auto_timer_job = self.root.after(interval_ms, self._trigger_auto_check)

    def _trigger_auto_check(self):
        self._auto_timer_job = None
        if self._app_closing.is_set():
            return
        if self._manual_scraping or self._auto_running or self._loading_categories:
            self._schedule_next_auto_check()
            return

        try:
            max_products = int(self.max_products_var.get())
            if max_products < 0:
                max_products = 0
        except ValueError:
            max_products = 0

        self._cancel_scrape.clear()
        self._auto_running = True
        self._sync_scrape_controls()
        self.status_var.set("Auto-checking for stale products (> 7 days)...")

        def work():
            try:
                runner = StaleProductAutomation(self.database, cancel_event=self._cancel_scrape)
                saved, failed, deleted, cancelled = runner.run(
                    max_products=max_products,
                    progress_callback=lambda label, n, name: self.events.put(
                        ("product", label, n, name)
                    ),
                    log_callback=lambda m: self.events.put(("log", m)),
                )
                self.events.put(("auto_finished", saved, failed, deleted, cancelled))
            except Exception as exc:
                self.events.put(("auto_error", f"Stale product automation failed: {exc}"))

        self._run_bg(work)

    def load_categories(self):
        if self._loading_categories:
            return
        retailer = self.retailer_var.get()
        self._loading_categories = True
        self.load_button.configure(state="disabled")
        self.status_var.set("Loading categories...")
        self._log(f"Loading categories for {retailer}...")

        def work():
            scraper = None
            try:
                scraper = StoreScraper(retailer, RETAILERS[retailer], self.database)
                cats = scraper.discover_categories(
                    log_callback=lambda m: self.events.put(("log", m))
                )
                self.database.save_categories(self.retailer_ids[retailer], cats)
                self.events.put(("categories", retailer, len(cats)))
            except Exception as exc:
                self.events.put(("category_error", f"Category loading failed: {exc}"))
            finally:
                if scraper:
                    scraper.close()

        self._run_bg(work)

    def start_scraping(self):
        if self._manual_scraping or self._auto_running:
            return
        retailer = self.retailer_var.get()
        all_cats = self.database.get_categories(self.retailer_ids[retailer])
        cats = [c.copy() for c in all_cats if c["url"] in self.selected_category_urls]
        if not cats:
            messagebox.showwarning("No categories", "Select at least one category.")
            return
        try:
            max_products = int(self.max_products_var.get())
            if max_products < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid limit", "Enter 0 or a positive whole number.")
            return

        self._cancel_scrape.clear()
        self._manual_scraping = True
        self._sync_scrape_controls()
        self.status_var.set("Scraping...")
        self._log(f"Starting scrape for {retailer}: {len(cats)} categories")

        def work():
            scraper = None
            total = failed = 0
            log = lambda m: self.events.put(("log", m))
            try:
                scraper = StoreScraper(
                    retailer, RETAILERS[retailer], self.database, cancel_event=self._cancel_scrape
                )
                for cat in cats:
                    if self._cancel_scrape.is_set():
                        break
                    log(f"Scraping: {cat['name']}")
                    try:
                        count = scraper.scrape_category(
                            cat["id"], cat["url"], max_products=max_products,
                            progress_callback=lambda n, name, cname=cat["name"]: self.events.put(
                                ("product", cname, n, name)
                            ),
                            log_callback=log,
                        )
                    except ScrapeCancelled:
                        log(f"Stopped during {cat['name']}.")
                        break
                    except Exception as exc:
                        failed += 1
                        log(f"Failed {cat['name']}: {exc}")
                        continue
                    total += count or 0
                    log(f"Finished {cat['name']}: {count} products saved")
                self.events.put(("finished", total, failed, self._cancel_scrape.is_set()))
            except Exception as exc:
                self.events.put(("error", f"Scraping failed: {exc}"))
            finally:
                if scraper:
                    scraper.close()

        self._run_bg(work)

    def stop_scraping(self):
        if not self._cancel_scrape.is_set():
            self._cancel_scrape.set()
            self.stop_button.configure(state="disabled")
            self.status_var.set("Stopping scrape...")
            self._log("Stop requested — finishing active request...")

    def _handle_event(self, event):
        kind = event[0]
        if kind == "categories":
            _, retailer, count = event
            self._loading_categories = False
            self.load_button.configure(state="normal")
            if retailer == self.retailer_var.get():
                self._filter_categories()
            if count:
                self.status_var.set(f"Categories saved. Found {count} categories on the site.")
                self._log(f"Saved categories for {retailer}.")
            else:
                self.status_var.set("No categories found.")
                self._log(
                    f"No categories found for {retailer}: the site layout may have "
                    "changed (check the category selectors in config.py)."
                )
        elif kind == "category_error":
            self._loading_categories = False
            self.load_button.configure(state="normal")
            self.status_var.set("Category loading failed.")
            self._log(event[1])
            messagebox.showerror("Error", event[1])
        elif kind == "product":
            _, cat_name, count, prod_name = event
            if count == 1 or count % 15 == 0:
                self.status_var.set(f"{cat_name}: {count} products saved; latest: {prod_name}")
            self._products_dirty = True
        elif kind == "log":
            self._log(event[1])
        elif kind in ("finished", "error"):
            self._manual_scraping = False
            self._sync_scrape_controls()
            if kind == "finished":
                _, total, failed, cancelled = event
                prefix = "Stopped." if cancelled else "Finished."
                msg = f"{prefix} {total} products saved to the database."
                if failed:
                    msg += f" {failed} categories failed - see the log."
                self.status_var.set(msg)
                if self.pages.select() == str(self.products_page):
                    self._refresh_products()
                else:
                    self._products_dirty = True
            else:
                self.status_var.set("An error occurred.")
                self._log(event[1])
                messagebox.showerror("Error", event[1])
        elif kind in ("auto_finished", "auto_error"):
            self._auto_running = False
            self._sync_scrape_controls()
            if kind == "auto_finished":
                _, saved, failed, deleted, cancelled = event
                if cancelled:
                    self.status_var.set("Auto-check stopped.")
                elif saved or deleted or failed:
                    msg = f"Auto-check finished: {saved} saved, {deleted} stale deleted."
                    if failed:
                        msg += f" {failed} failed."
                    self.status_var.set(msg)
                else:
                    self.status_var.set("Ready (no stale products > 7 days)")
                if self.pages.select() == str(self.products_page):
                    self._refresh_products()
                else:
                    self._products_dirty = True
            else:
                self.status_var.set("Auto-check error (see log).")
                self._log(event[1])
            self._schedule_next_auto_check()

    def _process_events(self):
        try:
            while True:
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_event(ev)
                except Exception as exc:
                    self._log(f"Internal error handling {ev[0]!r}: {exc}")
            if (
                self._products_dirty
                and self.pages.select() == str(self.products_page)
                and time.monotonic() - self._last_product_refresh >= LIVE_REFRESH_SECONDS
            ):
                self._refresh_products()
        finally:
            self.root.after(100, self._process_events)


if __name__ == "__main__":
    root = tk.Tk()
    app = ScraperApp(root)
    root.mainloop()