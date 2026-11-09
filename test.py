
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
import pandas as pd
import re
import time

BASE_URL = "https://www.rdveikals.lv"
SITEMAP_URL = BASE_URL + "/sitemap/lv"

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (compatible; ProductResearchBot/1.0)"
})

all_products = []
visited_categories = set()


# 1. Discover categories automatically
def discover_categories():

    print("Discovering categories...")

    response = session.get(SITEMAP_URL, timeout=30)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")

    categories = {}

    for link in soup.select("a[href]"):

        href = link.get("href", "")

        # Only product category URLs
        if "/categories/lv/" not in href:
            continue

        # Normalize to page 1
        if not re.search(r"/page/\d+/", href):
            continue

        category_url = urljoin(BASE_URL, href)

        category_url = re.sub(
            r"/page/\d+/",
            "/page/1/",
            category_url
        )

        name = link.get_text(" ", strip=True)

        if category_url not in categories:
            categories[category_url] = name

    print("Categories discovered:", len(categories))

    return categories


# 2. Download a category page
def get_soup(url):

    response = session.get(url, timeout=30)
    response.raise_for_status()

    return BeautifulSoup(response.text, "html.parser")


# 3. Discover pagination
def get_total_pages(soup):

    pages = [1]

    for link in soup.select("a[href]"):

        href = link.get("href", "")

        match = re.search(r"/page/(\d+)/", href)

        if match:
            pages.append(int(match.group(1)))

    return max(pages)


# 4. Extract products
def extract_products(soup, category):

    products = []

    for title in soup.select("h3 a"):

        name = title.get_text(" ", strip=True)

        if not name:
            continue

        container = title

        for _ in range(8):

            if container.parent:
                container = container.parent

            text = container.get_text(" ", strip=True)

            prices = re.findall(
                r"(\d[\d\s\u00a0]*[.,]\d{2})\s*€",
                text
            )

            if prices:
                break

        else:
            continue

        price = prices[0]
        price = price.replace(" ", "").replace("\u00a0", "")
        price = float(price.replace(",", "."))

        product_url = urljoin(
            BASE_URL,
            title.get("href", "")
        )

        products.append({
            "Category": category,
            "Product": name,
            "Price (€)": price,
            "URL": product_url
        })

    return products


# 5. Visit every category and every page
def scrape_category(category_url, category_name):

    print(f"\nScraping: {category_name}")

    try:

        first_soup = get_soup(category_url)

        total_pages = get_total_pages(first_soup)

        print("Pages:", total_pages)

        for page in range(1, total_pages + 1):

            page_url = re.sub(
                r"/page/\d+/",
                f"/page/{page}/",
                category_url
            )

            try:

                soup = (
                    first_soup
                    if page == 1
                    else get_soup(page_url)
                )

                products = extract_products(
                    soup,
                    category_name
                )

                all_products.extend(products)

                print(
                    f"Page {page}/{total_pages}: "
                    f"{len(products)} products"
                )

                time.sleep(1.5)

            except requests.RequestException as error:

                print("Page error:", error)

    except requests.RequestException as error:

        print("Category error:", error)


# 6. Main program
def main():

    categories = discover_categories()

    for category_url, category_name in categories.items():

        if category_url in visited_categories:
            continue

        visited_categories.add(category_url)

        scrape_category(
            category_url,
            category_name or "Unknown"
        )

    # 7. Save results
    df = pd.DataFrame(all_products)

    if df.empty:

        print("No products found. Check the HTML selectors.")
        return

    df.drop_duplicates(
        subset=["URL"],
        inplace=True
    )

    df.to_excel(
        "RD_ALL_PRODUCTS.xlsx",
        index=False
    )

    df.to_csv(
        "RD_ALL_PRODUCTS.csv",
        index=False,
        encoding="utf-8-sig"
    )

    print("\n============================")
    print("SCRAPING FINISHED")
    print("============================")
    print("Categories:", len(categories))
    print("Products:", len(df))
    print("Excel: RD_ALL_PRODUCTS.xlsx")
    print("CSV: RD_ALL_PRODUCTS.csv")


if __name__ == "__main__":
    main()

