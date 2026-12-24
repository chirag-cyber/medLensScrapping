"""Read composition evidence from an explicitly supplied public product URL."""

import json
import re
from urllib.parse import urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup


def fetch_vendor_reference(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if (parsed.scheme != "https" or parsed.netloc not in {"www.medibuddy.in", "medibuddy.in"}
            or not re.fullmatch(r"/order-medicines/[a-z0-9-]+-\d+", parsed.path)):
        return None
    canonical = urlunsplit(("https", parsed.netloc, parsed.path, "", ""))
    try:
        response = requests.get(canonical, timeout=(3, 7), allow_redirects=False)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None

    page = BeautifulSoup(response.text, "html.parser")
    products = []
    for script in page.find_all("script", type="application/ld+json"):
        try:
            entry = json.loads(script.get_text())
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("@type") == "Drug" and entry.get("url") == canonical:
            products.append(entry)
    if len(products) != 1 or not isinstance(products[0].get("name"), str):
        return None

    # Ignore narrative text and related products. The exact PDP has a
    # dedicated Composition heading and value, sometimes rendered twice.
    compositions = set()
    for heading in page.find_all(string=re.compile(r"^\s*Composition\s*$", re.I)):
        parent = heading.parent
        value = parent.find_next_sibling()
        if value is not None:
            compositions.add(value.get_text(" ", strip=True))
    if len(compositions) != 1:
        return None
    composition = compositions.pop()
    if not composition:
        return None
    product = products[0]
    return {
        "platform": "medibuddy",
        "name": product["name"],
        "composition": composition,
        "url": canonical,
    }
