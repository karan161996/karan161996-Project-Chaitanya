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
        city = str(row.get("city", "") or "").strip()
        if city == "Bengaluru" and NON_BENGALURU_KARNATAKA.search(desc):
            city_flags.append({"id": own_id, "city_label": city, "reason": "description contains another Karnataka district/city term"})
        elif city == "New Delhi" and OUTSIDE_DELHI_NCR.search(desc):
            city_flags.append({"id": own_id, "city_label": city, "reason": "description contains a location outside Delhi/NCR"})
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
        "city_label_review_candidates": len(city_flags),
        "city_label_review_candidate_pct": round(100 * len(city_flags) / count, 1) if count else 0,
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
        f"- City labels requiring source-level review: **{len(city_flags):,} ({summary['city_label_review_candidate_pct']}%)**",
        f"- Missing reserve values: **{missing_reserve:,}**",
        f"- Missing auction dates: **{missing_dates:,}**",
        "",
        "## Interpretation",
        "",
        "This audit checks structural consistency, not legal accuracy or whether an auction remains active. A record whose description contains other listing IDs may have been parsed from a parent container containing multiple cards. City review candidates are diagnostic flags only; they must be checked against the individual notice.",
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
