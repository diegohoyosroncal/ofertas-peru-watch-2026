#!/usr/bin/env python3
"""Independent retail price watcher. No comparator scraping or credentials in source."""
import html, json, math, os, re, sys, tempfile, urllib.request, urllib.robotparser
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
CONFIG = ROOT / "products.json"
STATE = ROOT / "history.json"
UA = "OfertasPeruPriceWatch/1.0 (+https://github.com/diegohoyosroncal/ofertas-peru-watch-2026)"
APPROVED_HOSTS = {
    "hiraoka.com.pe",
    "www.hiraoka.com.pe",
    "memorykings.pe",
    "www.memorykings.pe",
    "carsa.pe",
    "www.carsa.pe",
}
VISIBLE_STOCK_RE = re.compile(
    r"(Disponible.{0,35}(unidades|despacho)|En stock|Disponibilidad:\s*Disponible|"
    r"(?<!\d)[1-9][0-9]*\s+unidades\s+disponibles|(?<!\d)[1-9][0-9]*\s+disponibles)",
    re.I,
)
OUT_OF_STOCK_TOKENS = ("outofstock", "soldout", "discontinued")
IN_STOCK_TOKENS = ("instock", "limitedavailability")


class MetaParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.metas = {}
        self.ld = []
        self.in_script = False
        self.buf = ""
        self.title = ""
        self.h1 = ""
        self.in_title = False
        self.in_h1 = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self.in_script = True
            self.buf = ""
        if tag == "title":
            self.in_title = True
        if tag == "h1":
            self.in_h1 = True
        if tag == "meta":
            key = a.get("property") or a.get("name") or a.get("itemprop")
            if key and "content" in a:
                self.metas[key.lower()] = a["content"]

    def handle_endtag(self, tag):
        if tag == "script" and self.in_script:
            self.ld.append(self.buf)
            self.in_script = False
        if tag == "title":
            self.in_title = False
        if tag == "h1":
            self.in_h1 = False

    def handle_data(self, data):
        if self.in_script:
            self.buf += data
        if self.in_title:
            self.title += data
        if self.in_h1:
            self.h1 += data


def number(v):
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip()
    s = re.sub(r"^(?:S/\.?|PEN)\s*", "", s, flags=re.I)
    s = s.replace(" ", "").replace("\xa0", "")
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        s = s.replace(",", ".") if len(parts[-1]) == 2 else s.replace(",", "")
    try:
        value = float(s)
        return round(value, 2) if math.isfinite(value) and 1 <= value <= 100000 else None
    except ValueError:
        return None


def _is_explicit_out_of_stock(availability):
    a = str(availability or "").lower()
    return any(tok in a for tok in OUT_OF_STOCK_TOKENS)


def _is_explicit_in_stock(availability):
    a = str(availability or "").lower()
    return not _is_explicit_out_of_stock(a) and any(tok in a for tok in IN_STOCK_TOKENS)


def scan_jsonld(raw):
    try:
        root = json.loads(html.unescape(raw.strip()))
    except Exception:
        return []
    out = []

    def visit(obj):
        if isinstance(obj, list):
            for x in obj:
                visit(x)
        if not isinstance(obj, dict):
            return
        types = obj.get("@type", [])
        types = [types] if isinstance(types, str) else types
        if "Product" in types:
            offers = obj.get("offers", [])
            offers = [offers] if isinstance(offers, dict) else offers
            for o in offers:
                if isinstance(o, dict):
                    value = number(o.get("price") or o.get("lowPrice"))
                    if not value and isinstance(o.get("priceSpecification"), dict):
                        value = number(o["priceSpecification"].get("price"))
                    if value:
                        out.append({
                            "price": value,
                            "name": str(obj.get("name", "")),
                            "availability": str(o.get("availability", "")),
                        })
        if "@graph" in obj:
            visit(obj["@graph"])

    visit(root)
    return out


def parse_product(page, product):
    p = MetaParser()
    p.feed(page)
    name = html.unescape(p.h1.strip() or p.metas.get("og:title", "").strip() or p.title.strip())
    expected = [x.casefold() for x in product["must_contain"]]
    if not all(x in name.casefold() for x in expected):
        raise ValueError("Mismatched product identity: " + name[:120])
    candidates = []
    for raw in p.ld:
        for item in scan_jsonld(raw):
            if all(x in item["name"].casefold() for x in expected):
                candidates.append(item)
    visible = html.unescape(re.sub(r"<[^>]+>", " ", page))
    if candidates:
        prices = {x["price"] for x in candidates}
        if len(prices) == 1:
            chosen = next(iter(prices))
        else:
            discount = re.search(r"Precio\s+especial\s*S/\.?\s*([\d,.]+)", visible, re.I)
            sale = number(discount.group(1)) if discount else None
            meta = number(p.metas.get("product:price:amount") or p.metas.get("og:price:amount"))
            chosen = sale if sale in prices else (meta if meta in prices else None)
            if chosen is None:
                raise ValueError(
                    "Ambiguous product offers, candidates="
                    + str(sorted(prices))
                    + " meta="
                    + str(meta)
                    + " sale="
                    + str(sale)
                )
        matching = [i for i in candidates if i["price"] == chosen]
        item = next((i for i in matching if _is_explicit_in_stock(i["availability"])), matching[0])
        if _is_explicit_out_of_stock(item["availability"]):
            stock = False
        else:
            stock = _is_explicit_in_stock(item["availability"]) or bool(VISIBLE_STOCK_RE.search(visible))
        return {"price": item["price"], "name": name, "in_stock": stock, "source": "jsonld-validated"}
    for key in ["product:price:amount", "og:price:amount", "price"]:
        v = number(p.metas.get(key))
        if v:
            stock = bool(VISIBLE_STOCK_RE.search(visible))
            return {"price": v, "name": name, "in_stock": stock, "source": "product-meta"}
    m = re.search(r"Precio\s+especial\s*S/\.?\s*([\d,.]+)", visible, re.I)
    if m:
        v = number(m.group(1))
        if v:
            return {
                "price": v,
                "name": name,
                "in_stock": bool(VISIBLE_STOCK_RE.search(visible)),
                "source": "visible-special-price",
            }
    raise ValueError("No reliable product price")


def _check_robots(parts, url):
    robots_url = parts.scheme + "://" + parts.netloc + "/robots.txt"
    rp = urllib.robotparser.RobotFileParser()
    rp.set_url(robots_url)
    req = urllib.request.Request(robots_url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read(250_000).decode("utf-8", "replace")
            rp.parse(raw.splitlines())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            rp.disallow_all = True
        elif 400 <= exc.code < 500:
            rp.allow_all = True
        else:
            raise
    if not rp.can_fetch(UA, url):
        raise PermissionError("robots.txt disallows this URL")


def get_page(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in APPROVED_HOSTS:
        raise ValueError("Unapproved merchant host")
    _check_robots(parts, url)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Accept-Language": "es-PE,es;q=0.9", "Accept": "text/html"},
    )
    with urllib.request.urlopen(req, timeout=14) as resp:
        if not resp.headers.get("Content-Type", "").lower().startswith("text/html"):
            raise ValueError("Not HTML")
        body = resp.read(1_500_001)
        if len(body) > 1_500_000:
            raise ValueError("Page too large")
        return body.decode("utf-8", "replace")


def api(method, path, obj=None):
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        raise ValueError("Missing GitHub runtime token/repository")
    payload = json.dumps(obj).encode() if obj is not None else None
    req = urllib.request.Request(
        "https://api.github.com/repos/" + repo + path,
        data=payload,
        method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "User-Agent": UA,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=14) as resp:
        return json.load(resp)


def alert(product, price, baseline, url, source):
    if baseline is None or baseline <= 0:
        return "alert-failed:invalid-baseline"
    title = "[OFERTA BF 2026] " + product["id"] + " S/" + str(price)
    alt_title = f"[OFERTA BF 2026] {product['id']} S/{price:.2f}"
    try:
        prior = api("GET", "/issues?state=all&per_page=100")
        if any(i.get("title") in {title, alt_title} for i in prior):
            return "already-posted"
        pct = round(100 * (baseline - price) / baseline, 1)
        body = (
            f"Precio actual comprobado en la tienda: S/{price:.2f} para **{product['label']}**.\n"
            f"Referencia histórica anterior: S/{baseline:.2f}; diferencia: **{pct}%**.\n"
            f"Fuente histórica: {product.get('reference_url', 'serie propia 30 días')}.\n"
            f"Precio en tienda: {url}\nOrigen de extracción: {source}.\n"
            "Stock público indicado en la ficha. **Verificar entrega a Lima, garantía y precio final antes de pagar.**\n"
            "No se efectuó ninguna compra."
        )
        owner = os.environ.get("GITHUB_REPOSITORY", "").partition("/")[0]
        if not owner:
            raise ValueError("Missing GitHub repository owner")
        api("POST", "/issues", {"title": title, "body": body + "\n@" + owner, "assignees": [owner]})
        return "issue-posted"
    except Exception as e:
        return "alert-failed:" + str(e)[:140]


def historical_min(previous, fixed_pre_event_min=None):
    """Conservative 30-day floor; do not re-alert a price above an observed low."""
    clean = [
        float(x)
        for x in previous
        if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0
    ]
    if fixed_pre_event_min is not None:
        return min([float(fixed_pre_event_min), *clean])
    return min(clean) if len(clean) >= 7 else None


def is_in_season(now):
    lima = now.astimezone(ZoneInfo("America/Lima")) if now.tzinfo else now.replace(tzinfo=ZoneInfo("America/Lima"))
    return lima.year == 2026 and lima.month == 11 and 2 <= lima.day <= 30


def _atomic_write_json(path, payload):
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def run(now=None):
    current = now if now is not None else datetime.now(ZoneInfo("America/Lima"))
    current = (
        current.astimezone(ZoneInfo("America/Lima"))
        if current.tzinfo
        else current.replace(tzinfo=ZoneInfo("America/Lima"))
    )
    if not is_in_season(current):
        print("out-of-season: no scans")
        return 0
    products = json.loads(CONFIG.read_text(encoding="utf-8"))
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    scanned = 0
    success = 0
    errors = []
    posted = 0
    for pr in products:
        scanned += 1
        try:
            observation = parse_product(get_page(pr["url"]), pr)
            success += 1
            row = state.setdefault(pr["id"], {"observations": []})
            day = current.date().isoformat()
            past = [e for e in row["observations"] if e["date"] < day and e.get("price")]
            previous = [e["price"] for e in past if e["date"] >= (current.date() - timedelta(days=30)).isoformat()]
            baseline = historical_min(previous, pr.get("fixed_pre_event_min"))
            row["observations"] = [e for e in row["observations"] if e["date"] != day]
            row["observations"].append({
                "date": day,
                "price": observation["price"],
                "in_stock": observation["in_stock"],
                "source": observation["source"],
            })
            row["observations"] = [
                e for e in row["observations"] if e["date"] >= (current.date() - timedelta(days=40)).isoformat()
            ]
            notice = "no-discount"
            if baseline and observation["in_stock"] and observation["price"] <= baseline * 0.85:
                notice = alert(pr, observation["price"], baseline, pr["url"], observation["source"])
                if notice == "issue-posted":
                    posted += 1
            print(
                json.dumps(
                    {
                        "id": pr["id"],
                        "price": observation["price"],
                        "stock": observation["in_stock"],
                        "reference": baseline,
                        "result": notice,
                    },
                    ensure_ascii=False,
                )
            )
        except Exception as e:
            errors.append(pr["id"] + ":" + type(e).__name__ + ":" + str(e)[:140])
    _atomic_write_json(STATE, state)
    print(json.dumps({"attempted": scanned, "verified": success, "alerts_created": posted, "errors": errors}, ensure_ascii=False))
    return 1 if success == 0 else 0


def self_test():
    p = {"must_contain": ["galaxy a27", "128gb"]}
    good = (
        '<h1>Samsung Galaxy A27 128GB</h1><script type="application/ld+json">'
        + json.dumps({
            "@type": "Product",
            "name": "Samsung Galaxy A27 128GB",
            "offers": {"price": "949.00", "availability": "https://schema.org/InStock"},
        })
        + "</script>"
    )
    a = parse_product(good, p)
    assert a["price"] == 949 and a["in_stock"]
    assert number("1,449.00") == 1449 and number("949,00") == 949 and number("S/ 1.449,00") == 1449
    try:
        parse_product(good, {"must_contain": ["256gb"]})
        raise AssertionError("must reject wrong SKU")
    except ValueError:
        pass
    assert scan_jsonld("{bad") == []
    assert historical_min([], 1169) == 1169
    assert historical_min([949, 949], 1169) == 949
    assert historical_min([699, 649, 599], 779) == 599
    assert historical_min([1749] * 6) is None
    assert historical_min([1749] * 7) == 1749
    assert datetime(2026, 11, 6, 3, 26, tzinfo=timezone.utc).astimezone(ZoneInfo("America/Lima")).date().isoformat() == "2026-11-05"
    print("SELF_TEST_PASS parser, SKU, historical lows, and Lima calendar boundaries")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        sys.exit(run())
