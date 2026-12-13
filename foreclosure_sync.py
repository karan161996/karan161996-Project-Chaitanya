import json
import io
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup
from pypdf import PdfReader

CITY_DIRECTORY = "https://www.foreclosureindia.com/bank-auctions-directory/cities"
CITIES = {
    "Bengaluru": "https://www.foreclosureindia.com/bank-auctions/bengaluru",
    "New Delhi": "https://www.foreclosureindia.com/bank-auctions/new-delhi",
}
BASE = "https://foreclosureindia.com"
STREET_HINTS = re.compile(r"\b(?:road|rd|street|st|layout|nagar|colony|village|cross|main|sector|phase|ward|extension|enclave|locality|hobli|taluk|district|near|vihar|marg|block|pura|palya|pet|bad|bagh)\b", re.I)
ADDRESS_LABELS = re.compile(r"(?:property\s+address|property\s+description|situated\s+at|located\s+at|address\s*[:：]|all\s+that\s+piece|property\s+bearing|schedule\s+of\s+property|description\s+of\s+property)", re.I)
PDF_RE = re.compile(r"\.pdf(?:$|[?#])", re.I)

def normalize_to_sqft(text):
    t = text.lower().replace(",", "")
    patterns = [
        (r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*ft|sqft|square\s*feet)", 1),
        (r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*m|sqmtr|square\s*met)", 10.7639),
        (r"(\d+(?:\.\d+)?)\s*(?:sq\.?\s*yd|sqyd|square\s*yard)", 9),
        (r"(\d+(?:\.\d+)?)\s*gunta", 1089),
        (r"(\d+(?:\.\d+)?)\s*acre", 43560),
    ]
    for pattern, factor in patterns:
        m = re.search(pattern, t)
        if m:
            return round(float(m.group(1)) * factor, 1)
    return None

def parse_price_inr(text):
    clean = re.sub(r"[^\d.]", "", text)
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
    return re.sub(r"\s+", " ", value).strip(" \t:;-,")

def extract_location(text):
    """Conservative extraction: return only address/locality phrases explicitly present in source text."""
    lines = [clean_line(x) for x in re.split(r"[\r\n]+", text) if clean_line(x)]
    candidates = []
    for i, line in enumerate(lines):
        if ADDRESS_LABELS.search(line):
            chunk = line
            if len(chunk) < 45 and i + 1 < len(lines):
                chunk += " " + lines[i + 1]
            chunk = re.sub(r"^(?:property\s+address|property\s+description|situated\s+at|located\s+at|address|description\s+of\s+property|schedule\s+of\s+property)\s*[:：-]?\s*", "", chunk, flags=re.I)
            if len(chunk) >= 12:
                candidates.append(chunk)
        elif STREET_HINTS.search(line) and len(line) >= 16:
            candidates.append(line)
    # Reject generic/boilerplate or lines with only dimensions/area.
    for candidate in candidates:
        candidate = re.sub(r"\s+", " ", candidate).strip()
        if re.search(r"\b(?:district|taluk|hobli|village|road|street|layout|nagar|colony|sector|block|phase|cross|marg|vihar|pura|palya|pet|bagh)\b", candidate, re.I):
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
        text = soup.get_text("\n", strip=True)
        structured = " ".join([
            str(soup.find("meta", attrs={"name": "description"}) or ""),
            str(soup.find("meta", attrs={"property": "og:description"}) or ""),
            " ".join(x.get_text(" ", strip=True) for x in soup.select("script[type='application/ld+json']"))
        ])
        combined = text + "\n" + structured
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
        # Buyer-critical fields copied from the published detail page.
        def next_line(label):
            lines = [clean_line(x) for x in text.splitlines()]
            for i, line in enumerate(lines[:-1]):
                if line.lower() == label.lower():
                    return lines[i + 1]
            return ""
        result["bank"] = next_line("Institution")
        result["bank_branch"] = next_line("Institution Branch")
        result["contact_details"] = next_line("Contact Details")
        # Keep the source's full contact line and separately expose phone numbers.
        contact_line = result["contact_details"]
        result["contact_phones"] = list(dict.fromkeys(re.findall(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)", contact_line)))
        result["emd_text"] = next_line("EMD")
        result["application_deadline"] = next_line("Application Submission Deadline")
        result["inspection_window"] = next_line("Inspection Date and Time")
        result["auction_datetime"] = next_line("Auction Date Time")
        result["detail_description"] = text[:8000]
        if notice_text:
            result["notice_text_excerpt"] = notice_text[:12000]
    except Exception as e:
        print(f"  Detail error {listing['id']}: {e}")
    return result

def discover_city_urls(page):
    """Discover city routes from ForeclosureIndia's live city directory."""
    print(f"Discovering cities from {CITY_DIRECTORY}")
    response = page.goto(CITY_DIRECTORY, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(1500)
    if response and response.status >= 400:
        raise RuntimeError(f"City directory returned HTTP {response.status}")
    soup = BeautifulSoup(page.content(), "html.parser")
    cities = {}
    target_slugs = {"bengaluru": "Bengaluru", "new-delhi": "New Delhi"}
    for a in soup.select("a[href]"):
        href = urljoin(BASE, a.get("href", "")).split("#", 1)[0].rstrip("/")
        match = re.search(r"/bank-auctions/([a-z0-9-]+)/?$", href, re.I)
        if not match:
            continue
        slug = match.group(1).lower()
        if slug in target_slugs:
            cities[target_slugs[slug]] = f"https://www.foreclosureindia.com/bank-auctions/{slug}"
    if len(cities) != 2:
        raise RuntimeError(f"City directory returned {len(cities)}/2 required city routes; using known city URLs")
    print(f"Confirmed target cities: {', '.join(cities.keys())}")
    return cities

def scrape_city(page, city, url):
    """Scrape the city listing and every discoverable pagination page."""
    print(f"Fetching {city} -> {url}")
    queue = [url]
    seen_pages = set()
    found = {}
    max_pages = 200

    while queue and len(seen_pages) < max_pages:
        page_url = queue.pop(0)
        if page_url in seen_pages:
            continue
        seen_pages.add(page_url)
        print(f"  Listing page {len(seen_pages)}: {page_url}")
        response = page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(1800)
        if response and response.status >= 400:
            print(f"  Listing HTTP {response.status}: {page_url}")
            continue
        soup = BeautifulSoup(page.content(), "html.parser")

        ids_before_page = set(found)
        for a in soup.select("a[href*='/auction/']"):
            href = a.get("href", "")
            id_match = re.search(r"/(\d+)/?$", href)
            if not id_match:
                continue
            listing_id = id_match.group(1)

            # Select the smallest ancestor that contains this listing ID only.
            # Fixed-depth parent traversal previously captured neighbouring cards
            # and caused the same page-wide text to be stored on many records.
            container = a
            chosen = None
            fallback = None
            for _ in range(8):
                if not container.parent:
                    break
                container = container.parent
                linked_ids = {
                    m.group(1)
                    for link in container.select("a[href*='/auction/']")
                    if (m := re.search(r"/(\d+)/?$", link.get("href", "")))
                }
                if linked_ids == {listing_id}:
                    fallback = container
                    candidate_text = container.get_text(" ", strip=True)
                    if re.search(r"(?:₹|Rs\.?|INR|reserve\s+price|EMD)", candidate_text, re.I):
                        chosen = container
                        break
            if chosen is None:
                chosen = fallback
            if chosen is None:
                print(f"  Skipping {listing_id}: could not isolate a single auction card")
                continue

            raw_text = chosen.get_text(" ", strip=True)
            # Source cards use both 'Dec 28 2026' and '28 Dec 2026' date formats.
            date_match = re.search(
                r"\b(?:([A-Z][a-z]{2}\s+\d{1,2},?\s+\d{4})|(\d{1,2}\s+[A-Z][a-z]{2}\s+\d{4}))\b",
                raw_text
            )
            price_match = re.search(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d+)?)", raw_text, re.I)
            reserve = parse_price_inr(price_match.group(1)) if price_match else 0
            # Do not discard a valid auction just because card markup hides its price.
            if not reserve:
                reserve_match = re.search(r"(?:reserve\s+price|upset\s+price)\s*[:\-]?\s*(?:₹|Rs\.?|INR)?\s*([\d,]+)", raw_text, re.I)
                reserve = parse_price_inr(reserve_match.group(1)) if reserve_match else 0
            sqft = normalize_to_sqft(raw_text)

            # The route is a discovery category, not proof of the asset's city.
            # Only label a record Bengaluru/Delhi when its own card says so.
            if city == "Bengaluru":
                verified_city = "Bengaluru" if re.search(r"\b(?:bengaluru|bangalore)\b", raw_text, re.I) else "Location unverified"
            else:
                verified_city = "New Delhi" if re.search(r"\b(?:new delhi|delhi)\b", raw_text, re.I) else "Location unverified"

            listing = {
                "id": listing_id, "city": verified_city, "source_city_route": city, "type": infer_type(raw_text),
                "url": urljoin(BASE, href), "raw_description": raw_text[:1000],
                "auction_date": (date_match.group(1) or date_match.group(2)) if date_match else "Check Notice",
                "reserve_inr": reserve or None, "area_sqft": sqft,
                "rate_per_sqft": round(reserve / sqft) if reserve and sqft else None,
                "possession": "Physical" if "physical" in raw_text.lower() else ("Symbolic" if "symbolic" in raw_text.lower() else "Verify Notice"),
                "scraped_at": datetime.now(timezone.utc).isoformat(),
            }
            previous = found.get(listing_id, {})
            found[listing_id] = {**previous, **{k: v for k, v in listing.items() if v not in (None, "", [])}}

        # Follow pagination only within this city's listing route.
        # ForeclosureIndia may use numeric paths (/city/2), /page/2,
        # or query parameters (?page=2).
        base = urlparse(url)
        city_path = base.path.rstrip("/").lower()
        base_host = base.netloc.lower()

        def is_city_page(candidate):
            parsed = urlparse(candidate)
            if parsed.netloc.lower() != base_host:
                return False
            path = parsed.path.rstrip("/").lower()
            return (
                path == city_path
                or re.fullmatch(re.escape(city_path) + r"/\d+", path) is not None
                or path.startswith(city_path + "/page/")
                and bool(re.fullmatch(re.escape(city_path) + r"/page/\d+", path))
                or (
                    path == city_path
                    and bool(re.search(r"(?:^|&)(?:page|paged|p)=\d+", parsed.query.lower()))
                )
            )

        pagination_links = soup.select(
            "a[rel='next'], .pagination a[href], nav[aria-label*='pagination' i] a[href], "
            "ul.pagination a[href], a.page-link[href]"
        )
        for a in pagination_links:
            href = urljoin(page_url, a.get("href", "")).split("#", 1)[0]
            if is_city_page(href) and href not in seen_pages and href not in queue:
                queue.append(href)

        # Also inspect all links because some pages expose numeric pagination
        # without semantic pagination classes or rel='next'.
        for a in soup.select("a[href]"):
            href = urljoin(page_url, a.get("href", "")).split("#", 1)[0]
            if is_city_page(href) and href not in seen_pages and href not in queue:
                queue.append(href)

        # The source's city pages expose numbered routes such as /bengaluru/2,
        # but may omit usable pagination anchors in the rendered HTML. Probe
        # the next numbered page only when this page added new auction IDs.
        page_path = urlparse(page_url).path.rstrip("/").lower()
        page_added = len(set(found) - ids_before_page)
        if page_added:
            if page_path == city_path:
                next_page = 2
            else:
                page_match = re.fullmatch(re.escape(city_path) + r"/(\d+)", page_path)
                next_page = int(page_match.group(1)) + 1 if page_match else None
            if next_page is not None:
                next_url = f"{base.scheme}://{base.netloc}{city_path}/{next_page}"
                if next_url not in seen_pages and next_url not in queue:
                    queue.append(next_url)

    if queue and len(seen_pages) >= max_pages:
        print(f"  WARNING: {city} hit the {max_pages}-page safety limit with {len(queue)} page(s) still queued")
    print(f"  {city}: {len(found)} unique auction IDs across {len(seen_pages)} page(s)")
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
        try:
            city_routes = discover_city_urls(page)
        except Exception as e:
            print(f"City directory discovery failed; using fallback cities: {e}")
            city_routes = CITIES
        for index, (city, url) in enumerate(city_routes.items(), 1):
            try:
                print(f"City {index}/{len(city_routes)}")
                city_rows = scrape_city(page, city, url)
                fresh.extend(city_rows)
                if not city_rows:
                    errors.append(f"{city}: zero auctions parsed")
            except Exception as e:
                errors.append(f"{city}: {e}")
                print(f"List page error {city}: {e}")
        # Enrich a bounded batch only: listing discovery should cover all cities,
        # while detail-page visits are slower and are prioritised for new records.
        old_ids = set(existing_by_id)
        new_rows = [x for x in fresh if str(x.get("id")) not in old_ids]
        needs_enrichment = [x for x in fresh if not x.get("property_address") or not x.get("notice_url")]
        selected = []
        seen_enrichment = set()
        for row in new_rows + needs_enrichment:
            rid = str(row.get("id"))
            if rid not in seen_enrichment:
                selected.append(row)
                seen_enrichment.add(rid)
            if len(selected) >= 60:
                break
        to_enrich = {str(x["id"]): x for x in selected}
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
    print(f"Saved {len(output)} total listings ({len(fresh)} current list-page rows). Detail pages checked: {len(to_enrich)}.")
    if errors:
        print("List-page errors: " + " | ".join(errors))
    if not fresh:
        raise RuntimeError("No current auctions were parsed from any city page. Existing listings were preserved; failing the run so an empty scrape is not reported as a successful live sync.")

if __name__ == "__main__":
    main()
