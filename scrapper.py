"""
Augusta, ME Property Owner Scraper
Source: https://gis.vgsi.com/augustame/
Gets: owner name, property address, mailing address, city, zip
Then enriches with phone via FastPeopleSearch
"""

import asyncio
import csv
import json
import random
import re
import time
from pathlib import Path
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

# ─── Config ───────────────────────────────────────────────────────────────────
BASE_URL = "https://gis.vgsi.com/augustame"
SEARCH_URL = f"{BASE_URL}/Search.aspx"
OUTPUT_FILE = "augusta_owners.csv"
CHECKPOINT_FILE = "checkpoint.json"

TARGET_ZIPS = ["04330", "04332", "04333", "04336", "04338"]

# Polite delay range (seconds) — stay under the radar
DELAY_MIN = 2.0
DELAY_MAX = 5.0

FIELDNAMES = [
    "owner_name", "property_address", "property_city",
    "property_state", "property_zip", "mailing_address",
    "mailing_city", "mailing_state", "mailing_zip",
    "land_use", "account_id", "phone"   # phone filled by enricher
]

# ─── Helpers ──────────────────────────────────────────────────────────────────
def delay():
    time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))

def load_checkpoint():
    if Path(CHECKPOINT_FILE).exists():
        with open(CHECKPOINT_FILE) as f:
            return json.load(f)
    return {"done_pids": [], "page": 1}

def save_checkpoint(data):
    with open(CHECKPOINT_FILE, "w") as f:
        json.dump(data, f)

def append_row(row: dict):
    file_exists = Path(OUTPUT_FILE).exists()
    with open(OUTPUT_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)

# ─── VGSI Scraper ─────────────────────────────────────────────────────────────
async def scrape_vgsi():
    checkpoint = load_checkpoint()
    done_pids = set(checkpoint.get("done_pids", []))

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/122.0.0.0 Safari/537.36"
        )
        page = await ctx.new_page()

        for zip_code in TARGET_ZIPS:
            print(f"\n{'='*50}")
            print(f"  Searching ZIP: {zip_code}")
            print(f"{'='*50}")

            # Go to search page
            await page.goto(SEARCH_URL, wait_until="networkidle")
            await asyncio.sleep(2)

            # Try address search by zip — clear fields and type zip
            try:
                # Click "Search by Address" tab if present
                addr_tab = page.locator("text=Address")
                if await addr_tab.count() > 0:
                    await addr_tab.first.click()
                    await asyncio.sleep(1)

                # Fill zip field
                zip_input = page.locator("input[id*='zip' i], input[placeholder*='zip' i]")
                if await zip_input.count() > 0:
                    await zip_input.first.fill(zip_code)
                else:
                    # Fall back: put zip in street field and hope for the best
                    street_input = page.locator("input[id*='street' i], input[id*='Street' i]").first
                    await street_input.fill("")  # leave street empty

                # Click Search button
                search_btn = page.locator("input[value='Search'], button:has-text('Search')").first
                await search_btn.click()
                await page.wait_for_load_state("networkidle")
                await asyncio.sleep(2)

            except Exception as e:
                print(f"  Search input error for {zip_code}: {e}")
                # Fall back to listing all and filtering
                pass

            # Collect all parcel detail links from results pages
            parcel_links = await collect_parcel_links(page, zip_code)
            print(f"  Found {len(parcel_links)} parcels for {zip_code}")

            for pid, url in parcel_links:
                if pid in done_pids:
                    print(f"  [skip] {pid}")
                    continue

                row = await scrape_parcel(page, url, pid)
                if row:
                    # Filter: only include if zip matches our targets
                    if row["property_zip"] in TARGET_ZIPS or row["mailing_zip"] in TARGET_ZIPS:
                        # Filter single-family / residential only (optional)
                        if is_residential(row.get("land_use", "")):
                            append_row(row)
                            print(f"  ✓ {row['owner_name']} | {row['property_address']}")
                        else:
                            print(f"  [skip non-res] {row.get('land_use')}")

                done_pids.add(pid)
                save_checkpoint({"done_pids": list(done_pids)})
                delay()

        await browser.close()
    print(f"\nDone! Results saved to {OUTPUT_FILE}")


async def collect_parcel_links(page, zip_code):
    """Page through search results and collect all parcel detail URLs."""
    links = []
    page_num = 1

    while True:
        # Find all links that go to parcel detail pages
        anchors = await page.locator("a[href*='Parcel.aspx'], a[href*='parcel.aspx']").all()

        for a in anchors:
            href = await a.get_attribute("href")
            if href:
                full_url = href if href.startswith("http") else f"{BASE_URL}/{href.lstrip('/')}"
                # Extract PID from URL
                pid_match = re.search(r"pid=(\d+)", full_url, re.IGNORECASE)
                pid = pid_match.group(1) if pid_match else full_url
                if (pid, full_url) not in links:
                    links.append((pid, full_url))

        # Check for "Next" pagination
        next_btn = page.locator("a:has-text('Next'), input[value='Next']")
        if await next_btn.count() > 0:
            await next_btn.first.click()
            await page.wait_for_load_state("networkidle")
            await asyncio.sleep(2)
            page_num += 1
            print(f"    → Page {page_num}")
        else:
            break

    return links


async def scrape_parcel(page, url, pid):
    """Scrape a single parcel detail page."""
    try:
        await page.goto(url, wait_until="networkidle", timeout=30000)
        await asyncio.sleep(1)

        text = await page.inner_text("body")
        row = parse_parcel_text(text, pid)
        return row

    except PlaywrightTimeout:
        print(f"  [timeout] {url}")
        return None
    except Exception as e:
        print(f"  [error] {url}: {e}")
        return None


def parse_parcel_text(text: str, pid: str) -> dict:
    """Extract fields from parcel page text using regex."""
    def find(pattern, default=""):
        m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        return m.group(1).strip() if m else default

    # Owner name — usually "Owner:" or "Owner of Record"
    owner = find(r"Owner(?:\s+of\s+Record)?[:\s]+([A-Z][^\n]{3,60})")

    # Property location
    prop_addr = find(r"Location[:\s]+(\d+[^\n]{5,60})")
    if not prop_addr:
        prop_addr = find(r"Property Address[:\s]+([^\n]{5,60})")

    # Mailing address block
    mail_addr  = find(r"Mailing\s+Address[:\s]+([^\n]{5,60})")
    mail_city  = find(r"Mailing\s+City[:\s]+([^\n]{2,40})")
    mail_state = find(r"Mailing\s+State[:\s]+([A-Z]{2})")
    mail_zip   = find(r"Mailing\s+Zip[:\s]+(\d{5}(?:-\d{4})?)")

    # Property city/state/zip — often embedded in location line
    prop_zip   = find(r"\bME\s+(\d{5})\b")
    prop_state = "ME" if prop_zip else ""
    prop_city  = find(r"Municipality[:\s]+([^\n]{2,40})")
    if not prop_city:
        prop_city = "Augusta"

    # Land use category
    land_use   = find(r"Land\s+Use[:\s]+([^\n]{3,60})")
    if not land_use:
        land_use = find(r"Use\s+Code[:\s]+([^\n]{3,40})")

    return {
        "owner_name":       owner,
        "property_address": prop_addr,
        "property_city":    prop_city,
        "property_state":   prop_state,
        "property_zip":     prop_zip,
        "mailing_address":  mail_addr,
        "mailing_city":     mail_city,
        "mailing_state":    mail_state,
        "mailing_zip":      mail_zip,
        "land_use":         land_use,
        "account_id":       pid,
        "phone":            ""
    }


def is_residential(land_use: str) -> bool:
    """Return True if land use code looks residential / single-family."""
    if not land_use:
        return True   # keep if unknown
    lu = land_use.upper()
    # Typical VGSI residential codes
    residential_keywords = [
        "SINGLE", "RESIDENTIAL", "CONDO", "MOBILE HOME",
        "TOWNHOUSE", "RES", "SFR", "1 FAMILY", "ONE FAMILY"
    ]
    commercial_keywords = [
        "COMMERCIAL", "INDUSTRIAL", "EXEMPT", "MUNICIPAL",
        "CHURCH", "SCHOOL", "UTILITY", "VACANT LAND", "FOREST"
    ]
    for kw in commercial_keywords:
        if kw in lu:
            return False
    return True


if __name__ == "__main__":
    asyncio.run(scrape_vgsi())