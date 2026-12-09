from config import RETAILERS
from database import Database
from scraper import StoreScraper


def choose(options, prompt):
    print("\n" + prompt)
    for i, name in enumerate(options, 1):
        print(f"{i}. {name}")
    while True:
        raw = input("Choose a number: ").strip()
        try:
            index = int(raw) - 1
            if 0 <= index < len(options):
                return options[index]
        except ValueError:
            pass
        print("Invalid selection. Try again.")


def main():
    print("=== Store scraper ===")
    retailer_name = choose(list(RETAILERS), "Available retailers")
    retailer_config = RETAILERS[retailer_name]
    database = Database()
    retailer_id = database.get_or_create_retailer(
        retailer_name, retailer_config["base_url"]
    )
    scraper = StoreScraper(retailer_name, retailer_config, database)
    try:
        print(f"\nDiscovering categories for {retailer_name}...")
        categories = scraper.discover_categories(log_callback=print)
        if not categories:
            print("No categories were discovered. Check the retailer configuration or website.")
            return
        database.save_categories(retailer_id, categories)
        categories = database.get_categories(retailer_id)
        print(f"Found {len(categories)} categories.")
        print("\n0. All categories")
        for i, category in enumerate(categories, 1):
            print(f"{i}. {category['name']} — {category['url']}")
        while True:
            raw = input("\nEnter category number (0 for all): ").strip()
            try:
                index = int(raw)
                if index == 0:
                    selected = categories
                    break
                if 1 <= index <= len(categories):
                    selected = [categories[index - 1]]
                    break
            except ValueError:
                pass
            print("Invalid selection. Try again.")
        while True:
            raw = input("Maximum products per category (0 = unlimited): ").strip()
            try:
                max_products = int(raw)
                if max_products >= 0:
                    break
            except ValueError:
                pass
            print("Enter 0 or a positive whole number.")

        total = 0
        for number, category in enumerate(selected, 1):
            print(f"\n[{number}/{len(selected)}] {category['name']}\n{category['url']}")
            saved = scraper.scrape_category(
                category["id"], category["url"], max_products=max_products,
                progress_callback=lambda count, name: print(f"  Saved {count}: {name}"),
                log_callback=print,
            )
            total += saved
            print(f"Category finished: {saved} products processed.")
        print(f"\nFinished. {total} products processed.")
        print(f"Database: {database.path}")
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        scraper.close()


if __name__ == "__main__":
    main()
