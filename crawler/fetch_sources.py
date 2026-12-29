# -*- coding: utf-8 -*-
"""
下載所有原始數據到 raw/ 資料夾。之後跑 build_data.py 整合。

用法（Anaconda Prompt 或 GitHub Actions）：
    pip install requests
    python crawler/fetch_sources.py            # 全部
    python crawler/fetch_sources.py --only ctb # 只更新城巴

設計原則：
  * 每個來源獨立，一個失敗唔會影響其他。
  * 城巴計劃逐個慢慢攞（每個之間等幾秒），失敗就保留上次成功嘅檔案。
  * 用誠實嘅 User-Agent，唔扮瀏覽器；如果營辦商唔俾攞，就記錄低，唔會硬闖。
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "raw")
UA = os.environ.get("BBI_USER_AGENT",
                    "HK-BBI-Calculator/1.0 (open-source fare calculator; +https://github.com/)")
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept": "application/json, text/plain, */*"})

LOOHP_DATA = "https://raw.githubusercontent.com/LOOHP/HK-KMB-Calculator/data/data/"
CTB_API = "https://www.citybus.com.hk/concessionApi/public/bbi/api/v1/scheme/tc"
WIKI_API = "https://hkbus.fandom.com/api.php"
WIKI_PAGES = ["八達通轉乘優惠列表/港島", "八達通轉乘優惠列表/九龍", "八達通轉乘優惠列表/新界"]
TD_ROUTE_XML = "https://static.data.gov.hk/td/routes-fares-xml/ROUTE_BUS.xml"
MTR_BUS_FARES_CSV = "https://opendata.mtr.com.hk/data/mtr_bus_fares.csv"
KMB_STOPS_API = "https://search.kmb.hk/KMBWebSite/Function/FunctionRequest.ashx"
CTB_MOBILE_BASE = "https://mobile.citybus.com.hk/nwp3/"


def log(*a):
    print(*a, flush=True)


def get(url, **kw):
    r = S.get(url, timeout=60, **kw)
    r.raise_for_status()
    return r


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def fetch_hkbus():
    for url in ("https://data.hkbus.app/routeFareList.min.json",
                "https://hkbus.github.io/hk-bus-crawling/routeFareList.min.json"):
        try:
            d = get(url).json()
            assert d["routeList"] and d["stopList"]
            save_json(os.path.join(RAW, "routeFareList.min.json"), d)
            log("hkbus: OK", url, len(d["routeList"]), "routes")
            return True
        except Exception as e:
            log("hkbus: FAIL", url, e)
    return False


def fetch_kmb():
    ok = True
    for fb in ("f1", "b1"):
        url = f"https://www.kmb.hk/storage/BBI_route{fb.upper()}.js"
        try:
            d = get(url).json()
            assert isinstance(d, dict) and d
            save_json(os.path.join(RAW, f"kmb_bbi_{fb}.json"), d)
            log("kmb:", fb, "OK", len(d), "routes")
            continue
        except Exception as e:
            log("kmb:", fb, "官方 FAIL", e, "→ 改用 loohpjames 整理版")
        try:
            d = get(LOOHP_DATA + f"bbi_{fb}.json").json()
            save_json(os.path.join(RAW, f"kmb_bbi_{fb}.processed.json"), d)
            # 官方檔失敗就刪走舊官方檔，避免用到過期數據
            p = os.path.join(RAW, f"kmb_bbi_{fb}.json")
            if os.path.exists(p):
                os.remove(p)
            log("kmb:", fb, "fallback OK")
        except Exception as e:
            log("kmb:", fb, "fallback FAIL", e)
            ok = False
    try:
        d = get(LOOHP_DATA + "kmb_gmb_interchange.json").json()
        save_json(os.path.join(RAW, "kmb_gmb_interchange.json"), d)
        log("kmb-gmb: OK")
    except Exception as e:
        log("kmb-gmb: FAIL", e)
    return ok


KEEP_CTB = ["packageDesc", "firstProvider", "firstRoute", "firstBound", "firstDirection",
            "secondProvider", "secondRoute", "secondBound", "secondDirection", "stopName",
            "discount", "discountAmount", "totalFare", "timeLimit", "remark"]


def fetch_ctb(delay=4.0):
    folder = os.path.join(RAW, "ctb")
    os.makedirs(folder, exist_ok=True)
    list_path = os.path.join(folder, "_schemes.json")
    try:
        schemes = get(CTB_API).json()
        assert isinstance(schemes, list) and schemes
        save_json(list_path, schemes)
        log("ctb: 計劃清單 OK", len(schemes))
    except Exception as e:
        log("ctb: 計劃清單 FAIL", e)
        if not os.path.exists(list_path):
            return False
        schemes = json.load(open(list_path, encoding="utf-8"))
        log("ctb: 用返上次清單", len(schemes))
    ids = sorted({str(s["packageId"]) for s in schemes}, key=int)
    ok = fail = 0
    for n, pid in enumerate(ids):
        path = os.path.join(folder, f"{pid}.json")
        try:
            r = get(f"{CTB_API}/{pid}")
            d = r.json()
            assert isinstance(d, list)
            slim = [{k: x.get(k) for k in KEEP_CTB} for x in d]
            for x in slim:
                for k in ("firstProvider", "firstRoute", "secondProvider", "secondRoute"):
                    if isinstance(x.get(k), str):
                        x[k] = x[k].strip()
            save_json(path, slim)
            ok += 1
            log(f"ctb: {pid} OK ({len(slim)})")
        except Exception as e:
            fail += 1
            status = getattr(getattr(e, "response", None), "status_code", "")
            log(f"ctb: {pid} FAIL {status} {e.__class__.__name__}" +
                ("（保留上次檔案）" if os.path.exists(path) else ""))
            if status in (403, 429) and fail >= 3 and ok == 0:
                log("ctb: 連續被拒，今次停止，聽日再試")
                break
        time.sleep(delay)
    # 清走已取消嘅計劃
    for f in os.listdir(folder):
        m = re.match(r"^(\d+)\.json$", f)
        if m and m.group(1) not in ids:
            os.remove(os.path.join(folder, f))
    log(f"ctb: 完成 {ok} 成功 / {fail} 失敗 / {len(ids)} 個計劃")
    return ok > 0


def fetch_wiki():
    """香港巴士大典：只作補充同對照，失敗唔緊要。"""
    folder = os.path.join(RAW, "wiki")
    os.makedirs(folder, exist_ok=True)
    got = 0
    for page in WIKI_PAGES:
        try:
            r = get(WIKI_API, params={"action": "parse", "prop": "wikitext", "formatversion": "2",
                                      "format": "json", "page": page})
            wt = r.json()["parse"]["wikitext"]
            region = page.split("/")[-1]
            with open(os.path.join(folder, f"{region}.wikitext"), "w", encoding="utf-8") as f:
                f.write(wt)
            got += 1
            log("wiki:", page, "OK", len(wt))
        except Exception as e:
            log("wiki:", page, "FAIL", e.__class__.__name__, "（可能被 Cloudflare 擋，可以手動下載，見 README）")
        time.sleep(2)
    return got > 0


def fetch_extra_fares(kmb_delay=0.25, ctb_delay=0.4):
    """補抓 routeFareList.min.json 同運輸署 XML 都缺漏嘅九巴／城巴特別線車費。"""
    hk_path = os.path.join(RAW, "routeFareList.min.json")
    if not os.path.exists(hk_path):
        log("extra_fares: 缺少 routeFareList.min.json，跳過")
        return False
    with open(hk_path, encoding="utf-8") as f:
        hk = json.load(f)

    has_fare_route = set()
    for v in hk["routeList"].values():
        fares = v.get("fares") or []
        if any(str(x).strip() != "" for x in fares if x is not None):
            for c in v.get("co", []):
                has_fare_route.add((c, v["route"]))

    td_routes = set()
    td_co_map = {"KMB": "kmb", "LWB": "kmb", "CTB": "ctb", "NWFB": "ctb"}
    td_path = os.path.join(RAW, "ROUTE_BUS.xml")
    if os.path.exists(td_path):
        try:
            root = ET.parse(td_path).getroot()
            for el in root:
                rt = (el.findtext("ROUTE_NAMEC") or el.findtext("ROUTE_NAMEE") or "").strip()
                co_raw = (el.findtext("COMPANY_CODE") or "").strip()
                if not rt:
                    continue
                for part in co_raw.split("+"):
                    mc = td_co_map.get(part.strip())
                    if mc:
                        td_routes.add((mc, rt))
        except Exception as e:
            log("extra_fares: ROUTE_BUS.xml parse fail", e)

    kmb_targets = set()
    ctb_routes = set()
    for v in hk["routeList"].values():
        fares = v.get("fares") or []
        if any(str(x).strip() != "" for x in fares if x is not None):
            continue
        cos = v.get("co") or []
        rt = v["route"]
        if "kmb" in cos:
            if ("kmb", rt) not in has_fare_route and ("kmb", rt) not in td_routes:
                b = (v.get("bound") or {}).get("kmb", "O")
                if b not in ("O", "I"):
                    b = "O"
                st = int(v.get("serviceType") or 1)
                kmb_targets.add((rt, b, st))
        elif "ctb" in cos:
            if ("ctb", rt) not in has_fare_route and ("ctb", rt) not in td_routes:
                ctb_routes.add(rt)

    cache_path = os.path.join(RAW, "extra_fares.json")
    cache = {"kmb": {}, "ctb": {}}
    if os.path.exists(cache_path):
        try:
            old = json.load(open(cache_path, encoding="utf-8"))
            if isinstance(old, dict):
                cache["kmb"] = old.get("kmb") or {}
                cache["ctb"] = old.get("ctb") or {}
        except Exception:
            pass

    kmb_ok = kmb_fail = kmb_blocked = 0
    for rt, b, st in sorted(kmb_targets):
        key = f"{rt}|{b}|{st}"
        try:
            r = get(KMB_STOPS_API, params={
                "action": "getstops",
                "route": rt,
                "bound": 1 if b == "O" else 2,
                "serviceType": st,
            })
            d = r.json()
            stops = ((d.get("data") or {}).get("routeStops")) or []
            if stops:
                all_f = []
                for s in stops:
                    af = s.get("AirFare")
                    try:
                        all_f.append(round(float(af), 1) if af not in (None, "") else None)
                    except (TypeError, ValueError):
                        all_f.append(None)
                pos = [x for x in all_f if x is not None and x > 0]
                non_null = [x for x in all_f if x is not None]
                full = pos[0] if pos else (non_null[0] if non_null else None)
                if full is not None:
                    cache["kmb"][key] = {"fares": all_f[:-1], "full": full}
                    kmb_ok += 1
            kmb_blocked = 0
        except Exception as e:
            kmb_fail += 1
            status = getattr(getattr(e, "response", None), "status_code", "")
            if status in (403, 429):
                kmb_blocked += 1
                if kmb_blocked >= 3 and kmb_ok == 0:
                    log("extra_fares: KMB 連續被拒，停止")
                    break
            else:
                kmb_blocked = 0
            log("extra_fares: kmb", key, "FAIL", status, e.__class__.__name__)
        time.sleep(kmb_delay)

    cs = requests.Session()
    cs.headers.update({"User-Agent": UA})
    ctb_ok = ctb_fail = ctb_blocked = 0
    for rt in sorted(ctb_routes):
        try:
            r1 = cs.get(CTB_MOBILE_BASE + "routesearch.php?skey=" + urllib.parse.quote(rt) + "&l=0", timeout=30)
            r1.raise_for_status()
            blocks = re.findall(
                r"showvariance1\('(\d+)'[^)]*\).*?class=\"routenocell\"[^>]*><tr><td><font[^>]*>([^<]+)</font>",
                r1.text, flags=re.S,
            )
            lids = []
            for lid, rtxt in blocks:
                if rtxt.strip().upper() == rt.upper() and lid not in lids:
                    lids.append(lid)
            variants = []
            for lid in lids:
                time.sleep(ctb_delay)
                r2 = cs.get(f"{CTB_MOBILE_BASE}getvariance.php?lid={lid}&l=0&cur=1", timeout=30)
                r2.raise_for_status()
                html2 = r2.text
                direct_rows = re.findall(r'id="slist(\d+)-\d+"\s+title="[^"]*?成人\s*([0-9.]+)', html2)
                if direct_rows:
                    dm = re.search(r"往:\s*([^<]+)", html2)
                    stops_map = {sid: round(float(fv), 1) for sid, fv in direct_rows}
                    variants.append({
                        "dest": dm.group(1).strip() if dm else "",
                        "stops": stops_map,
                        "full": round(float(direct_rows[0][1]), 1),
                    })
                else:
                    infos = list(dict.fromkeys(re.findall(r"showroute1\('([^']+)'", html2)))[:4]
                    for info in infos:
                        time.sleep(ctb_delay)
                        r3 = cs.get(
                            f"{CTB_MOBILE_BASE}getstopinroute.php?l=0&cur=1&info={urllib.parse.quote(info)}",
                            timeout=30,
                        )
                        r3.raise_for_status()
                        html3 = r3.text
                        rows = re.findall(r'id="slist(\d+)-\d+"\s+title="[^"]*?成人\s*([0-9.]+)', html3)
                        if rows:
                            dm = re.search(r"往:\s*([^<]+)", html3)
                            stops_map = {sid: round(float(fv), 1) for sid, fv in rows}
                            variants.append({
                                "dest": dm.group(1).strip() if dm else "",
                                "stops": stops_map,
                                "full": round(float(rows[0][1]), 1),
                            })
            if variants:
                cache["ctb"][rt] = variants
                ctb_ok += 1
            ctb_blocked = 0
        except Exception as e:
            ctb_fail += 1
            status = getattr(getattr(e, "response", None), "status_code", "")
            if status in (403, 429):
                ctb_blocked += 1
                if ctb_blocked >= 3 and ctb_ok == 0:
                    log("extra_fares: CTB 連續被拒，停止")
                    break
            else:
                ctb_blocked = 0
            log("extra_fares: ctb", rt, "FAIL", status, e.__class__.__name__)
        time.sleep(ctb_delay)

    save_json(cache_path, cache)
    log(f"extra_fares: KMB {kmb_ok} 成功/{kmb_fail} 失敗 (共 {len(kmb_targets)})；CTB {ctb_ok} 成功/{ctb_fail} 失敗 (共 {len(ctb_routes)})；快取 {len(cache['kmb'])} KMB / {len(cache['ctb'])} CTB")
    return (kmb_ok + ctb_ok) > 0


def fetch_fares():
    """下載運輸署 ROUTE_BUS.xml 及港鐵巴士車費表作後備車費（失敗唔影響主流程）。"""
    ok = False
    os.makedirs(RAW, exist_ok=True)
    targets = [
        ("ROUTE_BUS.xml", TD_ROUTE_XML, lambda b: b"<ROUTE_ID>" in b),
        ("mtr_bus_fares.csv", MTR_BUS_FARES_CSV, lambda b: b"ROUTE_ID,FARE_OCTO_ADULT" in b),
    ]
    for fname, url, check in targets:
        path = os.path.join(RAW, fname)
        tmp = path + ".tmp"
        try:
            content = get(url).content
            assert check(content)
            with open(tmp, "wb") as f:
                f.write(content)
            os.replace(tmp, path)
            ok = True
            log("fares:", fname, "OK", len(content), "bytes")
        except Exception as e:
            if os.path.exists(tmp):
                os.remove(tmp)
            log("fares:", fname, "FAIL", e)
    try:
        if fetch_extra_fares():
            ok = True
    except Exception as e:
        log("fares: extra_fares FAIL", e)
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["hkbus", "kmb", "ctb", "wiki", "fares"])
    ap.add_argument("--ctb-delay", type=float, default=4.0)
    ap.add_argument("--skip", default=os.environ.get("BBI_SKIP", ""),
                    help="逗號分隔，跳過嘅來源（用返快取），例如 ctb,wiki")
    a = ap.parse_args()
    skip = {s.strip() for s in a.skip.split(",") if s.strip()}
    jobs = {"hkbus": fetch_hkbus, "kmb": fetch_kmb, "ctb": lambda: fetch_ctb(a.ctb_delay),
            "wiki": fetch_wiki, "fares": fetch_fares}
    results = {}
    for name, fn in jobs.items():
        if (a.only and a.only != name) or name in skip:
            continue
        try:
            results[name] = fn()
        except Exception as e:
            log(name, "ERROR", e)
            results[name] = False
    log("結果:", results)
    # hkbus 係必需，冇就唔好繼續
    if results.get("hkbus") is False and not os.path.exists(os.path.join(RAW, "routeFareList.min.json")):
        sys.exit(1)


if __name__ == "__main__":
    main()
