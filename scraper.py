import io
import json
import re
import time
import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
import pdfplumber
from bs4 import BeautifulSoup


UA = "PSUWatch/1.0"
TODAY = datetime.datetime.now(
    datetime.timezone(datetime.timedelta(hours=8))
).date().isoformat()
robots = {}


def load(path, default):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else default


def save(path, data):
    Path(path).write_text(
        json.dumps(data, ensure_ascii=False, indent=1),
        encoding="utf-8"
    )


def get(url):
    root = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if root not in robots:
        rp = RobotFileParser()
        r = requests.get(
            root + "/robots.txt",
            headers={"User-Agent": UA},
            timeout=30
        )
        if r.status_code >= 500:
            raise RuntimeError("讀不到 robots.txt")
        rp.parse(r.text.splitlines() if r.ok else [])
        robots[root] = rp

    if not robots[root].can_fetch(UA, url):
        raise RuntimeError("robots.txt 不允許")

    time.sleep(2)
    r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
    r.raise_for_status()
    return r


def match(lines, fields):
    """依 fields.json 的別名找「名稱 數值」"""
    out = {}
    for f in fields:
        for alias in f.get("aliases", []):
            for line in lines:
                if line.lower().startswith(alias.lower()):
                    value = line[len(alias):].strip(" :：|\t")
                    if re.search(r"\d", value):
                        out.setdefault(f["key"], value[:120])
    return out


def parse_mornsun_series(url, brand, series, raw):
    """金昇陽系列頁：解析型號表。"""
    soup = BeautifulSoup(get(url).content, "html.parser")
    img = soup.select_one("meta[property='og:image']")

    for tr in soup.find_all("tr"):
        a = tr.select_one("a[href*='sitesearch/index/keyword/']")
        c = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if not a or len(c) < 6:
            continue

        watt = re.fullmatch(r"\d+(\.\d+)?", c[1])
        pdf = tr.select_one("a[href*='/html/pdf/']")
        yield {
            "brand": brand,
            "model": a.get_text(strip=True),
            "url": urljoin(url, a["href"]),
            "series": series,
            "raw_category": raw,
            "watt": float(c[1]) if watt else "",
            "input": c[2],
            "output": c[3],
            "iout": c[4],
            "eff": c[5],
            "iso": next(
                (x for x in c[6:] if re.fullmatch(r"\d+\s*V[AD]C", x)),
                ""
            ),
            "size": next(
                (x for x in c[6:] if re.search(r"\d\s*[x×*]\s*\d", x)),
                ""
            ),
            "pdf": urljoin(url, pdf["href"]) if pdf else "",
            "image": urljoin(url, img["content"]) if img else "",
            "date": ""
        }


def delta_series_from_list(url, brand):
    """
    台達產品總覽：擷取各產品系列入口。
    台達頁面以 /tw/product/{分類}/{分類slug}/{系列}/{系列slug}/{id}
    形式連到系列選擇頁，與金昇陽的 HTML 型號表不同。
    """
    soup = BeautifulSoup(get(url).content, "html.parser")
    config = brand.get("series_category", {})
    found = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        full_url = urljoin(url, href)
        path = urlparse(full_url).path
        parts = [p for p in path.split("/") if p]

        # 只收產品系列頁，排除導覽列分類入口及站內其他連結。
        if not re.search(r"/tw/product/\d+/.+/\d+/.+/\d+/?$", path):
            continue

        title = a.get_text(" ", strip=True)
        if not title or len(title) > 100:
            continue

        heading = a.find_previous(["h2", "h3", "h4"])
        heading_text = heading.get_text(" ", strip=True) if heading else ""
        raw = next(
            (value for key, value in config.items()
             if key.replace(" ", "").lower() in
             heading_text.replace(" ", "").lower()),
            heading_text
        )

        # 有些 LED 頁面將模式標題放在 h3；若找不到則回退到產品分類。
        if not raw:
            raw = next(
                (value for key, value in config.items()
                 if key.replace(" ", "").lower() in
                 title.replace(" ", "").lower()),
                "台達產品"
            )

        found[full_url] = (title, raw)

    return found


def _delta_specs(text):
    """從台達系列頁可見文字擷取規格摘要；找不到就留空，不臆測。"""
    clean = re.sub(r"\s+", " ", text)
    specs = {
        "watt": "",
        "input": "",
        "output": "",
        "iout": "",
        "eff": "",
        "iso": "",
        "size": ""
    }

    watt = re.search(r"(\d+(?:\.\d+)?)\s*(?:W|瓦)\b", clean, re.I)
    if watt:
        specs["watt"] = float(watt.group(1))

    input_match = re.search(
        r"(?:輸入電壓|AC\s*input|input voltage)\s*[:：]?\s*"
        r"([0-9.]+\s*(?:-|至|~|～)\s*[0-9.]+\s*(?:Vac|V))",
        clean, re.I
    )
    if input_match:
        specs["input"] = input_match.group(1)

    output_match = re.search(
        r"(?:輸出電壓|output voltage)\s*[:：]?\s*"
        r"([0-9.]+\s*V(?:dc|DC)?)",
        clean, re.I
    )
    if output_match:
        specs["output"] = output_match.group(1)

    eff = re.search(r"(?:效率|efficiency)[^0-9]{0,12}(\d{2,3}(?:\.\d+)?)\s*%", clean, re.I)
    if eff:
        specs["eff"] = eff.group(1)

    return specs


def parse_delta_series(url, brand, series, raw):
    """
    台達系列頁：先嘗試解析頁面內的型號表／型號連結。
    若官方頁面只提供系列選型入口，則以系列作為可追蹤項目，
    保留官方系列頁網址及頁面描述，不虛構單一型號。
    """
    soup = BeautifulSoup(get(url).content, "html.parser")
    page_text = soup.get_text(" ", strip=True)
    image = soup.select_one("meta[property='og:image']")
    image_url = urljoin(url, image["content"]) if image and image.get("content") else ""

    # 可能存在表格型號列，優先使用實際型號。
    model_rows = []
    for tr in soup.find_all("tr"):
        cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if not cells:
            continue
        model_link = tr.find("a", href=True)
        model_name = model_link.get_text(" ", strip=True) if model_link else ""
        if model_name and re.search(r"[A-Z].*\d|\d.*[A-Z]", model_name, re.I):
            model_rows.append((model_name, urljoin(url, model_link["href"]), cells))

    if model_rows:
        for model, model_url, cells in model_rows:
            text = " ".join(cells)
            specs = _delta_specs(text)
            yield {
                "brand": brand,
                "model": model,
                "record_type": "model",
                "url": model_url,
                "series": series,
                "raw_category": raw,
                **specs,
                "pdf": "",
                "image": image_url,
                "date": "",
                "description": text[:1000]
            }
        return

    # 台達產品總覽中的系列頁本身包含系列特色；作為系列級資料保存。
    description = page_text[:1000]
    specs = _delta_specs(description)
    yield {
        "brand": brand,
        "model": series,
        "record_type": "series",
        "url": url,
        "series": series,
        "raw_category": raw,
        **specs,
        "pdf": "",
        "image": image_url,
        "date": "",
        "description": description
    }


def add_pdf(item, fields):
    """只補網頁表格缺的欄位。"""
    try:
        if not item.get("pdf"):
            return
        data = get(item["pdf"]).content
        if not data.startswith(b"%PDF"):
            return
        with pdfplumber.open(io.BytesIO(data)) as doc:
            text = "\n".join(p.extract_text() or "" for p in doc.pages[:8])
        for k, v in match(text.split("\n"), fields).items():
            if k != "watt" and not item.get(k):
                item[k] = v
    except Exception as e:
        print("PDF 失敗", item.get("pdf", ""), e)


def main():
    fields = load("fields.json", [])
    db = load("products.json", {"seen": {}, "products": {}})
    db.setdefault("seen", {})
    db.setdefault("products", {})
    done, errors = set(db.get("done", [])), []

    for brand in load("brands.json", []):
        name = brand["name"]
        series = {}
        list_failed = False
        seen = db["seen"].get(name)

        try:
            if "deltaww.com" in brand.get("list_url", ""):
                series = delta_series_from_list(brand["list_url"], brand)
            else:
                soup = BeautifulSoup(get(brand["list_url"]).content, "html.parser")
                for box in soup.select("aside.pro-aside .dl_box"):
                    head = box.select_one(".classification p")
                    cat = re.sub(
                        r"\(.*?\)$",
                        "",
                        head.get_text(strip=True)
                    ) if head else ""
                    if cat in brand.get("skip", []):
                        continue
                    for a in box.select("dd a[href]"):
                        title = a.get_text(strip=True)
                        raw = next(
                            (v for k, v in brand.get("series_category", {}).items()
                             if k in title),
                            cat
                        )
                        series.setdefault(
                            urljoin(brand["list_url"], a["href"]),
                            (title, raw)
                        )
        except Exception as e:
            errors.append(f"{name} 產品總覽：{e}")

        if not series:
            list_failed = True
            errors.append(f"{name}: 找不到系列連結")

        found = set()
        for url, (title, raw) in series.items():
            try:
                if "deltaww.com" in brand.get("list_url", ""):
                    items = list(parse_delta_series(url, name, title, raw))
                else:
                    items = list(parse_mornsun_series(url, name, title, raw))

                if not items:
                    raise RuntimeError("沒有解析到產品或系列資料")
            except Exception as e:
                errors.append(f"{url}: {e}")
                continue

            baseline = seen is None or (url in seen and url not in done)

            for item in items:
                key = name + "|" + item["model"]
                if key in found:
                    continue
                found.add(key)

                old = db["products"].get(key)
                item["is_new"] = old["is_new"] if old else not baseline
                item["first_seen"] = old["first_seen"] if old else TODAY

                if old:
                    for k, v in old.items():
                        if not item.get(k):
                            item[k] = v
                elif item["is_new"] and item.get("pdf"):
                    add_pdf(item, fields)

                if item["is_new"] and not item.get("date"):
                    item["date"] = item["first_seen"]

                db["products"][key] = item

            done.add(url)

        if seen is None and not list_failed:
            db["seen"][name] = sorted(series)

    db["done"] = sorted(done)

    rules = {
        k.lower(): v
        for k, v in load("category_rules.json", {}).items()
    }
    pending = {}

    for key, product in db["products"].items():
        raw = product.get("raw_category", "")
        category = (
            rules.get("model:" + key.lower())
            or rules.get(raw.lower())
            or "待確認分類"
        )
        product["category"] = category

        if category == "待確認分類":
            rule = raw.lower() if raw else "model:" + key.lower()
            pending.setdefault(
                rule,
                {
                    "rule": rule,
                    "name": raw or "無法判斷分類",
                    "brand": product["brand"],
                    "model": product["model"],
                    "url": product["url"]
                }
            )

    db["updated"] = TODAY
    db["errors"] = errors
    save("products.json", db)
    save("pending_questions.json", list(pending.values()))

    brand_counts = {}
    for product in db["products"].values():
        brand_counts[product.get("brand", "")] = (
            brand_counts.get(product.get("brand", ""), 0) + 1
        )

    print(
        len(db["products"]),
        "筆產品；品牌筆數",
        brand_counts,
        "；錯誤",
        errors[:20]
    )
    if not db["products"]:
        raise SystemExit("沒有抓到任何產品，請檢查 brands.json")


if __name__ == "__main__":
    main()
