from pathlib import Path

BASE_URL = "https://www.rdveikals.lv"
HEADERS = {"User-Agent": "Mozilla/5.0"}
REQUEST_TIMEOUT = 25
REQUEST_DELAY = 1
OUTPUT_FILE = Path(__file__).resolve().parent / "rd_electronics.csv"
