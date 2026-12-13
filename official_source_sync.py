import json
import re
import hashlib
from datetime import datetime, timezone
from urllib.parse import urljoin
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup

IBBI_URL = "https://ibbi.gov.in/liquidation-auction-notices/lists"
CITY_TERMS = {
    "Bengaluru": re.compile(r"\b(?:bengaluru|bangalore|hosakote|nelamangala|whitefield|electronic city|yelahanka|kanakapura|ramanagara|ramnagaram)\b", re.I),
    "New Delhi": re.compile(r"\b(?:new delhi|delhi|dwarka|rohini|narela|okhla|mayur vihar|vasant kunj|shahdara)\b", re.I),
}
PROPERTY_TERMS = re.compile(r"\b(?:land|building|immovable|residential|flat|apartment|plot|house|office|shop|industrial shed|warehouse)\b", re.I)

def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()

def money(s):
    digits = re.sub(r"[^0-9]", "", s or "")
    return int(digits) if digits else None

def main():
    rows = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        for page_no in range(1, 10):
            url = IBBI_URL if page_no == 1 else f"{IBBI_URL}?page={page_no}"
            response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            if response and response.status >= 400:
                print(f"IBBI page {page_no}: HTTP {response.status}; stopping")
                break
            page.wait_for_timeout(700)
            soup = BeautifulSoup(page.content(), "html.parser")
            table = None
            for candidate in soup.find_all("table"):
                headers = " ".join(clean(x.get_text(" ", strip=True)).lower() for x in candidate.find_all("th"))
                if "corporate debtor" in headers and "date of auction" in headers:
                    table = candidate
                    break
            if table is None:
                print(f"IBBI page {page_no}: expected auction table not found; stopping")
                break
            added = 0
            for tr in table.find_all("tr"):
                cells = tr.find_all(["td", "th"])
                if len(cells) < 10 or cells[0].name == "th":
                    continue
                vals = [clean(c.get_text(" ", strip=True)) for c in cells]
                # IBBI table columns: notice type, notice date, debtor, auction date,
                # insolvency professional, auction notice PDF, reserve price,
                # asset description, last EMD date, details PDF.
                description = vals[7]
                # Classify by the asset description, not by the corporate debtor name.
                # A debtor's registered office may be in a different city from the asset.
                if not PROPERTY_TERMS.search(description):
                    continue
                city = next((name for name, rx in CITY_TERMS.items() if rx.search(description)), None)
                if not city:
                    continue
                notice_a = cells[5].find("a", href=True)
                detail_a = cells[9].find("a", href=True) if len(cells) > 9 else None
                notice_url = urljoin(url, notice_a["href"]) if notice_a else ""
                detail_url = urljoin(url, detail_a["href"]) if detail_a else ""
                key_material = "|".join([vals[2], vals[3], vals[6], description, notice_url])
                record_id = "IBBI-" + hashlib.sha1(key_material.encode("utf-8")).hexdigest()[:12]
                rows[record_id] = {
                    "id": record_id,
                    "city": city,
                    "asset_class": "Insolvency liquidation auction",
                    "source_name": "Insolvency and Bankruptcy Board of India",
                    "source_type": "official_regulator_notice_index",
                    "source_url": url,
                    "notice_url": notice_url,
                    "detail_url": detail_url,
                    "notice_type": vals[0],
                    "notice_date": vals[1],
                    "corporate_debtor": vals[2],
                    "auction_date": vals[3],
                    "insolvency_professional": vals[4],
                    "reserve_inr": money(vals[6]),
                    "asset_description": description,
                    "emd_deadline": vals[8],
                    "source_checked_at": datetime.now(timezone.utc).isoformat(),
                    "publication_status": "research_only_pending_reuse_review",
                    "verification_note": "Check the linked notice and latest corrigenda directly before relying on this index row."
                }
                added += 1
            print(f"IBBI page {page_no}: {added} Bengaluru/Delhi property candidates")
            if added == 0 and page_no > 1:
                # Pages are ordered newest first; stop after an empty city/property page
                # only after checking a minimum of two pages.
                pass
        browser.close()

    if not rows:
        raise RuntimeError(
            "IBBI collector returned zero Bengaluru/Delhi property candidates. "
            "This is not a successful empty feed: inspect search coverage, pagination, "
            "location matching and the source's current notice inventory."
        )

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scope": ["Bengaluru", "New Delhi"],
        "source": IBBI_URL,
        "record_count": len(rows),
        "records": list(rows.values()),
        "notice": "Research candidates only. Not automatically published to the AuctionPulse public feed. Commercial reuse and redistribution require separate review."
    }
    with open("official_research_candidates.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"Saved {len(rows)} official IBBI research candidates.")

if __name__ == "__main__":
    main()
