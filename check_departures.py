import csv
import datetime
import json
import os
import re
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
    """Fetch all packages from TC list endpoint with pagination."""
    all_packages = []
    page = 0
    while True:
        url = f"{BASE_URL}/package/{MICROSITE_ID}"
        params = {"page": page, "size": 100}
        resp = requests.get(url, headers=get_headers(token), params=params, timeout=60)
        resp.raise_for_status()
        data = resp.json()

        # Extract package list from response
        if isinstance(data, list):
            batch = data
            pagination = {}
        else:
            batch = None
            for key in ("package", "packages", "holidayPackages", "items", "content"):
                if isinstance(data.get(key), list):
                    batch = data[key]
                    break
            batch = batch or []
            pagination = data.get("pagination") or {}

        all_packages.extend(batch)
        print(f"Page {page}: fetched {len(batch)} packages (total so far: {len(all_packages)}) | pagination: {pagination}")

        # Stop if no more pages
        total = pagination.get("total") or pagination.get("totalElements") or pagination.get("totalCount")
        if not batch or (total and len(all_packages) >= total):
            break
        # Also stop if batch was smaller than requested (last page)
        if len(batch) < 100:
            break
        page += 1

    return all_packages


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


def make_slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def tc_package_url(pkg_id, title: str) -> str:
    from urllib.parse import urlparse
    domain = urlparse(BASE_URL).netloc
    slug = make_slug(title)
    return f"https://{domain}/de/idea/{pkg_id}/{slug}"


def classify_status(departure: str, today: str) -> str:
    if departure < today:
        return "PAST"
    soon_limit = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()
    if departure <= soon_limit:
        return "SOON"
    return "UPCOMING"


def main():
    token = authenticate()
    packages = fetch_holiday_packages(token)
    print(f"Fetched {len(packages)} packages from {BASE_URL}/package/{MICROSITE_ID}")

    rows = []
    for pkg in packages:
        if pkg.get("active") is not True:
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

        url = tc_package_url(pkg_id, title)
        departure = pkg.get("departureDate") or (dates[0] if dates else None)
        if departure:
            departure = str(departure)[:10]

        if not departure:
            rows.append({
                "sort_key": "0000-00-00",
                "id": pkg_id,
                "title": title,
                "url": url,
                "departure": "None",
                "status": "NO_DEPARTURES",
                "checked_on": TODAY,
            })
        else:
            rows.append({
                "sort_key": departure,
                "id": pkg_id,
                "title": title,
                "url": url,
                "departure": departure,
                "status": classify_status(departure, TODAY),
                "checked_on": TODAY,
            })

    rows.sort(key=lambda r: (r["sort_key"], str(r["id"])))

    fieldnames = ["id", "title", "departure", "status", "checked_on"]
    with open("departure_renewal_list.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r[k] for k in fieldnames})

    write_html(rows, TODAY)
    print(f"Wrote {len(rows)} active & visible packages to departure_renewal_list.csv and index.html")


STATUS_COLOR = {
    "PAST": "#e53e3e",
    "SOON": "#dd6b20",
    "UPCOMING": "#38a169",
    "NO_DEPARTURES": "#718096",
}


def write_html(rows: list, today: str) -> None:
    def row_html(r):
        color = STATUS_COLOR.get(r["status"], "#718096")
        badge = (
            f'<span style="background:{color};color:#fff;padding:2px 8px;'
            f'border-radius:4px;font-size:0.8em;white-space:nowrap">{r["status"]}</span>'
        )
        link = r.get("url", "")
        id_cell = f'<a href="{link}" target="_blank" rel="noopener">{r["id"]}</a>' if link else str(r["id"])
        title_cell = f'<a href="{link}" target="_blank" rel="noopener">{r["title"]}</a>' if link else r["title"]
        return (
            f"<tr>"
            f"<td>{id_cell}</td>"
            f"<td>{title_cell}</td>"
            f"<td>{r['departure']}</td>"
            f"<td>{badge}</td>"
            f"</tr>\n"
        )

    table_rows = "".join(row_html(r) for r in rows)
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Departure Renewal List</title>
<style>
  body {{ font-family: sans-serif; padding: 1rem 2rem; color: #222; }}
  h1 {{ font-size: 1.4rem; margin-bottom: 0.2rem; }}
  .meta {{ color: #666; font-size: 0.85rem; margin-bottom: 1.5rem; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 0.9rem; }}
  th {{ background: #2d3748; color: #fff; padding: 8px 12px; text-align: left; }}
  td {{ padding: 7px 12px; border-bottom: 1px solid #e2e8f0; vertical-align: middle; }}
  tr:hover td {{ background: #f7fafc; }}
  a {{ color: #2b6cb0; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
<h1>Departure Renewal List</h1>
<p class="meta">Updated: {today} &nbsp;|&nbsp; {len(rows)} active packages &nbsp;|&nbsp;
<a href="departure_renewal_list.csv">Download CSV</a></p>
<table>
<thead><tr>
  <th>ID</th><th>Title</th><th>Departure</th><th>Status</th>
</tr></thead>
<tbody>
{table_rows}</tbody>
</table>
</body>
</html>
"""
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html)


if __name__ == "__main__":
    main()
