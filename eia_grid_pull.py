"""
eia_grid_pull.py

Pulls hourly electricity generation-by-fuel-type data from the U.S. Energy
Information Administration (EIA) API v2, for a chosen grid region (default:
ISO New England, which covers Massachusetts/Boston), and appends new rows
to a growing CSV that's already shaped for Tableau (one row per hour per
fuel type -- long format, no manual reshaping needed).

Run it once to seed history, then put it on a schedule (cron / Task
Scheduler) to keep the CSV current automatically. See README.md.
"""

import os          # read environment variables (like the API key) and check if files exist
import csv         # read/write the CSV file
import sys         # exit the program early with an error code when something goes wrong
import time        # pause between API requests (the sleep between pages)
import argparse    # parse command-line options like --region and --out
from datetime import datetime, timedelta, timezone  # do date math (compute start/end times)

import requests                 # make HTTP calls to the EIA API
from dotenv import load_dotenv  # load variables from a .env file into the environment

load_dotenv()  # read the .env file so EIA_API_KEY becomes available via os.environ

# Pull the API key that load_dotenv() just put into the environment. None if it's missing.
API_KEY = os.environ.get("EIA_API_KEY")
# The EIA endpoint for hourly generation-by-fuel-type data.
BASE_URL = "https://api.eia.gov/v2/electricity/rto/fuel-type-data/data/"
PAGE_SIZE = 5000  # EIA's max rows per request
REQUEST_DELAY_SECONDS = 0.5  # be polite / stay under EIA's rate limits

# The exact column order written to the CSV (also used to detect duplicate rows).
FIELDNAMES = ["period_utc", "region_code", "region_name", "fuel_code", "fuel_name", "generation_mwh"]


def parse_args():
    # Set up the command-line interface and describe what the script does.
    p = argparse.ArgumentParser(description="Pull hourly EIA grid fuel-mix data into a Tableau-ready CSV.")
    # --region: which grid operator to pull (defaults to ISO New England).
    p.add_argument("--region", default="ISNE", help="EIA balancing authority code (default: ISNE = ISO New England)")
    # --out: where to write/append the CSV file.
    p.add_argument("--out", default="eia_grid_data.csv", help="Output CSV path (default: eia_grid_data.csv)")
    # --seed-days: on the very first run (no CSV yet), how much history to grab.
    p.add_argument("--seed-days", type=int, default=14, help="On first run, how many days of history to pull (default: 14)")
    # Actually read the arguments the user typed and hand them back.
    return p.parse_args()


def existing_keys_and_latest(path):
    """Read whatever's already in the CSV so we never write duplicate rows,
    and figure out the latest hour we already have so we know where to resume."""
    keys = set()    # a set of (hour, region, fuel) tuples we've already saved
    latest = None   # the most recent hour timestamp seen in the file
    # If the CSV doesn't exist yet (first run), there's nothing to read -- return empties.
    if not os.path.exists(path):
        return keys, latest
    # Open the existing CSV and walk through every row.
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)  # read each row as a dict keyed by the header names
        for row in reader:
            # Build a unique fingerprint for this row: same hour + region + fuel = duplicate.
            key = (row["period_utc"], row["region_code"], row["fuel_code"])
            keys.add(key)  # remember it so we can skip it later
            # Track the newest timestamp (string comparison works because of the YYYY-MM-DDTHH format).
            if latest is None or row["period_utc"] > latest:
                latest = row["period_utc"]
    # Hand back the set of known rows and the latest hour we have.
    return keys, latest


def fetch_page(region, start, end, offset):
    # Build the query parameters the EIA API expects for one page of results.
    params = {
        "api_key": API_KEY,               # authenticate the request
        "frequency": "hourly",            # we want hourly (not daily/monthly) data
        "data[0]": "value",               # ask for the generation "value" column
        "facets[respondent][]": region,   # filter to just our chosen grid region
        "start": start,                   # earliest hour to pull
        "end": end,                       # latest hour to pull
        "sort[0][column]": "period",      # sort by time...
        "sort[0][direction]": "asc",      # ...oldest first
        "offset": offset,                 # where in the result set this page starts (for paging)
        "length": PAGE_SIZE,              # how many rows to return in this page
    }
    # Send the GET request; give up if it takes longer than 30 seconds.
    resp = requests.get(BASE_URL, params=params, timeout=30)
    # If EIA didn't return "200 OK", raise an error with the status and a snippet of the message.
    if resp.status_code != 200:
        raise RuntimeError(f"EIA API error {resp.status_code}: {resp.text[:500]}")
    # Parse the JSON response body into a Python dict.
    payload = resp.json()
    # Sanity-check the response has the shape we expect before digging into it.
    if "response" not in payload or "data" not in payload["response"]:
        raise RuntimeError(f"Unexpected EIA API response shape: {payload}")
    # Return just the list of data rows from this page.
    return payload["response"]["data"]


def fetch_all(region, start, end):
    """Page through the EIA API until we've pulled everything in range."""
    all_rows = []   # collect rows from every page here
    offset = 0      # start at the first row
    while True:
        # Grab one page of results.
        rows = fetch_page(region, start, end, offset)
        # No rows returned means we've reached the end -- stop.
        if not rows:
            break
        # Add this page's rows to the running total.
        all_rows.extend(rows)
        # A partial page (fewer than the max) means this was the last page -- stop.
        if len(rows) < PAGE_SIZE:
            break
        # Otherwise move the window forward by one full page...
        offset += PAGE_SIZE
        # ...and wait a moment before the next request to respect rate limits.
        time.sleep(REQUEST_DELAY_SECONDS)
    # Return every row we collected across all pages.
    return all_rows


def to_output_row(raw):
    # Convert one raw EIA API record into our tidy CSV column names.
    return {
        "period_utc": raw.get("period"),            # timestamp of the hour
        "region_code": raw.get("respondent"),       # short region code (e.g. ISNE)
        "region_name": raw.get("respondent-name"),  # human-readable region name
        "fuel_code": raw.get("fueltype"),           # short fuel code (e.g. NG, SUN)
        "fuel_name": raw.get("type-name"),          # human-readable fuel name
        "generation_mwh": raw.get("value"),         # megawatt-hours generated
    }


def main():
    # Read the command-line options the user provided.
    args = parse_args()

    # Bail out early with a helpful message if there's no API key set up.
    if not API_KEY:
        print("Missing EIA_API_KEY. Copy .env.example to .env and add your free key from https://www.eia.gov/opendata/")
        sys.exit(1)

    # Load what's already saved so we can skip duplicates and know where to resume.
    existing, latest = existing_keys_and_latest(args.out)

    if latest:
        # We already have data: start one hour after the latest hour we've saved.
        start_dt = datetime.strptime(latest, "%Y-%m-%dT%H") + timedelta(hours=1)
        start = start_dt.strftime("%Y-%m-%dT%H")
        print(f"Existing data found. Resuming from {start} UTC.")
    else:
        # First run, no data yet: go back --seed-days days from now as the starting point.
        start_dt = datetime.now(timezone.utc) - timedelta(days=args.seed_days)
        start = start_dt.strftime("%Y-%m-%dT%H")
        print(f"No existing data. Seeding the last {args.seed_days} days, starting {start} UTC.")

    # The end of the range is "right now" (current UTC hour).
    end = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")

    # If our start is already at/after the end, there's nothing new to fetch.
    if start >= end:
        print("Already up to date -- nothing new to pull.")
        return

    # Pull all the data in the range; if the API call fails, report it and exit.
    try:
        raw_rows = fetch_all(args.region, start, end)
    except Exception as e:
        print(f"Error pulling data from EIA: {e}")
        sys.exit(1)

    new_rows = []  # rows we haven't already saved before
    for raw in raw_rows:
        # Reshape the raw record into our CSV format.
        out = to_output_row(raw)
        # Build the same fingerprint used to detect duplicates.
        key = (out["period_utc"], out["region_code"], out["fuel_code"])
        # Only keep it if we've never seen this exact row.
        if key not in existing:
            new_rows.append(out)
            existing.add(key)  # mark it seen so duplicates within this batch are skipped too

    # If nothing new came back, say so and stop.
    if not new_rows:
        print("Pulled data from EIA, but no new rows (already up to date).")
        return

    # Check whether the CSV already exists (so we know if we need to write a header).
    file_exists = os.path.exists(args.out)
    # Open the CSV in append mode -- we add to it rather than overwrite it.
    with open(args.out, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        # Write the column header row only if the file is brand new.
        if not file_exists:
            writer.writeheader()
        # Append all the new rows at once.
        writer.writerows(new_rows)

    # Report how many rows we added.
    print(f"Added {len(new_rows)} new rows to {args.out}.")


# Only run main() when this file is executed directly (not when imported as a module).
if __name__ == "__main__":
    main()
