import io, json, re, time, datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
import requests, pdfplumber
from bs4 import BeautifulSoup

UA = "PSUWatch/1.0"
TODAY = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date().isoformat()
robots = {}

def load(path, default):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8-sig")) if p.exists() else default

def save(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

def get(url):
    root = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if root not in robots:
        rp = RobotFileParser()
        r = requests.get(root + "/robots.txt", headers={"User-Agent": UA}, timeout=30)
        if r.status_code >= 500: raise RuntimeError("讀不到 robots.txt")
        rp.parse(r.text.splitlines() if r.ok else [])
        robots[root] = rp
    if not robots[root].can_fetch(UA, url): raise RuntimeError("robots.txt 不允許")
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
                if line.lower().startswith(alias):
                    value = line[len(alias):].strip(" :：|\t")
                    if re.search(r"\d", value):
                        out.setdefault(f["key"], value[:120])
    return out

def parse_series(url, brand, series, raw):
    """讀系列頁的型號表：每個有 keyword 連結的列是一個型號"""
    soup = BeautifulSoup(get(url).content, "html.parser")
    img = soup.select_one("meta[property='og:image']")
    for tr in soup.find_all("tr"):
        a = tr.select_one("a[href*='sitesearch/index/keyword/']")
        c = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if not a or len(c) < 6: continue
        watt = re.fullmatch(r"\d+(\.\d+)?", c[1])
        pdf = tr.select_one("a[href*='/html/pdf/']")
        yield {"brand": brand, "model": a.get_text(strip=True), "url": urljoin(url, a["href"]),
               "series": series, "raw_category": raw, "watt": float(c[1]) if watt else "",
               "input": c[2], "output": c[3], "iout": c[4], "eff": c[5],
               "iso": next((x for x in c[6:] if re.fullmatch(r"\d+\s*V[AD]C", x)), ""),
               "size": next((x for x in c[6:] if re.search(r"\d\s*[x×*]\s*\d", x)), ""),
               "pdf": urljoin(url, pdf["href"]) if pdf else "", "image": urljoin(url, img["content"]) if img else "", "date": ""}

def parse_guide(url, brand, series, raw):
    """讀台達選型指南 PDF：每個型號到下一個型號之間視為同一筆"""
    with pdfplumber.open(io.BytesIO(get(url).content)) as doc:
        text = "\n".join(p.extract_text() or "" for p in doc.pages)
    hits = list(re.finditer(r"\b[A-Z]{2,4}-D?\d[0-9A-Z]{2,}", text))
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(text)
        block, model = text[m.end():min(end, m.end() + 200)], m[0]
        def find(p, src=block):
            x = re.search(p, src)
            return x[0] if x else ""
        watt = re.search(r"([\d.]+)\s*W\b", block.replace(",", ""))
        if not watt or "XX" in model: continue
        volt = re.match(r"[A-Z]+-(\d+)V", model) or re.match(r"ADT-\d{3}[A-Z](\d\d)", model)
        yield {"brand": brand, "model": model, "url": url, "series": series, "raw_category": raw,
               "watt": float(watt[1]), "input": " / ".join(dict.fromkeys(re.findall(r"\d{2,4}\s*-\s*\d{2,4}\s*V(?:AC|DC)", block))),
               "output": volt[1].lstrip("0") + " V" if volt else "", "iout": find(r"[\d.]+\s*A\b"),
               "eff": "", "iso": "", "size": find(r"[\d.]+\s*×\s*[\d.]+\s*×\s*[\d.]+"),
               "pdf": url, "image": "", "date": ""}

MODEL = re.compile(r"[A-Z]{1,6}[0-9A-Z]*-[0-9A-Z][0-9A-Z./\-]*")

def parse_auto(url, brand, saved_html):
    """通用解析：連結文字像型號就收錄，分類取所在區塊的標題"""
    try: html = get(url).content
    except Exception as e:
        print("改用提交的原始碼：", e); html = saved_html
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        model = a.get_text(strip=True)
        if not MODEL.fullmatch(model) or not re.search(r"\d", model): continue
        raw = ""
        for p in a.parents:
            m = re.search(r">\s*([^>]{1,20}?)\s*-", " ".join(p.stripped_strings.__next__().split())  + " " + " ".join(list(p.stripped_strings)[1:3]))
            if m: raw = m[1]; break
            if p.name == "body": break
        if not raw:
            h = a.find_previous(["h2", "h3"])
            raw = h.get_text(strip=True) if h else ""
        w = re.search(r"-(\d+)", model)
        yield {"brand": brand, "model": model, "url": urljoin(url, a["href"]), "series": "", "raw_category": raw,
               "watt": float(w[1]) if w and 5 <= int(w[1]) <= 20000 else "", "input": "", "output": "",
               "iout": "", "eff": "", "iso": "", "size": "", "image": "", "date": "",
               "pdf": f"https://www.meanwell.com.tw/webapp/product/search.aspx?prod={model}" if "meanwell." in url else ""}

def all_brands(db):
    """brands.json 加上網站表單提交的 new_brand_request.json"""
    brands = load("brands.json", [])
    saved = db.setdefault("auto_brands", {})
    html = {}
    for r in [x for f in sorted(Path().glob("new_brand_request*.json")) for x in load(f, [])]:
        if r.get("brand") and r.get("list_url", "").startswith("http"):
            saved[r["brand"]] = r["list_url"].split("#")[0]
            html[r["brand"]] = r.get("html", "")
    known = {b["name"] for b in brands}
    return brands + [{"name": n, "type": "auto", "list_url": u, "html": html.get(n, "")}
                     for n, u in saved.items() if n not in known]

def add_pdf(item, fields):
    """只補網頁表格缺的欄位（系列規格書含多個型號，不覆蓋單一型號數值）"""
    try:
        data = get(item["pdf"]).content
        if not data.startswith(b"%PDF"): return
        with pdfplumber.open(io.BytesIO(data)) as doc:
            text = "\n".join(p.extract_text() or "" for p in doc.pages[:8])
        for k, v in match(text.split("\n"), fields).items():
            if k != "watt" and not item.get(k): item[k] = v
    except Exception as e:
        print("PDF 失敗", item["pdf"], e)

def main():
    fields = load("fields.json", [])
    db = load("products.json", {"seen": {}, "products": {}})
    done, errors = set(db.get("done", [])), []
    for brand in all_brands(db):
        name, series, list_failed = brand["name"], {}, False
        seen = db["seen"].get(name)
        try:
            if brand.get("type") == "auto":
                series[brand["list_url"]] = ("自動解析", "")
            soup = BeautifulSoup("" if brand.get("type") == "auto" else get(brand["list_url"]).content, "html.parser")
            for a in soup.select('a[href*="/medias/categories/"][href$=".pdf"]') if brand.get("type") == "delta" else []:
                box = a.find_parent(class_="product-type-boxitem-sub")
                if box and box.h2:
                    series.setdefault(urljoin(brand["list_url"], a["href"]), ("選型指南", box.h2.get_text(strip=True)))
            for box in soup.select("aside.pro-aside .dl_box"):
                head = box.select_one(".classification p")
                cat = re.sub(r"\(.*?\)$", "", head.get_text(strip=True)) if head else ""
                if cat in brand["skip"]: continue
                for a in box.select("dd a[href]"):
                    title = a.get_text(strip=True)
                    raw = next((v for k, v in brand["series_category"].items() if k in title), cat)
                    series.setdefault(urljoin(brand["list_url"], a["href"]), (title, raw))
        except Exception as e:
            errors.append(f"{name}: {e}")
        if not series:
            list_failed = True; errors.append(f"{name}: 找不到系列連結")
        found = set()
        for url, (title, raw) in series.items():
            try:
                items = list(parse_auto(url, name, brand.get("html", "")) if title == "自動解析" else (parse_guide if title == "選型指南" else parse_series)(url, name, title, raw))
                if not items: raise RuntimeError("沒有型號表")
            except Exception as e:
                errors.append(f"{url}: {e}"); continue
            baseline = seen is None or (url in seen and url not in done)
            for item in items:
                key = name + "|" + item["model"]
                if key in found: continue
                found.add(key)
                old = db["products"].get(key)
                item["is_new"] = old["is_new"] if old else not baseline
                item["first_seen"] = old["first_seen"] if old else TODAY
                if old:
                    for k, v in old.items():
                        if not item.get(k): item[k] = v
                elif item["is_new"] and item["pdf"] and title not in ("選型指南", "自動解析"):
                    add_pdf(item, fields)
                if item["is_new"] and not item["date"]: item["date"] = item["first_seen"]
                db["products"][key] = item
            done.add(url)
        if seen is None and not list_failed: db["seen"][name] = sorted(series)
    db["done"] = sorted(done)
    rules = {k.lower(): v for k, v in load("category_rules.json", {}).items()}
    pending = {}
    for key, p in db["products"].items():
        raw = p["raw_category"]
        p["category"] = rules.get("model:" + key.lower()) or rules.get(raw.lower()) or "待確認分類"
        if p["category"] == "待確認分類":
            rule = raw.lower() if raw else "model:" + key.lower()
            pending.setdefault(rule, {"rule": rule, "name": raw or "無法判斷分類", "brand": p["brand"],
                                      "model": p["model"], "url": p["url"]})
    db["updated"], db["errors"] = TODAY, errors
    save("products.json", db)
    save("pending_questions.json", list(pending.values()))
    print(len(db["products"]), "筆產品；錯誤", errors[:20])
    if not db["products"]: raise SystemExit("沒有抓到任何產品，請檢查 brands.json")

if __name__ == "__main__":
    main()
