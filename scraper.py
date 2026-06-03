import re
import json
from bs4 import BeautifulSoup
from urllib.parse import urlparse
from curl_cffi import requests as cffi_requests

CFFI_HEADERS = {
    "Accept-Language": "de-CH,de;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}

# CSS selectors per domain (queried on static HTML)
SHOP_SELECTORS = {
    # Swiss shops
    "sc-schweiz.ch": {
        "price": [".product-price--final", ".product-price"],
        "title": ["h1.product-name", "h1"],
        "image": [".product-detail-image img", ".woocommerce-product-gallery img"],
        "currency": "CHF",
    },
    "pmphotomedia.ch": {
        "price": [".product-price--final", ".ep--summary-fixed-price", ".ep--summary-fixed__priceF"],
        "title": ["h1.product-name", "h1"],
        "image": [".product-main-image img", ".ep--main-image img"],
        "currency": "CHF",
    },
    "foto-zumstein.ch": {
        "price": [
            ".product-info-price .price-wrapper .price",
            ".product-info-main .price-wrapper .price",
            "span.price",
        ],
        "title": ["h1.page-title span", "h1"],
        "image": [".gallery-placeholder img", ".fotorama__img"],
        "currency": "CHF",
    },
    # German shops
    "amazon.de": {
        "price": [
            ".priceToPay .a-offscreen",
            "#corePrice_feature_div .a-offscreen",
            "#priceblock_ourprice",
            "#priceblock_dealprice",
            "#price_inside_buybox",
            ".a-price .a-offscreen",
        ],
        "title": ["#productTitle", "h1.a-size-large"],
        "image": ["#landingImage", "#imgBlkFront"],
        "currency": "€",
    },
    "amazon.com": {
        "price": [
            ".priceToPay .a-offscreen",
            "#corePrice_feature_div .a-offscreen",
            "#priceblock_ourprice",
            ".a-price .a-offscreen",
        ],
        "title": ["#productTitle"],
        "image": ["#landingImage"],
        "currency": "$",
    },
    "mediamarkt.de": {
        "price": [
            "[data-test='branded-price-whole-value']",
            "[class*='Price__value']",
            "[class*='price__value']",
            "[class*='StyledPrice']",
        ],
        "title": ["h1[data-test='mms-pdp-heading']", "h1"],
        "image": ["[data-test='mms-pdp-gallery'] img"],
        "currency": "€",
    },
    "saturn.de": {
        "price": [
            "[data-test='branded-price-whole-value']",
            "[class*='Price__value']",
            "[class*='price__value']",
        ],
        "title": ["h1[data-test='mms-pdp-heading']", "h1"],
        "image": ["[data-test='mms-pdp-gallery'] img"],
        "currency": "€",
    },
    "otto.de": {
        "price": [".prd-price__amount", "[data-qa='price']", ".price__amount"],
        "title": ["h1.prd-title", "h1[itemprop='name']", "h1"],
        "image": [".prd-gallery__image img"],
        "currency": "€",
    },
    "ebay.de": {
        "price": ["#prcIsum", ".x-price-primary .ux-textspans", "[itemprop='price']"],
        "title": ["h1.x-item-title__mainTitle span", "#itemTitle"],
        "image": ["#icImg", ".ux-image-carousel-item img"],
        "currency": "€",
    },
    "alternate.de": {
        "price": [".price-container .price", "[itemprop='price']", ".price"],
        "title": ["h1[itemprop='name']", "h1"],
        "image": ["#bigpic"],
        "currency": "€",
    },
    "notebooksbilliger.de": {
        "price": ["[data-qa='price']", ".price-block .price", ".product-price"],
        "title": ["h1[itemprop='name']", "h1"],
        "image": [".product-image img"],
        "currency": "€",
    },
    "cyberport.de": {
        "price": [".product-price", "[itemprop='price']", ".price"],
        "title": ["h1"],
        "image": [".product-image img"],
        "currency": "€",
    },
    "expert.de": {
        "price": [".price", "[itemprop='price']"],
        "title": ["h1"],
        "image": [".product-image img"],
        "currency": "€",
    },
    # digifuchs.ch: price is in the <h1> directly after <h2>Preis:</h2>
    "digifuchs.ch": {
        "price": ["h2 + h1"],
        "title": ["h1"],
        "image": ["img[src*='product']", ".product-image img"],
        "currency": "CHF",
    },
    # digitec.ch: price comes via JSON-LD fallback (no static selector needed)
    "digitec.ch": {
        "price": [],
        "title": ["h1"],
        "image": ["meta[property='og:image']"],
        "currency": "CHF",
    },
}


def extract_price_value(price_str: str) -> float | None:
    """Parse price string to float — handles CHF, €, $, Swiss apostrophe format, and '.-' notation."""
    if not price_str:
        return None
    s = price_str.strip()

    # Remove currency symbols and whitespace
    s = re.sub(r"[CHFchf€$£\s\xa0]", "", s)

    # Swiss/German apostrophe thousands separator: 2'598 or 2'598 → 2598
    # Handles both ASCII apostrophe (U+0027) and Unicode right single quote (U+2019)
    s = s.replace("'", "").replace("\u2019", "")

    # Swiss '.-' means '.00'
    s = re.sub(r"\.-$", ".00", s)

    # European thousands dot + comma decimal: 1.299,00 → 1299.00
    if re.search(r"\d\.\d{3},\d{2}", s):
        s = s.replace(".", "").replace(",", ".")
    # US thousands comma + dot decimal: 1,299.00 → 1299.00
    elif re.search(r"\d,\d{3}\.\d{2}", s):
        s = s.replace(",", "")
    else:
        # Simple comma as decimal separator
        s = s.replace(",", ".")

    # Extract first valid number
    m = re.search(r"\d+(?:\.\d+)?", s)
    if m:
        try:
            val = float(m.group())
            if 0.01 <= val <= 100000:
                return val
        except ValueError:
            pass
    return None


def get_domain(url: str) -> str:
    return urlparse(url).netloc.replace("www.", "")


def find_first_soup(soup, selectors: list) -> str | None:
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            text = el.get_text(strip=True)
            if text:
                return text
    return None


def find_image_soup(soup, selectors: list) -> str | None:
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            src = el.get("src") or el.get("data-src") or el.get("data-lazy-src")
            if src and src.startswith("http"):
                return src
    return None


def generic_price_from_soup(soup) -> str | None:
    # Meta tags
    for meta in soup.find_all("meta", {"itemprop": "price"}):
        val = meta.get("content")
        if val:
            return val
    for meta in soup.find_all("meta", {"property": "product:price:amount"}):
        val = meta.get("content")
        if val:
            return val

    # JSON-LD
    for script in soup.find_all("script", {"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "")
            if isinstance(data, list):
                data = data[0]
            if data.get("@type") == "Product":
                offers = data.get("offers", {})
                if isinstance(offers, list):
                    offers = offers[0]
                price = offers.get("price") or data.get("price")
                if price:
                    return str(price)
        except Exception:
            pass

    # CSS classes with price-like text
    for el in soup.find_all(True, {"class": re.compile(r"price|preis", re.I)}):
        text = el.get_text(strip=True)
        if re.search(r"CHF|€|\$|£", text) and re.search(r"\d", text) and len(text) < 40:
            return text

    return None


def format_price(value: float, currency: str) -> str:
    """Format price value with correct currency and locale."""
    if currency == "CHF":
        # Swiss format: CHF 2'598.00
        formatted = f"{value:,.2f}".replace(",", "'")
        return f"CHF {formatted}"
    elif currency == "$":
        return f"$ {value:,.2f}"
    else:
        # German format: 1.299,00 €
        formatted = (
            f"{value:,.2f}"
            .replace(",", "X").replace(".", ",").replace("X", ".")
        )
        return f"{formatted} €"


def scrape_url(url: str) -> dict:
    domain = get_domain(url)

    if "sony.ch" in domain:
        return {
            "url": url,
            "shop": "sony.ch",
            "title": "Sony.ch",
            "price_raw": None,
            "price_value": None,
            "price_display": "Blockiert",
            "image": None,
            "status": "error",
            "error": "Sony.ch blockiert automatische Preisabfragen (Bot-Schutz).",
        }

    # Find matching selectors config
    config = None
    for key in SHOP_SELECTORS:
        if key in domain:
            config = SHOP_SELECTORS[key]
            break

    currency = config["currency"] if config else ("$" if ".com" in domain and "amazon" in domain else "€")
    # Override: .ch domains default to CHF
    if domain.endswith(".ch") and not config:
        currency = "CHF"

    try:
        resp = cffi_requests.get(
            url,
            impersonate="chrome131",
            headers=CFFI_HEADERS,
            timeout=20,
        )

        # Detect bot-challenge pages
        if resp.status_code in (403, 503) or any(
            marker in resp.text[:2000].lower()
            for marker in ["just a moment", "nur einen moment", "cloudflare", "checking your browser"]
        ):
            return {
                "url": url,
                "shop": domain,
                "title": "Zugriff blockiert",
                "price_raw": None,
                "price_value": None,
                "price_display": "Blockiert",
                "image": None,
                "status": "error",
                "error": "Diese Seite blockiert automatische Preisabfragen.",
            }

        soup = BeautifulSoup(resp.text, "lxml")

        raw_price = None
        title = None
        image = None

        if config:
            raw_price = find_first_soup(soup, config["price"])
            title = find_first_soup(soup, config["title"])
            image = find_image_soup(soup, config["image"])

        if not raw_price:
            raw_price = generic_price_from_soup(soup)
        if not title:
            h1 = soup.find("h1")
            title = h1.get_text(strip=True) if h1 else None
            if not title:
                t = soup.find("title")
                title = t.get_text(strip=True) if t else None
        if not image:
            og = soup.find("meta", {"property": "og:image"})
            image = og.get("content") if og else None

        price_value = extract_price_value(raw_price) if raw_price else None

        return {
            "url": url,
            "shop": domain,
            "title": title or "Unbekannt",
            "price_raw": raw_price or "Nicht gefunden",
            "price_value": price_value,
            "price_display": format_price(price_value, currency) if price_value else "N/A",
            "image": image,
            "status": "ok" if price_value else "partial",
        }

    except Exception as e:
        return {
            "url": url,
            "shop": domain,
            "title": "Fehler beim Laden",
            "price_raw": None,
            "price_value": None,
            "price_display": "Fehler",
            "image": None,
            "status": "error",
            "error": str(e),
        }
