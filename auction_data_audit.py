import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

INPUT = Path("listings.json")
OUT_JSON = Path("auction_data_audit.json")
OUT_MD = Path("DATA_QUALITY_AUDIT.md")

NON_BENGALURU_KARNATAKA = re.compile(
    r"\b(chikkaballapura|shivamogga|virajpet|kalaburagi|gulbarga|ballari|bellary|"
    r"hassan|kodagu|coorg|mysuru|mysore|mandya|udupi|mangaluru|mangalore|"
    r"chitradurga|davangere|dharwad|belagavi|belgaum|raichur|bidar|koppal|"
    r"gadag|bagalkot|vijayapura|bijapur|tumakuru|tumkur|kolar|chamarajanagar)\b",
    re.I,
)
OUTSIDE_DELHI_NCR = re.compile(
    r"\b(noida|greater noida|gurugram|gurgaon|faridabad|ghaziabad|meerut|"
    r"sonipat|panipat|rohtak|jaipur|agra|alwar|rewari|palwal)\b", re.I
)
ID_IN_TEXT = re.compile(r"\blisting\s+(\d{5,})\b", re.I)

def main():
    if not INPUT.exists():
        raise SystemExit("listings.json is missing")
    rows = json.loads(INPUT.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise SystemExit("listings.json must contain a JSON array")

    ids = [str(x.get("id", "")).strip() for x in rows]
    duplicate_ids = [k for k, n in Counter(ids).items() if k and n > 1]
    missing_ids = sum(not x for x in ids)
    missing_urls = sum(not str(x.get("url", "")).startswith("http") for x in rows)
    source_hosts = Counter()
    contaminated = []
    city_flags = []
    location_present = 0
    location_missing = 0
    location_source_counts = Counter()
    missing_reserve = 0
    missing_dates = 0
    for row in rows:
        desc = str(row.get("raw_description", "") or "")
        own_id = str(row.get("id", "")).strip()
        mentioned = sorted(set(ID_IN_TEXT.findall(desc)))
        other_ids = [x for x in mentioned if x != own_id]
        if other_ids:
            contaminated.append({
                "id": own_id, "city_label": row.get("city"),
                "other_listing_ids_in_raw_description": other_ids[:10],
                "raw_description_chars": len(desc),
            })
        # Prefer the address parsed from the individual detail page or bank notice.
        # raw_description may contain a summary and is not the authoritative location.
        address = str(row.get("property_address") or row.get("locality") or "").strip()
        location_source = str(row.get("location_source") or ("not_extracted" if not address else "detail_or_notice"))
        location_present += bool(address)
        location_missing += not bool(address)
        location_source_counts[location_source] += 1

        city = str(row.get("city", "") or "").strip()
        # Flag only conflicts found in the extracted property address.
        if address and city == "Bengaluru" and NON_BENGALURU_KARNATAKA.search(address):
            city_flags.append({"id": own_id, "city_label": city, "address": address[:300], "reason": "extracted address mentions another Karnataka district/city"})
        elif address and city == "New Delhi" and OUTSIDE_DELHI_NCR.search(address):
            city_flags.append({"id": own_id, "city_label": city, "address": address[:300], "reason": "extracted address mentions a location outside Delhi/NCR"})
        if row.get("reserve_inr") in (None, "", 0):
            missing_reserve += 1
        if row.get("auction_date") in (None, "", "Check Notice"):
            missing_dates += 1
        url = str(row.get("url", "") or "")
        host = re.sub(r"^https?://", "", url).split("/", 1)[0].lower() if url.startswith("http") else "invalid"
        source_hosts[host] += 1

    count = len(rows)
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "record_count": count,
        "unique_id_count": len(set(ids)) - (1 if "" in ids else 0),
        "duplicate_id_count": len(duplicate_ids),
        "missing_id_count": missing_ids,
        "missing_or_invalid_url_count": missing_urls,
        "source_hosts": dict(source_hosts),
        "raw_description_cross_listing_contamination_count": len(contaminated),
        "raw_description_cross_listing_contamination_pct": round(100 * len(contaminated) / count, 1) if count else 0,
        "city_label_review_candidates_from_extracted_address": len(city_flags),
        "city_label_review_candidate_pct": round(100 * len(city_flags) / count, 1) if count else 0,
        "records_with_extracted_property_address": location_present,
        "records_without_extracted_property_address": location_missing,
        "location_source_counts": dict(location_source_counts),
        "missing_reserve_count": missing_reserve,
        "missing_auction_date_count": missing_dates,
        "sample_cross_listing_records": contaminated[:25],
        "sample_city_review_records": city_flags[:25],
        "interpretation": "Automated diagnostics only. A city review candidate is not proof of a wrong location; original notices must be checked."
    }
    OUT_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md = [
        "# AuctionPulse data quality audit",
        "",
        f"- Generated: {summary['generated_at']}",
        f"- Records inspected: **{count:,}**",
        f"- Unique IDs: **{summary['unique_id_count']:,}**",
        f"- Duplicate IDs: **{len(duplicate_ids):,}**",
        f"- Records whose raw description mentions other listing IDs: **{len(contaminated):,} ({summary['raw_description_cross_listing_contamination_pct']}%)**",
        f"- Records with extracted property address/locality: **{location_present:,}**",
        f"- Records without extracted property address/locality: **{location_missing:,}**",
        f"- City labels flagged using extracted address only: **{len(city_flags):,}**",
        f"- Missing reserve values: **{missing_reserve:,}**",
        f"- Missing auction dates: **{missing_dates:,}**",
        "",
        "## Interpretation",
        "",
        "This audit checks structural consistency, not legal accuracy or whether an auction remains active. Cross-listing contamination is checked in raw_description only. Location assessment uses property_address/locality from the individual detail page or bank notice. City flags are based only on that extracted address, not unrelated words in raw_description; they are diagnostic candidates, not proof of an incorrect location.",
        "",
        "Do not use this dataset for paid customer alerts until each record is tied to its own source notice and its location, reserve price, EMD, auction date and current status have been verified.",
        "",
        "## Source hosts",
        "",
    ]
    md.extend([f"- {host}: {n:,}" for host, n in source_hosts.most_common()])
    md += ["", "## Sample records requiring review", ""]
    md.extend([f"- {x['id']} ({x['city_label']}): other listing IDs in description: {', '.join(x['other_listing_ids_in_raw_description'])}" for x in contaminated[:15]])
    md += ["", "This report is a quality-control aid, not a certification of the inventory."]
    OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")

    print(json.dumps({k: v for k, v in summary.items() if not k.startswith("sample_")}, indent=2))
    if not rows:
        raise SystemExit("No listing records available")
    if duplicate_ids or missing_ids or missing_urls:
        raise SystemExit("Critical structural data-quality failure; inspect audit report")

if __name__ == "__main__":
    main()
