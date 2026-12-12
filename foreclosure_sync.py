import json
import io
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup
from pypdf import PdfReader

CITIES = {
    "Bengaluru": "https://www.foreclosureindia.com/bank-auctions/bengaluru",
    "New Delhi": "https://www.foreclosureindia.com/bank-auctions/new-delhi",
}
BASE = "https://foreclosureindia.com"
STREET_HINTS = re.compile(r"\\b(?:road|rd|street|st|layout|nagar|colony|village|cross|main|sector|phase|ward|extension|enclave|locality|hobli|taluk|district|near|vihar|marg|block|pura|palya|pet|bad|bagh)\\b", re.I)
ADDRESS_LABELS = re.compile(r"(?:property\\s+address|property\\s+description|situated\\s+at|located\\s+at|address\\s*[:：]|all\s+that\s+piece|property\s+bearing|schedule\s+of\s+property|description\s+of\s+property)", re.I)
PDF_RE = re.compile(r"\\.pdf(?:$|[?#])", re.I)

def normalize_to_sqft(text):
    t = text.lower().replace(",", "")
    patterns = [
        (r"(\\d+(?:\\.\\d+)?)\\s*(?:sq\\.?\\s*ft|sqft|square\\s*feet)", 1),
        (r"(\\d+(?:\\.\\d+)?)\\s*(?:sq\\.?\\s*m|sqmtr|square\\s*met)", 10.7639),
        (r"(\\d+(?:\\.\\d+)?)\\s*(?:sq\\.?\\s*yd|sqyd|square\\s*yard)", 9),
        (r"(\\d+(?:\\.\\d+)?)\\s*gunta", 1089),
        (r"(\\d+(?:\\.\\d+)?)\\s*acre", 43560),
    ]
    for pattern, factor in patterns:
        m = re.search(pattern, t)
        if m:
            return round(float(m.group(1)) * factor, 1)
    return None

def parse_price_inr(text):
    clean = re.sub(r"[^\\d.]", "", text)
    return int(float(clean)) if clean else 0

def infer_type(text):
    t = text.lower()
    if "industrial" in t: return "Industrial"
    if any(x in t for x in ("shop", "commercial", "office")): return "Commercial"
    if any(x in t for x in ("flat", "apartment")): return "Flat"
    if any(x in t for x in ("house", "villa", "building")): return "House / Bldg"
    if any(x in t for x in ("plot", "site", "land")): return "Plot / Land"
    return "Property"

def clean_line(value):
    return re.sub(r"\\s+", " ", value).strip(" \\t:;-,")

def extract_location(text):
    """Conservative extraction: return only address/locality phrases explicitly present in source text."""
    lines = [clean_line(x) for x in re.split(r"[\\r\\n]+", text) if clean_line(x)]
    candidates = []
    for i, line in enumerate(lines):
        if ADDRESS_LABELS.search(line):
            chunk = line
            if len(chunk) < 45 and i + 1 < len(lines):
                chunk += " " + lines[i + 1]
            chunk = re.sub(r"^(?:property\\s+address|property\\s+description|situated\\s+at|located\\s+at|address|description\\s+of\\s+property|schedule\\s+of\\s+property)\\s*[:：-]?\\s*", "", chunk, flags=re.I)
            if len(chunk) >= 12:
                candidates.append(chunk)
        elif STREET_HINTS.search(line) and len(line) >= 16:
            candidates.append(line)
    # Reject generic/boilerplate or lines with only dimensions/area.
    for candidate in candidates:
        candidate = re.sub(r"\\s+", " ", candidate).strip()
        if re.search(r"\\b(?:district|taluk|hobli|village|road|street|layout|nagar|colony|sector|block|phase|cross|marg|vihar|pura|palya|pet|bagh)\\b", candidate, re.I):
            return candidate[:320], "auction_detail_text"
    return "", ""

def parse_detail(page, listing):
    result = {"property_address": "", "locality": "", "notice_url": "", "location_source": "", "detail_checked_at": datetime.now(timezone.utc).isoformat()}
    try:
        response = page.goto(listing["url"], wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(1200)
        if response and response.status >= 400:
            print(f"  Detail HTTP {response.status}: {listing['id']}")
            return result
        soup = BeautifulSoup(page.content(), "html.parser")
        # Prefer visible detail page text, and inspect structured metadata too.
        text = soup.get_text("\\n", strip=True)
        structured = " ".join([
            str(soup.find("meta", attrs={"name": "description"}) or ""),
            str(soup.find("meta", attrs={"property": "og:description"}) or ""),
            " ".join(x.get_text(" ", strip=True) for x in soup.select("script[type='application/ld+json']"))
        ])
        combined = text + "\\n" + structured
        # Capture the original bank notice link, not arbitrary site PDFs.
        pdfs = []
        for a in soup.select("a[href]"):
            href = urljoin(listing["url"], a.get("href", ""))
            label = a.get_text(" ", strip=True).lower()
            if PDF_RE.search(href) and any(k in (label + " " + href.lower()) for k in ("notice", "auction", "sale", "download", "pdf", "document")):
                pdfs.append(href)
        if pdfs:
            result["notice_url"] = pdfs[0]
        address, source = extract_location(combined)
        notice_text = ""
        if result["notice_url"]:
            try:
                pdf_response = page.request.get(result["notice_url"], timeout=30000)
                if pdf_response.ok:
                    pdf_bytes = pdf_response.body()
                    if pdf_bytes[:4] == b"%PDF":
                        reader = PdfReader(io.BytesIO(pdf_bytes))
                        notice_text = "\n".join((p.extract_text() or "") for p in reader.pages[:30])
                        print(f"  Notice PDF text extracted for {listing['id']}: {len(notice_text)} chars")
                    else:
                        print(f"  Notice link did not return a PDF for {listing['id']}")
                else:
                    print(f"  Notice PDF HTTP {pdf_response.status} for {listing['id']}")
            except Exception as e:
                print(f"  Notice PDF extraction failed for {listing['id']}: {e}")
        if not address and notice_text:
            address, source = extract_location(notice_text)
        if address:
            result["property_address"] = address
            result["locality"] = address
            result["location_source"] = "bank_notice_pdf" if source and notice_text else source
        result["detail_description"] = text[:8000]
        if notice_text:
            result["notice_text_excerpt"] = notice_text[:12000]
    except Exception as e:
        print(f"  Detail error {listing['id']}: {e}")
    return result

def scrape_city(page, city, url):
    print(f"Fetching {city} -> {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2500)
    soup = BeautifulSoup(page.content(), "html.parser")
    found = {}
    for a in soup.select("a[href*='/auction/']"):
        href = a.get("href", "")
        id_match = re.search(r"/(\\d+)/?$", href)
        if not id_match:
            continue
        container = a.parent if len(a.get_text(strip=True)) < 30 and a.parent else a
        raw_text = container.get_text(" ", strip=True)
        price_match = re.search(r"(?:₹|Rs\\.?)\\s*([\\d,]+)", raw_text)
        date_match = re.search(r"([A-Z][a-z]{2}\\s+\\d{1,2},\\s+\\d{4})", raw_text)
        reserve = parse_price_inr(price_match.group(1)) if price_match else 0
        if not reserve:
            continue
        sqft = normalize_to_sqft(raw_text)
        listing = {
            "id": id_match.group(1), "city": city, "type": infer_type(raw_text),
            "url": urljoin(BASE, href), "raw_description": raw_text[:500],
            "auction_date": date_match.group(1) if date_match else "Check Notice",
            "reserve_inr": reserve, "area_sqft": sqft,
            "rate_per_sqft": round(reserve / sqft) if sqft else None,
            "possession": "Physical" if "physical" in raw_text.lower() else ("Symbolic" if "symbolic" in raw_text.lower() else "Verify Notice"),
            "scraped_at": datetime.now(timezone.utc).isoformat(),
        }
        found[listing["id"]] = listing
    return list(found.values())

def main():
    existing = []
    try:
        with open("listings.json", encoding="utf-8") as f:
            existing = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    existing_by_id = {str(x.get("id")): x for x in existing}
    fresh = []
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36"
        )
        page = context.new_page()
        for city, url in CITIES.items():
            try:
                fresh.extend(scrape_city(page, city, url))
            except Exception as e:
                errors.append(f"{city}: {e}")
                print(f"List page error {city}: {e}")
        # Enrich active listings and old rows without replacing good fields with blanks.
        to_enrich = {str(x["id"]): x for x in fresh}
        for old in existing:
            to_enrich.setdefault(str(old.get("id")), old)
        for idx, listing in enumerate(to_enrich.values(), 1):
            old = existing_by_id.get(str(listing["id"]), {})
            try:
                print(f"Detail enrichment {idx}/{len(to_enrich)}: {listing['id']}")
                detail = parse_detail(page, listing)
                for key, value in detail.items():
                    if value and (key not in old or not old.get(key)):
                        listing[key] = value
                # Keep pre-existing non-empty address/notice data when current page blocks access.
                for key in ("property_address", "locality", "notice_url", "location_source"):
                    if not listing.get(key) and old.get(key):
                        listing[key] = old[key]
            except Exception as e:
                print(f"Enrichment error {listing['id']}: {e}")
            time.sleep(0.6)
        browser.close()

    merged = {str(x.get("id")): x for x in existing}
    for item in fresh:
        previous = merged.get(str(item["id"]), {})
        merged[str(item["id"])] = {**previous, **{k: v for k, v in item.items() if v not in (None, "", [])}}
    # Enrichment records include old rows if the source detail page was reachable.
    for item in to_enrich.values():
        previous = merged.get(str(item["id"]), {})
        merged[str(item["id"])] = {**previous, **{k: v for k, v in item.items() if v not in (None, "", [])}}

    output = list(merged.values())
    output.sort(key=lambda x: x.get("rate_per_sqft") or 10**9)
    with open("listings.json", "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    print(f"Saved {len(output)} listings ({len(fresh)} current list-page rows). Detail pages checked: {len(to_enrich)}.")
    if errors:
        print("List-page errors: " + " | ".join(errors))

if __name__ == "__main__":
    main()
