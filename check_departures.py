import csv
import datetime
import json
import os
import requests

AUTH_CONFIG = json.loads(os.environ["TC_AUTH_JSON"])
USERNAME = AUTH_CONFIG["username"]
PASSWORD = AUTH_CONFIG["password"]
MICROSITE_ID = AUTH_CONFIG["micrositeId"]

# TC_AUTH_JSON["url"] may be the full auth URL or just the base URL.
# Normalise: strip the auth path if present, leaving the base URL.
_raw_url = AUTH_CONFIG["url"].rstrip("/")
if _raw_url.endswith("/authentication/authenticate"):
    BASE_URL = _raw_url[: -len("/authentication/authenticate")]
else:
    BASE_URL = _raw_url

AUTH_URL = f"{BASE_URL}/authentication/authenticate"

TODAY = datetime.date.today().isoformat()


def authenticate() -> str:
    payload = {
        "username": USERNAME,
        "password": PASSWORD,
        "micrositeId": MICROSITE_ID,
    }
    # Content-Type header is required by TC — without it the API returns HTML.
    headers = {"Content-Type": "application/json"}
    resp = requests.post(AUTH_URL, json=payload, headers=headers, timeout=30)
    print(f"Auth status: {resp.status_code} | Content-Type: {resp.headers.get('Content-Type')}")
    if not resp.text or not resp.text.strip():
        raise RuntimeError(f"Empty response from {AUTH_URL} (status {resp.status_code})")
    resp.raise_for_status()

    content_type = resp.headers.get("Content-Type", "")
    if "text/html" in content_type:
        raise RuntimeError(
            f"Auth endpoint returned HTML instead of JSON — wrong URL in TC_AUTH_JSON.\n"
            f"URL used: {AUTH_URL}\n"
            f"Try changing the 'url' in TC_AUTH_JSON to end with "
            f"'/admin/api/authentication/authenticate' instead of '/api/authentication/authenticate'.\n"
            f"Content-Type: {content_type}"
        )

    # TC returns the token as the "auth-token" response header (primary path).
    token = resp.headers.get("auth-token") or resp.headers.get("Auth-Token")

    # Fallback: some TC environments also embed the token in the JSON body.
    if not token:
        try:
            data = resp.json()
            token = (
                data.get("token")
                or data.get("authToken")
                or data.get("auth-token")
            )
            if not token and isinstance(data, str):
                token = data.strip().strip('"')
        except ValueError:
            pass

    if not token:
        raise RuntimeError(
            f"No auth token found in response headers or body.\n"
            f"Status: {resp.status_code}\n"
            f"Headers: {dict(resp.headers)}\n"
            f"Body (first 300 chars): {resp.text[:300]!r}"
        )
    return token


def get_headers(token: str) -> dict:
    return {
        "auth-token": token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def fetch_holiday_packages(token: str) -> list:
    """Fetch all packages from TC list endpoint.

    TC's list API returns only future-departure packages.  Past-departure
    packages are excluded, which is fine here: we classify by departure date
    and the list endpoint already tells us which packages are upcoming vs. not.
    """
    url = f"{BASE_URL}/package/{MICROSITE_ID}"
    resp = requests.get(url, headers=get_headers(token), timeout=60)
    print(f"Package list status: {resp.status_code}")
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        return data
    # TC standard response: {"pagination": {...}, "package": [...]}
    for key in ("package", "packages", "holidayPackages", "items", "content"):
        if isinstance(data.get(key), list):
            return data[key]
    return []


def fetch_package_detail(token: str, pkg_id) -> dict:
    url = f"{BASE_URL}/package/{MICROSITE_ID}/{pkg_id}"
    resp = requests.get(url, headers=get_headers(token), timeout=30)
    resp.raise_for_status()
    return resp.json()


# Field names TC uses for departure/start dates (case-insensitive substring match).
_DATE_HINTS = ("departuredate", "startdate", "traveldate", "validfrom", "departure", "start")


def _is_date_string(v: str) -> bool:
    return len(v) >= 10 and v[4] == "-" and v[7] == "-"


def collect_departure_dates(obj) -> list[str]:
    """Walk a TC package object and collect all departure-like date strings."""
    dates = []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                key_lower = k.lower()
                if any(hint in key_lower for hint in _DATE_HINTS):
                    if isinstance(v, str) and _is_date_string(v):
                        dates.append(v[:10])
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, str) and _is_date_string(item):
                                dates.append(item[:10])
                            else:
                                walk(item)
                else:
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj)
    return sorted(set(dates))


def classify_status(earliest: str, latest: str, today: str) -> str:
    if latest < today:
        return "ALL_PAST_RENEW"
    if earliest < today:
        return "HAS_PAST_DATES"
    return "UPCOMING"


def main():
    token = authenticate()
    packages = fetch_holiday_packages(token)
    print(f"Fetched {len(packages)} packages from {BASE_URL}/package/{MICROSITE_ID}")

    rows = []
    for pkg in packages:
        if not (pkg.get("active") is True and pkg.get("visible") is True):
            continue

        pkg_id = pkg.get("id") or pkg.get("holidayPackageId") or pkg.get("packageId")
        title = pkg.get("title") or pkg.get("name") or pkg.get("description") or ""
        if isinstance(title, dict):
            title = title.get("value") or title.get("text") or str(title)
        title = str(title).strip()

        dates = collect_departure_dates(pkg)
        if not dates and pkg_id is not None:
            try:
                detail = fetch_package_detail(token, pkg_id)
                dates = collect_departure_dates(detail)
            except Exception as exc:
                print(f"  Warning: could not fetch detail for {pkg_id}: {exc}")

        if not dates:
            rows.append({
                "sort_key": "0000-00-00",
                "id": pkg_id,
                "title": title,
                "earliest_departure": "None",
                "latest_departure": "None",
                "status": "NO_DEPARTURES",
                "checked_on": TODAY,
            })
        else:
            earliest, latest = dates[0], dates[-1]
            rows.append({
                "sort_key": earliest,
                "id": pkg_id,
                "title": title,
                "earliest_departure": earliest,
                "latest_departure": latest,
                "status": classify_status(earliest, latest, TODAY),
                "checked_on": TODAY,
            })

    rows.sort(key=lambda r: (r["sort_key"], str(r["id"])))

    fieldnames = ["id", "title", "earliest_departure", "latest_departure", "status", "checked_on"]
    with open("departure_renewal_list.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r[k] for k in fieldnames})

    print(f"Wrote {len(rows)} active & visible packages to departure_renewal_list.csv")


if __name__ == "__main__":
    main()
