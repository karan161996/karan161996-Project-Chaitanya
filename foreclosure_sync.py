import re
import json
import time
from datetime import datetime, timezone
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup

CITIES = {
    "Bengaluru": "https://www.foreclosureindia.com/bank-auctions/bengaluru",
    "New Delhi": "https://www.foreclosureindia.com/bank-auctions/new-delhi",
}

def normalize_to_sqft(text: str):
    """Converts Sq Ft, Sq Mtrs, Sq Yds, Guntas, and Acres to Sq Ft."""
    t = text.lower().replace(",", "")

    if m := re.search(r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*ft|sqft|square\s*feet)", t):
        return round(float(m.group(1)), 1)
    if m := re.search(r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*m|sqmtr|square\s*met)", t):
        return round(float(m.group(1)) * 10.7639, 1)
    if m := re.search(r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*yd|sqyd|square\s*yard)", t):
        return round(float(m.group(1)) * 9.0, 1)
    if m := re.search(r"(\d+(?:\.\d+)?)\s*gunta", t):
        return round(float(m.group(1)) * 1089.0, 1)
    if m := re.search(r"(\d+(?:\.\d+)?)\s*acre", t):
        return round(float(m.group(1)) * 43560.0, 1)
    return None

def parse_price_inr(text: str) -> int:
    clean = re.sub(r"[^\d.]", "", text)
    return int(float(clean)) if clean else 0

def infer_type(text: str) -> str:
    t = text.lower()
    if "industrial" in t:
        return "Industrial"
    if "shop" in t or "commercial" in t or "office" in t:
        return "Commercial"
    if "flat" in t or "apartment" in t:
        return "Flat"
    if "house" in t or "villa" in t or "building" in t:
        return "House / Bldg"
    if "plot" in t or "site" in t or "land" in t:
        return "Plot / Land"
    return "Property"

def scrape_city(page, city: str, url: str) -> list:
    print(f"Fetching {city} -> {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3500)

    soup = BeautifulSoup(page.content(), "html.parser")
    listings = []

    for card in soup.select("a[href*='/auction/']"):
        href = card.get("href", "")
        id_match = re.search(r"/(\d+)/?", href)
        if not id_match:
            continue

        container = card.parent if len(card.get_text(strip=True)) < 30 and card.parent else card
        raw_text = container.get_text(" ", strip=True)
        price_match = re.search(r"(?:₹|Rs\.?)\s*([\d,]+)", raw_text)
        date_match = re.search(r"([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})", raw_text)

        reserve_inr = parse_price_inr(price_match.group(1)) if price_match else 0
        if reserve_inr == 0:
            continue

        sqft = normalize_to_sqft(raw_text)
        rate_per_sqft = round(reserve_inr / sqft) if (reserve_inr and sqft and sqft > 0) else None

        listings.append({
            "id": id_match.group(1),
            "city": city,
            "type": infer_type(raw_text),
            "url": f"https://www.foreclosureindia.com{href}" if href.startswith("/") else href,
            "raw_description": raw_text[:280],
            "auction_date": date_match.group(1) if date_match else "Check Notice",
            "reserve_inr": reserve_inr,
            "area_sqft": sqft,
            "rate_per_sqft": rate_per_sqft,
            "possession": "Physical" if "physical" in raw_text.lower() else ("Symbolic" if "symbolic" in raw_text.lower() else "Verify Notice"),
            "scraped_at": datetime.now(timezone.utc).isoformat(),
        })

    unique = {item["id"]: item for item in listings}
    return list(unique.values())

def main():
    all_deals = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36"
        )
        page = context.new_page()
        for city, url in CITIES.items():
            try:
                all_deals.extend(scrape_city(page, city, url))
            except Exception as e:
                print(f"Error scraping {city}: {e}")
            time.sleep(2)
        browser.close()

    if not all_deals:
        print("No new deals scraped; preserving existing listings.json.")
        return

    all_deals.sort(key=lambda x: x["rate_per_sqft"] or 10**9)

    with open("listings.json", "w", encoding="utf-8") as f:
        json.dump(all_deals, f, indent=2, ensure_ascii=False)
    print(f"Saved {len(all_deals)} normalized listings to listings.json")

if __name__ == "__main__":
    main()
