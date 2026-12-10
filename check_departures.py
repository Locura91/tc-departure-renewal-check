import csv
import datetime
import json
import os
import requests

AUTH_CONFIG = json.loads(os.environ["TC_AUTH_JSON"])
AUTH_URL = AUTH_CONFIG["url"].rstrip("/")
USERNAME = AUTH_CONFIG["username"]
PASSWORD = AUTH_CONFIG["password"]
MICROSITE_ID = AUTH_CONFIG["micrositeId"]

if AUTH_URL.endswith("/authentication/authenticate"):
    BASE_URL = AUTH_URL[: -len("/authentication/authenticate")]
else:
    BASE_URL = AUTH_URL.rsplit("/", 1)[0]

TODAY = datetime.date.today().isoformat()


def authenticate() -> str:
    payload = {
        "username": USERNAME,
        "password": PASSWORD,
        "micrositeId": MICROSITE_ID,
    }
    resp = requests.post(AUTH_URL, json=payload, timeout=30)
    print(f"Auth status: {resp.status_code} | Content-Type: {resp.headers.get('Content-Type')}")
    if not resp.text or not resp.text.strip():
        raise RuntimeError(f"Empty response body from {AUTH_URL} (status {resp.status_code})")
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(
            f"Non-JSON response (status {resp.status_code}): {resp.text[:300]!r}"
        ) from exc

    token = data.get("token") or data.get("authToken")
    if not token:
        raise RuntimeError(f"No token in auth response keys: {list(data.keys())}")
    return token


def get_headers(token: str) -> dict:
    return {
        "auth-token": token,
        "Accept": "application/json",
    }


def fetch_holiday_packages(token: str) -> list:
    url = f"{BASE_URL}/package/{MICROSITE_ID}"
    resp = requests.get(url, headers=get_headers(token), timeout=60)
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        return data
    for key in ("packages", "holidayPackages", "items", "content"):
        if isinstance(data.get(key), list):
            return data[key]
    return []


def fetch_package_detail(token: str, pkg_id) -> dict:
    url = f"{BASE_URL}/package/{MICROSITE_ID}/{pkg_id}"
    resp = requests.get(url, headers=get_headers(token), timeout=30)
    resp.raise_for_status()
    return resp.json()


def collect_departure_dates(obj) -> list[str]:
    dates = []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                key_lower = k.lower()
                if any(term in key_lower for term in ("departure", "start", "traveldate", "validfrom")):
                    if isinstance(v, str) and len(v) >= 10 and v[4] == "-" and v[7] == "-":
                        dates.append(v[:10])
                    elif isinstance(v, list):
                        for item in v:
                            if isinstance(item, str) and len(item) >= 10 and item[4] == "-" and item[7] == "-":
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


def main():
    token = authenticate()
    packages = fetch_holiday_packages(token)
    print(f"Fetched {len(packages)} total packages from {BASE_URL}")

    rows = []
    for pkg in packages:
        is_active = pkg.get("active") is True
        is_visible = pkg.get("visible") is True
        if not (is_active and is_visible):
            continue

        pkg_id = pkg.get("id")
        title = pkg.get("title") or pkg.get("name") or ""

        dates = collect_departure_dates(pkg)
        if not dates and pkg_id is not None:
            detail = fetch_package_detail(token, pkg_id)
            dates = collect_departure_dates(detail)

        if not dates:
            sort_key = "0000-00-00"
            earliest = ""
            latest = ""
            status = "NO_DEPARTURES"
        else:
            earliest = dates[0]
            latest = dates[-1]
            sort_key = earliest
            if latest < TODAY:
                status = "ALL_PAST_RENEW"
            elif earliest < TODAY:
                status = "HAS_PAST_DATES"
            else:
                status = "UPCOMING"

        rows.append({
            "sort_key": sort_key,
            "id": pkg_id,
            "title": title,
            "earliest_departure": earliest or "None",
            "latest_departure": latest or "None",
            "status": status,
            "checked_on": TODAY,
        })

    rows.sort(key=lambda r: (r["sort_key"], str(r["id"])))

    with open("departure_renewal_list.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["id", "title", "earliest_departure", "latest_departure", "status", "checked_on"],
        )
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r[k] for k in writer.fieldnames})

    print(f"Wrote {len(rows)} active & visible packages to departure_renewal_list.csv")


if __name__ == "__main__":
    main()
