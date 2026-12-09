from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / "store_scraper.db"
REQUEST_TIMEOUT = 15
REQUEST_DELAY = 0.5
MAX_WORKERS = 2
MAX_PAGES = 500
MAX_RETRIES = 3
RETRY_BACKOFF = 1.5
RETRY_STATUS_CODES = (429, 500, 502, 503, 504)
REFETCH_KNOWN_DETAIL_PAGES = False
MAX_STALE_DAYS = 7
AUTO_CHECK_INTERVAL_MINUTES = 60
DISPLAY_LIMIT = 500
MAX_LOG_LINES = 1000
LIVE_REFRESH_SECONDS = 3.0   
FILTER_DEBOUNCE_MS = 250 

TRACKING_PARAMS = (
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gclid", "fbclid", "msclkid", "yclid", "mc_cid", "mc_eid",
)


PAGE_QUERY_PARAMS = (
    "page", "pg", "paged", "pageno", "pagenum", "pagenumber",
    "p", "lapa", "offset", "start",
)

RETAILERS = {
    "RD Veikals": {
        "base_url": "https://www.rdveikals.lv",
        "category_index_url": "https://www.rdveikals.lv/sitemap",
        "category_link_selector": 'a[href*="categories/lv/"]',
        "category_name_selector": None,
        "product_method": "listing",
        "product_card_selector": "li.product[data-prod-id]",
        "product_link_selector": "a[href]",
        "product_name_attribute": "data-prod-name",
        "product_price_attribute": "data-prod-price",
        "next_page_selector": "a.btn--switch",
        "next_page_match": "span_text",
        "next_page_text": "Nākamā",
    },
    "Baltic Data": {
        "base_url": "https://www.balticdata.lv",
        "category_index_url": "https://www.balticdata.lv/lv",
        "category_link_selector": 'a[data-product-tree-target~="topLevelLink"]',
        "category_name_selector": '[data-role="product-tree-label-text"]',
        "category_fragment_selector": "[data-tree-fragment-url]",
        "fragment_category_link_selector": 'a[data-tree-link-level][href]',
        "product_method": "listing",
        "product_card_selector": ".catalog-card",
        "product_card_anchor_selector": "a.catalog-card-title[href]",
        "product_link_selector": "a.catalog-card-title[href], a.catalog-card-media[href]",
        "product_name_selector": (
            "a.catalog-card-title", ".catalog-card-title", ".catalog-card-media img"
        ),
        "product_price_selector": ".catalog-card-price",
        "next_page_selector": (
            'a[aria-label="Nākamā lapa"][href], '
            'a[aria-label*="Nākam" i][href], '
            'a[title*="Nākam" i][href], '
            'nav[aria-label="Lapu navigācija"] a[data-product-listing-page][href], '
            ".pagination a[href]"
        ),
        "next_page_match": "href",
    },
    "Dateks": {
        "base_url": "https://www.dateks.lv",
        "category_index_url": "https://www.dateks.lv/lv",
        "category_link_selector": 'a[href*="/cenas/"]',
        "category_name_selector": "div.name",
        "category_url_depth": 2,
        "product_method": "listing",
        "product_card_selector": "div.page div.prod",
        "product_link_selector": "div.top a.imp[href]",
        "product_name_selector": "div.top a.imp div.name",
        "product_name_attribute": "title",
        "product_price_selector": "div.mid div.price-info div.price",
        "next_page_selector": "a.prevnext",
        "next_page_match": "text",
        "next_page_text": "»",
    },
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "lv-LV,lv;q=0.9,en;q=0.8",
}