import threading

from config import MAX_STALE_DAYS, RETAILERS
from scraper import ScrapeCancelled, StoreScraper


class StaleProductAutomation:

    def __init__(self, database, cancel_event=None):
        self.database = database
        self.cancel_event = cancel_event or threading.Event()

    def run(self, max_products=0, progress_callback=None, log_callback=None):
        log = log_callback or (lambda _: None)
        total_saved = 0
        failed_cats = 0
        deleted_count = 0
        scrapers = {}

        def get_scraper(retailer_name):
            if retailer_name not in scrapers:
                if retailer_name not in RETAILERS:
                    return None
                scrapers[retailer_name] = StoreScraper(
                    retailer_name,
                    RETAILERS[retailer_name],
                    self.database,
                    cancel_event=self.cancel_event,
                )
            return scrapers[retailer_name]

        try:
            stale_items = self.database.get_stale_products(max_age_days=MAX_STALE_DAYS)
            if not stale_items:
                log(f"[Auto] No products older than {MAX_STALE_DAYS} day(s) found.")
                return 0, 0, 0, self.cancel_event.is_set()

            stale_ids = [item["id"] for item in stale_items]
            targets = {} 

            for item in stale_items:
                rname = item["retailer_name"]
                log(f"[Auto] Stale product ({rname}): {item['name']} <{item['product_url']}>")
                if rname not in RETAILERS:
                    log(f"[Auto]   Warning: store '{rname}' is not configured in RETAILERS.")
                    continue
                if not item["categories"]:
                    log(f"[Auto]   Warning: product has no linked categories to re-scrape.")
                    continue
                for cat in item["categories"]:
                    key = (rname, cat["id"])
                    if key not in targets:
                        targets[key] = {"retailer": rname, **cat}

            log(
                f"[Auto] Found {len(stale_items)} stale product(s) across "
                f"{len(targets)} unique store category/categories."
            )

            for (rname, _cid), cat in targets.items():
                if self.cancel_event.is_set():
                    break
                scraper = get_scraper(rname)
                if not scraper:
                    continue
                log(f"[Auto] Re-scraping [{rname}] {cat['name']}...")
                try:
                    cnt = scraper.scrape_category(
                        cat["id"],
                        cat["url"],
                        max_products=max_products,
                        progress_callback=(
                            (lambda n, name, cname=cat["name"], store=rname: progress_callback(
                                f"{store} - {cname}", n, name
                            ))
                            if progress_callback
                            else None
                        ),
                        log_callback=log,
                    )
                    total_saved += cnt or 0
                    log(f"[Auto] Finished [{rname}] {cat['name']}: {cnt} product(s) saved")
                except ScrapeCancelled:
                    log(f"[Auto] Stopped during [{rname}] {cat['name']}.")
                    break
                except Exception as exc:
                    failed_cats += 1
                    log(f"[Auto] Failed [{rname}] {cat['name']}: {exc}")

            if not self.cancel_event.is_set():
                still_stale = self.database.get_stale_products(
                    max_age_days=MAX_STALE_DAYS,
                    product_ids=stale_ids,
                )
                still_stale_ids = [s["id"] for s in still_stale]
                if still_stale_ids:
                    for s in still_stale:
                        log(
                            f"[Auto] Deleting remaining stale product [{s['retailer_name']}]: "
                            f"{s['name']} <{s['product_url']}>"
                        )
                    deleted_count = self.database.delete_products_by_ids(still_stale_ids)
                    log(
                        f"[Auto] Deleted {deleted_count} product entry/entries still "
                        f"older than {MAX_STALE_DAYS} day(s)."
                    )
                else:
                    log("[Auto] All originally stale products were updated; nothing deleted.")

            return total_saved, failed_cats, deleted_count, self.cancel_event.is_set()
        finally:
            for sc in scrapers.values():
                sc.close()