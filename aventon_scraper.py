import csv
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.exceptions import (
    ConnectionError,
    HTTPError,
    RequestException,
    Timeout,
)


BASE_URL = "https://www.aventon.com"
TARGET_URL = f"{BASE_URL}/collections/ebikes"
CATEGORIES_JSON = "categories.json"
PRODUCTS_JSON = "aveton_products_links.json"
PRODUCT_DETAILS_PREFIX = "aveton_product_details"
SCHEDULER_JSON = "scheduler.json"
OUTPUT_HTML = "page.html"
MAX_RETRIES = 3
RETRY_BACKOFF = 2
REQUEST_TIMEOUT = 30
REQUEST_DELAY = 1
RERUN_INTERVAL = timedelta(weeks=1)
CHECK_INTERVAL = timedelta(hours=1)
SCHEDULE_FMT = "%Y-%m-%d %H:%M:%S"


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler("aventon.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("aventon_scraper")


COOKIES = {
    "localization": "US",
    "cart_currency": "USD",
    "_shopify_y": "b785703a-cbee-4efe-82f0-7f3e618d2efb",
    "_shopify_s": "536846d3-64ba-4d33-8f22-5a4e0731eeff",
    "snize-recommendation": "wg9map2h6bm",
}

HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "accept-language": "en-GB,en-US;q=0.9,en;q=0.8,fr;q=0.7",
    "cache-control": "max-age=0",
    "priority": "u=0, i",
    "sec-ch-ua": '"Google Chrome";v="147", "Not.A/Brand";v="8", "Chromium";v="147"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1",
    "upgrade-insecure-requests": "1",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
}


# ===== Shopify CSV export =====

SHOPIFY_CSV_PREFIX = "aveton_products_shopify"
SHOPIFY_CSV_HEADERS = [
    "Handle", "Title", "Body (HTML)", "Vendor", "Product Category", "Type",
    "Tags", "Published", "Option1 Name", "Option1 Value", "Option2 Name",
    "Option2 Value", "Option3 Name", "Option3 Value", "Variant SKU",
    "Variant Grams", "Variant Inventory Tracker", "Variant Inventory Qty",
    "Variant Inventory Policy", "Variant Fulfillment Service", "Variant Price",
    "Variant Requires Shipping", "Variant Taxable", "Variant Barcode",
    "Image Src", "Image Position", "Image Alt Text", "Gift Card",
    "SEO Title", "SEO Description",
    "Google Shopping / Google Product Category", "Google Shopping / Gender",
    "Google Shopping / Age Group", "Google Shopping / MPN",
    "Google Shopping / Condition", "Google Shopping / Custom Product",
    "Variant Image", "Variant Weight Unit", "Variant Tax Code",
    "Cost per item", "Included / United States", "Price / United States",
    "Compare At Price / United States", "Included / International",
    "Price / International", "Compare At Price / International", "Status",
]
PRODUCT_CATEGORY = "Sporting Goods > Outdoor Recreation > Cycling > Bicycles"
GOOGLE_PRODUCT_CATEGORY = "Sporting Goods > Outdoor Recreation > Cycling > Electric Bicycles"
GOOGLE_AGE_GROUP = "adult"
GOOGLE_CONDITION = "new"
GOOGLE_CUSTOM_PRODUCT = "FALSE"
GOOGLE_GENDER = "unisex"
INTERNAL_TAG_PREFIXES = ("__", "_collection", "filter__", "all_", "refund_fee")
INTERNAL_TAG_SUBSTRINGS = ("_collection", "beeline")
INTERNAL_TAG_EXACT = {"enable_pre_order", "EOL", "DISCONTINUED"}


def _bool_str(value) -> str:
    if value is None:
        return ""
    return "TRUE" if bool(value) else "FALSE"


def _money(value) -> str:
    if value is None:
        return ""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return ""


def _empty_row() -> dict:
    return {h: "" for h in SHOPIFY_CSV_HEADERS}


def _slugify(text: str) -> str:
    text = (text or "").lower().strip()
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"\s+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text[:200]


def _clean_body_html(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(True):
        for attr in list(tag.attrs.keys()):
            if attr.startswith("data-"):
                del tag[attr]
        if "class" in tag.attrs:
            kept = [c for c in tag["class"]
                    if not c.startswith("ace-line") and not c.startswith("old-record-id-")]
            if kept:
                tag["class"] = kept
            else:
                del tag["class"]
    return str(soup).strip()


def _strip_html(html: str) -> str:
    if not html:
        return ""
    return re.sub(r"<[^>]+>", "", html).strip()


def _is_internal_tag(tag: str) -> bool:
    if not tag:
        return True
    if tag in INTERNAL_TAG_EXACT:
        return True
    if tag.startswith(INTERNAL_TAG_PREFIXES):
        return True
    lower = tag.lower()
    return any(sub in lower for sub in INTERNAL_TAG_SUBSTRINGS)


def _derive_breadcrumbs(category: str, title: str) -> list[str]:
    cat = (category or "").lower()
    t = (title or "").lower()
    crumbs = ["Bikes", "Ebikes"]
    if "fat tire" in cat or "fat tire" in t or "sinch" in t:
        crumbs.append("Fat Tire Ebikes")
    elif "cargo" in t or "abound" in t:
        crumbs.append("Cargo Ebikes")
    elif "ramblas" in t or "mountain" in t or "mtb" in t:
        crumbs.append("Mountain Ebikes")
    elif "step-through" in t or "step through" in t:
        crumbs.append("Step-Through Ebikes")
    elif "road" in t or "soltera" in t:
        crumbs.append("Road Ebikes")
    else:
        crumbs.append("Commuter Ebikes")
    return crumbs


def _build_tags_string(raw_tags, category: str, title: str) -> str:
    breadcrumbs = _derive_breadcrumbs(category, title)
    seen_lower = set()
    result = []
    for tag in breadcrumbs:
        key = tag.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            result.append(tag)
    for tag in (raw_tags or []):
        tag = (tag or "").strip()
        if _is_internal_tag(tag):
            continue
        key = tag.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        result.append(tag)
    return ", ".join(result)


def _build_product_rows(product: dict, emit_gallery_rows: bool = True) -> list[dict]:
    rows: list[dict] = []
    handle = product.get("handle") or product.get("slug") or _slugify(product.get("title", ""))
    title = (product.get("title") or "").strip()
    vendor = (product.get("vendor") or "").strip()
    category = (product.get("category") or "").strip()
    product_type = (product.get("product_type") or category or "").strip()

    body_html = _clean_body_html(product.get("description_html") or "")
    seo_source = product.get("meta_description") or product.get("description_text") or _strip_html(body_html)
    seo_desc = _strip_html(seo_source)[:320]
    tags_str = _build_tags_string(product.get("tags"), category, title)

    options = product.get("options") or []
    option_names = [o.get("name", "") for o in options]
    while len(option_names) < 3:
        option_names.append("")

    images = product.get("images") or []
    featured_image = product.get("featured_image") or (images[0] if images else "")
    if featured_image.startswith("//"):
        featured_image = "https:" + featured_image
    image_alt = product.get("og_image_alt") or title

    variants = product.get("variants") or []
    if not variants:
        variants = [{"sku": "", "price": None, "compare_at_price": None,
                     "option1": "", "option2": "", "option3": ""}]

    for idx, variant in enumerate(variants):
        row = _empty_row()
        row["Handle"] = handle
        if idx == 0:
            row["Title"] = title
            row["Body (HTML)"] = body_html
            row["Vendor"] = vendor
            row["Product Category"] = PRODUCT_CATEGORY
            row["Type"] = product_type
            row["Tags"] = tags_str
            row["Published"] = "TRUE"
            row["SEO Title"] = title[:70]
            row["SEO Description"] = seo_desc
            row["Gift Card"] = "FALSE"
            row["Status"] = "active"
            row["Image Src"] = featured_image
            row["Image Position"] = "1" if featured_image else ""
            row["Image Alt Text"] = image_alt
            row["Google Shopping / Google Product Category"] = GOOGLE_PRODUCT_CATEGORY
            row["Google Shopping / Gender"] = GOOGLE_GENDER
            row["Google Shopping / Age Group"] = GOOGLE_AGE_GROUP
            row["Google Shopping / Condition"] = GOOGLE_CONDITION
            row["Google Shopping / Custom Product"] = GOOGLE_CUSTOM_PRODUCT

        row["Option1 Name"] = option_names[0]
        row["Option1 Value"] = variant.get("option1") or ""
        row["Option2 Name"] = option_names[1]
        row["Option2 Value"] = variant.get("option2") or ""
        row["Option3 Name"] = option_names[2]
        row["Option3 Value"] = variant.get("option3") or ""

        row["Variant SKU"] = variant.get("sku") or ""
        weight = variant.get("weight")
        row["Variant Grams"] = str(int(weight)) if isinstance(weight, (int, float)) else "0"
        row["Variant Inventory Tracker"] = variant.get("inventory_management") or "shopify"
        qty = variant.get("inventory_quantity")
        row["Variant Inventory Qty"] = str(int(qty)) if isinstance(qty, (int, float)) else "0"
        row["Variant Inventory Policy"] = "deny"
        row["Variant Fulfillment Service"] = "manual"

        price_cents = variant.get("price")
        compare_cents = variant.get("compare_at_price")
        price = (price_cents / 100) if isinstance(price_cents, (int, float)) else None
        compare = (compare_cents / 100) if isinstance(compare_cents, (int, float)) else None

        row["Variant Price"] = _money(price)
        row["Variant Requires Shipping"] = _bool_str(variant.get("requires_shipping", True))
        row["Variant Taxable"] = _bool_str(variant.get("taxable", True))
        row["Variant Barcode"] = variant.get("barcode") or ""
        row["Variant Image"] = variant.get("featured_image") or ""
        row["Variant Weight Unit"] = "g"
        row["Included / United States"] = "TRUE"
        row["Price / United States"] = _money(price)
        row["Compare At Price / United States"] = _money(compare)
        row["Included / International"] = "TRUE"
        row["Price / International"] = _money(price)
        row["Compare At Price / International"] = _money(compare)
        rows.append(row)

    if emit_gallery_rows:
        start_position = 2 if featured_image else 1
        used_images = {featured_image} if featured_image else set()
        position = start_position
        for img in images:
            if not img:
                continue
            normalized = "https:" + img if img.startswith("//") else img
            if normalized in used_images:
                continue
            row = _empty_row()
            row["Handle"] = handle
            row["Image Src"] = normalized
            row["Image Position"] = str(position)
            row["Image Alt Text"] = image_alt
            rows.append(row)
            used_images.add(normalized)
            position += 1
    return rows


def flatten_variants(details: list[dict]) -> list[dict]:
    """Expand product list to one entry per variant (product fields + `variant`)."""
    out = []
    for product in details:
        if "error" in product:
            continue
        product_fields = {k: v for k, v in product.items() if k != "variants"}
        variants = product.get("variants") or []
        if not variants:
            out.append({**product_fields, "variant": None})
            continue
        for v in variants:
            out.append({**product_fields, "variant": v})
    return out


def convert_to_shopify_csv(products: list[dict], output_path: str) -> int:
    """Write Shopify-import CSV. Auto-detects by_variant shape (singular
    `variant` field) and suppresses gallery image rows so the output is 1:1
    with variants."""
    by_variant_mode = any("variant" in p and "variants" not in p for p in products)
    all_rows: list[dict] = []
    for product in products:
        if product.get("error"):
            continue
        if "variant" in product and "variants" not in product:
            v = product.get("variant")
            product = {**{k: val for k, val in product.items() if k != "variant"},
                       "variants": [v] if v else []}
        all_rows.extend(_build_product_rows(product, emit_gallery_rows=not by_variant_mode))

    with open(output_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=SHOPIFY_CSV_HEADERS,
                                delimiter=",", quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        writer.writerows(all_rows)
    return len(all_rows)


def fetch_page(url: str) -> str:
    last_exc = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            logger.info("Requesting %s (attempt %d/%d)", url, attempt, MAX_RETRIES)
            response = requests.get(
                url,
                cookies=COOKIES,
                headers=HEADERS,
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            logger.info("Fetched %s (status=%d, bytes=%d)", url, response.status_code, len(response.content))
            return response.text
        except HTTPError as exc:
            last_exc = exc
            logger.warning("HTTP error on attempt %d: %s", attempt, exc)
        except Timeout as exc:
            last_exc = exc
            logger.warning("Timeout on attempt %d: %s", attempt, exc)
        except ConnectionError as exc:
            last_exc = exc
            logger.warning("Connection error on attempt %d: %s", attempt, exc)
        except RequestException as exc:
            last_exc = exc
            logger.warning("Request error on attempt %d: %s", attempt, exc)

        if attempt < MAX_RETRIES:
            sleep_for = RETRY_BACKOFF ** attempt
            logger.info("Retrying in %d second(s)...", sleep_for)
            time.sleep(sleep_for)

    logger.error("All %d attempts failed for %s", MAX_RETRIES, url)
    raise RuntimeError(f"Failed to fetch {url} after {MAX_RETRIES} attempts") from last_exc


def save_html(html: str, path: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(html)
        logger.info("Saved HTML to %s", path)
    except OSError as exc:
        logger.error("Failed to write HTML to %s: %s", path, exc)
        raise


def parse_categories(html: str) -> list[dict]:
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:
        logger.error("Failed to parse HTML: %s", exc)
        raise

    sidebar = soup.select_one("#collection-filters-desktop-container")
    if sidebar is None:
        logger.error("Collection sidebar (#collection-filters-desktop-container) not found")
        raise ValueError("Collection sidebar not found in HTML")

    seen = set()
    categories = []

    for anchor in sidebar.select("a.collection-radio-btn"):
        href = (anchor.get("href") or "").strip()
        if not href.startswith("/collections/"):
            continue

        path = href.split("?")[0].split("#")[0].rstrip("/")
        if path in seen:
            continue

        label = anchor.select_one("span:not(.radio-button)")
        name = label.get_text(strip=True) if label else anchor.get_text(" ", strip=True)
        if not name:
            logger.warning("Skipping sidebar entry with empty name: %s", path)
            continue

        seen.add(path)
        categories.append({
            "name": name,
            "url": urljoin(BASE_URL, path),
            "slug": path.rsplit("/", 1)[-1],
        })

    logger.info("Extracted %d sidebar categories", len(categories))
    return categories


def parse_products(html: str) -> list[dict]:
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:
        logger.error("Failed to parse product HTML: %s", exc)
        raise

    seen = set()
    products = []

    for card in soup.select("li.product-card"):
        anchor = card.select_one("a[href^='/products/']")
        if anchor is None:
            continue

        href = (anchor.get("href") or "").strip()
        path = href.split("?")[0].split("#")[0].rstrip("/")
        if not path.startswith("/products/") or path in seen:
            continue

        title_div = card.select_one("div.tw-font-semibold.tw-text-gray-900")
        name = title_div.get_text(strip=True) if title_div else ""
        if not name:
            name = anchor.get_text(" ", strip=True)

        seen.add(path)
        products.append({
            "name": name,
            "url": urljoin(BASE_URL, path),
            "slug": path.rsplit("/", 1)[-1],
        })

    return products


def scrape_category_products(categories: list[dict]) -> list[dict]:
    results = []
    for idx, category in enumerate(categories, 1):
        logger.info("[%d/%d] Scraping category '%s' (%s)", idx, len(categories), category["name"], category["url"])
        try:
            html = fetch_page(category["url"])
            products = parse_products(html)
            logger.info("Found %d products in '%s'", len(products), category["name"])
        except Exception as exc:
            logger.exception("Failed to scrape category '%s': %s", category["name"], exc)
            products = []

        results.append({
            "category": category["name"],
            "slug": category["slug"],
            "url": category["url"],
            "product_count": len(products),
            "products": products,
        })

        if idx < len(categories):
            time.sleep(REQUEST_DELAY)

    return results


SHOPIFY_META_RE = re.compile(r"var meta = (\{.*?\});\n", re.DOTALL)
RECENTLY_VIEWED_RE = re.compile(
    r"<script id='recently-viewed-product-json' type='application/json'>\s*(\{.*?\})\s*</script>",
    re.DOTALL,
)


def parse_specifications(soup: BeautifulSoup) -> dict:
    """Extract grouped tech-spec key/value pairs from #product-specifications.

    Returns {group_name: {label: value, ...}, ...}.
    """
    root = soup.select_one("#product-specifications")
    if not root:
        return {}
    out: dict = {}
    for group in root.select(".tech-spec-group"):
        label = group.select_one(".tw-bg-gray-100 span")
        name = label.get_text(strip=True) if label else (group.get("id") or "")
        if not name:
            continue
        rows: dict = {}
        for line in group.select(".property-line"):
            value_div = line.select_one(".tech-spec-value")
            if value_div is None:
                continue
            divs = line.find_all("div", recursive=False)
            if len(divs) < 2:
                continue
            key = divs[0].get_text(" ", strip=True)
            value = value_div.get_text(" ", strip=True)
            if key:
                rows[key] = value
        if rows:
            out[name] = rows
    return out


def parse_geometry(soup: BeautifulSoup) -> list[dict]:
    """Extract geometry tables from #product-geometry.

    Returns a list of {"headers": [...], "rows": [[...], ...]} per table.
    """
    root = soup.select_one("#product-geometry")
    if not root:
        return []
    tables: list[dict] = []
    for table in root.select("table"):
        headers = [th.get_text(" ", strip=True) for th in table.select("thead th")]
        rows = []
        for tr in table.select("tbody tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.select("td")]
            if cells:
                rows.append(cells)
        if headers or rows:
            tables.append({"headers": headers, "rows": rows})
    return tables


def parse_faqs(soup: BeautifulSoup) -> list[dict]:
    """Extract Q/A pairs from the #product-faqs accordion."""
    root = soup.select_one("#product-faqs")
    if not root:
        return []
    out = []
    for q in root.select(".fwa-question"):
        question_el = q.select_one(".question-text span")
        answer_el = q.select_one(".answer-text")
        question = question_el.get_text(" ", strip=True) if question_el else ""
        answer = answer_el.get_text(" ", strip=True) if answer_el else ""
        if question or answer:
            out.append({"question": question, "answer": answer})
    return out


def fetch_product_json(handle: str) -> dict:
    url = f"{BASE_URL}/products/{handle}.js"
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            logger.info("Requesting JSON %s (attempt %d/%d)", url, attempt, MAX_RETRIES)
            response = requests.get(url, cookies=COOKIES, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            return response.json()
        except (HTTPError, Timeout, ConnectionError, RequestException) as exc:
            logger.warning("JSON fetch error on attempt %d for %s: %s", attempt, url, exc)
        except json.JSONDecodeError as exc:
            logger.warning("JSON decode error on attempt %d for %s: %s", attempt, url, exc)

        if attempt < MAX_RETRIES:
            time.sleep(RETRY_BACKOFF ** attempt)

    logger.error("All %d JSON attempts failed for %s", MAX_RETRIES, url)
    return {}


def parse_product_detail(html: str, url: str) -> dict:
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:
        logger.error("Failed to parse detail HTML for %s: %s", url, exc)
        raise

    title_tag = soup.find("title")
    page_title = title_tag.get_text(strip=True) if title_tag else ""

    desc_tag = soup.select_one("meta[name='description']")
    meta_description = desc_tag["content"].strip() if desc_tag and desc_tag.get("content") else ""

    keywords_tag = soup.select_one("meta[name='keywords']")
    keywords = keywords_tag["content"].strip() if keywords_tag and keywords_tag.get("content") else ""

    canonical_tag = soup.select_one("link[rel='canonical']")
    canonical_url = canonical_tag["href"].strip() if canonical_tag and canonical_tag.get("href") else ""

    def og(prop: str) -> str:
        tag = soup.select_one(f"meta[property='{prop}']")
        return tag["content"].strip() if tag and tag.get("content") else ""

    og_image = og("og:image")
    og_image_alt = og("og:image:alt")
    og_type = og("og:type")
    og_url = og("og:url")
    og_site_name = og("og:site_name")

    product_id = vendor = product_type = handle = None
    meta_variants: list[dict] = []
    match = SHOPIFY_META_RE.search(html)
    if match:
        try:
            meta = json.loads(match.group(1))
            product = meta.get("product") or {}
            product_id = product.get("id")
            vendor = product.get("vendor")
            product_type = product.get("type")
            handle = product.get("handle")
            for v in product.get("variants", []):
                meta_variants.append({
                    "id": v.get("id"),
                    "sku": v.get("sku"),
                    "name": v.get("name"),
                    "public_title": v.get("public_title"),
                    "price": v.get("price"),
                })
        except json.JSONDecodeError as exc:
            logger.warning("Could not parse ShopifyAnalytics.meta JSON for %s: %s", url, exc)
    else:
        logger.warning("ShopifyAnalytics.meta not found in HTML for %s", url)

    color_swatches: dict = {}
    images_by_color: dict = {}
    short_desc = ""
    rv_match = RECENTLY_VIEWED_RE.search(html)
    if rv_match:
        try:
            raw = rv_match.group(1)
            raw_clean = re.sub(r",\s*(?=[}\]])", "", raw)
            rv = json.loads(raw_clean)
            color_swatches = rv.get("colorSwatches") or {}
            images_by_color = rv.get("imagesByColor") or {}
            short_desc = rv.get("short_desc") or ""
        except json.JSONDecodeError as exc:
            logger.warning("Could not parse recently-viewed JSON for %s: %s", url, exc)

    rating_tag = soup.select_one(".jdgm-prev-badge[data-average-rating]")
    rating = None
    review_count = None
    if rating_tag:
        try:
            rating = float(rating_tag.get("data-average-rating"))
            review_count = int(rating_tag.get("data-number-of-reviews") or 0)
        except (TypeError, ValueError):
            pass

    breadcrumbs = [a.get_text(strip=True) for a in soup.select(".breadcrumbs a, nav.breadcrumb a, [class*='breadcrumb'] a") if a.get_text(strip=True)]

    specifications = parse_specifications(soup)
    geometry = parse_geometry(soup)
    faqs = parse_faqs(soup)

    product_json: dict = {}
    if handle:
        product_json = fetch_product_json(handle)

    description_html = product_json.get("description") or ""
    description_text = BeautifulSoup(description_html, "html.parser").get_text(" ", strip=True) if description_html else ""

    json_variants = []
    for v in product_json.get("variants", []):
        json_variants.append({
            "id": v.get("id"),
            "title": v.get("title"),
            "sku": v.get("sku"),
            "available": v.get("available"),
            "price": v.get("price"),
            "compare_at_price": v.get("compare_at_price"),
            "option1": v.get("option1"),
            "option2": v.get("option2"),
            "option3": v.get("option3"),
            "options": v.get("options"),
            "weight": v.get("weight"),
            "barcode": v.get("barcode"),
            "inventory_quantity": v.get("inventory_quantity"),
            "inventory_management": v.get("inventory_management"),
            "inventory_policy": v.get("inventory_policy"),
            "requires_shipping": v.get("requires_shipping"),
            "taxable": v.get("taxable"),
            "featured_image": (v.get("featured_image") or {}).get("src") if v.get("featured_image") else None,
        })

    variants = json_variants or meta_variants

    images = []
    for img in product_json.get("images", []) or []:
        if isinstance(img, str):
            images.append(img if img.startswith("http") else f"https:{img}" if img.startswith("//") else img)

    price_json = product_json.get("price")
    compare_at = product_json.get("compare_at_price")

    title = product_json.get("title") or page_title.split(" – ")[0].split(" - ")[0].strip() or page_title

    return {
        "url": url,
        "canonical_url": canonical_url,
        "handle": handle or product_json.get("handle"),
        "title": title,
        "page_title": page_title,
        "vendor": vendor or product_json.get("vendor"),
        "product_type": product_type or product_json.get("type"),
        "product_id": product_id or product_json.get("id"),
        "available": product_json.get("available"),
        "price": (price_json / 100) if isinstance(price_json, (int, float)) else None,
        "compare_at_price": (compare_at / 100) if isinstance(compare_at, (int, float)) else None,
        "price_min": (product_json.get("price_min") / 100) if isinstance(product_json.get("price_min"), (int, float)) else None,
        "price_max": (product_json.get("price_max") / 100) if isinstance(product_json.get("price_max"), (int, float)) else None,
        "price_varies": product_json.get("price_varies"),
        "currency": "USD",
        "short_description": short_desc,
        "meta_description": meta_description,
        "description_html": description_html,
        "description_text": description_text,
        "keywords": keywords,
        "og_image": og_image,
        "og_image_alt": og_image_alt,
        "og_type": og_type,
        "og_url": og_url,
        "og_site_name": og_site_name,
        "featured_image": (product_json.get("featured_image") if isinstance(product_json.get("featured_image"), str) else ((product_json.get("featured_image") or {}).get("src") if isinstance(product_json.get("featured_image"), dict) else None)) or og_image,
        "images": images,
        "image_count": len(images),
        "color_swatches": color_swatches,
        "images_by_color": images_by_color,
        "options": product_json.get("options") or [],
        "tags": product_json.get("tags") or [],
        "rating": rating,
        "review_count": review_count,
        "breadcrumbs": breadcrumbs,
        "specifications": specifications,
        "geometry": geometry,
        "faqs": faqs,
        "variants": variants,
        "variant_count": len(variants),
        "published_at": product_json.get("published_at"),
        "created_at": product_json.get("created_at"),
    }


def scrape_product_details(categories: list[dict]) -> list[dict]:
    seen = set()
    flat_products = []
    for entry in categories:
        for product in entry.get("products", []):
            url = product.get("url")
            if not url or url in seen:
                continue
            seen.add(url)
            flat_products.append({
                "category": entry.get("category"),
                "name": product.get("name"),
                "url": url,
                "slug": product.get("slug"),
            })

    details = []
    for idx, product in enumerate(flat_products, 1):
        logger.info("[%d/%d] Scraping detail '%s' (%s)", idx, len(flat_products), product["name"], product["url"])
        try:
            html = fetch_page(product["url"])
            detail = parse_product_detail(html, product["url"])
            detail["category"] = product["category"]
            detail["slug"] = product["slug"]
            details.append(detail)
            logger.info("Parsed detail: title='%s', variants=%d", detail.get("title"), len(detail.get("variants", [])))
        except Exception as exc:
            logger.exception("Failed to scrape detail '%s': %s", product["url"], exc)
            details.append({
                "url": product["url"],
                "slug": product["slug"],
                "category": product["category"],
                "error": str(exc),
            })

        if idx < len(flat_products):
            time.sleep(REQUEST_DELAY)

    return details


def save_json(data: list[dict], path: str) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        logger.info("Saved %d records to %s", len(data), path)
    except (OSError, TypeError) as exc:
        logger.error("Failed to write JSON to %s: %s", path, exc)
        raise


def read_scheduler() -> dict:
    if not os.path.exists(SCHEDULER_JSON):
        return {}
    try:
        with open(SCHEDULER_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read %s: %s", SCHEDULER_JSON, exc)
        return {}


def write_scheduler(current_run: datetime, next_run: datetime, last_output: str) -> None:
    data = {
        "current_run": current_run.strftime(SCHEDULE_FMT),
        "next_run": next_run.strftime(SCHEDULE_FMT),
        "last_output_file": last_output,
        "interval": "1 week",
    }
    try:
        with open(SCHEDULER_JSON, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        logger.info("Scheduler updated: current=%s, next=%s", data["current_run"], data["next_run"])
    except OSError as exc:
        logger.error("Failed to write %s: %s", SCHEDULER_JSON, exc)
        raise


def run_scrape_once() -> None:
    logger.info("Starting Aventon scrape run")
    run_start = datetime.now()
    timestamp = run_start.strftime("%Y%m%d_%H%M%S")
    by_variant_path = f"{PRODUCT_DETAILS_PREFIX}.json"

    html = fetch_page(TARGET_URL)
    # save_html(html, OUTPUT_HTML)
    categories = parse_categories(html)
    save_json(categories, CATEGORIES_JSON)

    category_products = scrape_category_products(categories)
    save_json(category_products, PRODUCTS_JSON)

    total = sum(entry["product_count"] for entry in category_products)
    logger.info("Category scraping done: %d categories, %d products total", len(categories), total)

    details = scrape_product_details(category_products)
    logger.info("Detail scraping done: %d products", len(details))

    by_variant = flatten_variants(details)
    save_json(by_variant, by_variant_path)
    logger.info("Wrote %d variant rows to %s", len(by_variant), by_variant_path)

    csv_path = f"{SHOPIFY_CSV_PREFIX}_{timestamp}.csv"
    row_count = convert_to_shopify_csv(by_variant, csv_path)
    logger.info("Wrote Shopify CSV (%d rows) to %s", row_count, csv_path)

    next_run = run_start + RERUN_INTERVAL
    write_scheduler(run_start, next_run, by_variant_path)


def wait_until_next_run() -> None:
    while True:
        schedule = read_scheduler()
        next_run_str = schedule.get("next_run")
        if not next_run_str:
            logger.warning("No next_run in scheduler, exiting wait loop")
            return
        try:
            next_run = datetime.strptime(next_run_str, SCHEDULE_FMT)
        except ValueError as exc:
            logger.error("Invalid next_run format in scheduler: %s", exc)
            return

        now = datetime.now()
        if now >= next_run:
            logger.info("Next run time reached (%s) — re-running scrape", next_run_str)
            return

        remaining = next_run - now
        sleep_seconds = min(CHECK_INTERVAL.total_seconds(), remaining.total_seconds())
        logger.info("Now=%s, next_run=%s, sleeping %ds (remaining %s)",
                    now.strftime(SCHEDULE_FMT), next_run_str, int(sleep_seconds), remaining)
        time.sleep(max(1, int(sleep_seconds)))


def main() -> None:
    while True:
        try:
            run_scrape_once()
        except Exception as exc:
            logger.exception("Scrape run failed: %s", exc)
            retry_at = datetime.now() + CHECK_INTERVAL
            write_scheduler(datetime.now(), retry_at, "")

        try:
            wait_until_next_run()
        except KeyboardInterrupt:
            logger.info("Interrupted by user — exiting scheduler loop")
            break


if __name__ == "__main__":
    main()
