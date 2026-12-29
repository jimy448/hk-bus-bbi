# -*- coding: utf-8 -*-
"""
將各來源嘅原始數據整合成網站用嘅精簡 JSON。

輸入（raw/ 資料夾，由 fetch_sources.py 下載）：
  routeFareList.min.json      全港路線、車站、分段車費（hkbus 開源數據）
  kmb_bbi_f1.json / b1.json   九巴/龍運轉乘（官方原始格式）  或
  kmb_bbi_f1.processed.json   （後備：loohpjames 已處理格式）
  ctb/*.json                  城巴每個轉乘計劃（官方 API 原始格式）
  ctb_bbi_loohp.json          （後備：loohpjames 收錄嘅城巴數據）
  kmb_gmb_interchange.json    九巴 ⇄ 專線小巴轉乘（只有路線對，冇金額）
  mtr_bus_fares.csv           （後備）港鐵巴士車費表
  ROUTE_BUS.xml               （後備）運輸署巴士路線全程車費表

輸出（site/data/）：
  routes.json  路線（含車站次序同分段車費）
  stops.json   車站名同座標
  bbi.json     轉乘優惠：首程路線 → [次程路線, 優惠類型, 金額, 時限, ...]
"""
import csv
import glob
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(ROOT, "raw")
OUT = os.path.join(ROOT, "site", "data")

# 優惠類型代碼（網站 app.js 用同一套）
FREE, MINUS, TOTAL, PAY, REBATE, DIFF = 0, 1, 2, 3, 4, 5

KEEP_CO = {"kmb", "ctb", "nlb", "gmb", "lrtfeeder"}
CO_PRIORITY = ["kmb", "ctb", "nlb", "lrtfeeder", "gmb"]
PROVIDER_MAP = {"KMB": "kmb", "LWB": "kmb", "CTB": "ctb", "NWFB": "ctb", "NLB": "nlb"}
CO_ZH = {"kmb": "九巴", "ctb": "城巴", "nlb": "嶼巴", "gmb": "小巴", "lrtfeeder": "港鐵巴士"}
TD_CO_MAP = {"KMB": "kmb", "LWB": "kmb", "CTB": "ctb", "NWFB": "ctb", "NLB": "nlb"}
SHING_MUN_NAME = "城門隧道轉車站"
DEST_ALIASES = {
    ("kmb", "77", "古洞北"): "祥龍圍邨",
    ("ctb", "930X", "灣仔北"): "銅鑼灣(摩頓台)",
}
DEST_PHRASE_ALIASES = [
    ("東涌新發展碼頭", "東涌碼頭"),
    ("赤柱炮台閘口", "赤柱炮台"),
]


def expand_route_shorthand(rt):
    """拆開城巴 API 嘅斜線路線簡寫，例如 948/A/B/P/X → [948, 948A, ...]。"""
    rt = (rt or "").strip()
    if "/" not in rt:
        return [rt] if rt else []
    parts = [p.strip() for p in rt.split("/") if p.strip()]
    if not parts:
        return []
    m = re.match(r"^([A-Z]*\d+)", parts[0])
    base = m.group(1) if m else parts[0]
    out = [parts[0]]
    for p in parts[1:]:
        if re.fullmatch(r"[A-Z]+", p):
            out.append(base + p)
        else:
            out.append(p)
    return out


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def norm(s):
    """統一地名同標點寫法方便配對方向。"""
    if not s:
        return ""
    s = (s.replace("（", "(").replace("）", ")")
          .replace("／", "/")
          .replace("‧", "·").replace("•", "·")
          .replace("－", "-").replace("–", "-").replace("—", "-")
          .replace(" ", "").replace("　", ""))
    return s.strip()


def strip_brackets(s):
    return re.sub(r"\(.*?\)", "", s)


def backfill_fares(fares):
    """先向後（用前一站）再向前（用後一站）補齊部分缺漏嘅分段車費。"""
    if not fares or not any(x is not None for x in fares):
        return fares
    for k in range(1, len(fares)):
        if fares[k] is None and fares[k - 1] is not None:
            fares[k] = fares[k - 1]
    for k in range(len(fares) - 2, -1, -1):
        if fares[k] is None and fares[k + 1] is not None:
            fares[k] = fares[k + 1]
    return fares


def load_mtr_bus_fares():
    p = os.path.join(RAW, "mtr_bus_fares.csv")
    if not os.path.exists(p):
        return {}
    out = {}
    with open(p, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rt = (row.get("ROUTE_ID") or "").strip().upper()
            fare = (row.get("FARE_OCTO_ADULT") or "").strip()
            if not rt or not fare:
                continue
            try:
                out.setdefault(rt, round(float(fare), 1))
            except ValueError:
                pass
    return out


def load_td_fares():
    p = os.path.join(RAW, "ROUTE_BUS.xml")
    if not os.path.exists(p):
        return {}
    out = {}
    try:
        root = ET.parse(p).getroot()
    except Exception as e:
        print("TD ROUTE_BUS.xml parse fail:", e)
        return {}
    for el in root:
        rt = (el.findtext("ROUTE_NAMEC") or el.findtext("ROUTE_NAMEE") or "").strip()
        co_raw = (el.findtext("COMPANY_CODE") or "").strip()
        fare = (el.findtext("FULL_FARE") or "").strip()
        if not rt or not fare:
            continue
        try:
            fv = round(float(fare), 1)
        except ValueError:
            continue
        orig = (el.findtext("LOC_START_NAMEC") or "").strip()
        dest = (el.findtext("LOC_END_NAMEC") or "").strip()
        for part in co_raw.split("+"):
            mc = TD_CO_MAP.get(part.strip())
            if mc:
                out.setdefault((mc, rt), []).append((orig, dest, fv))
    return out


def load_extra_fares():
    p = os.path.join(RAW, "extra_fares.json")
    if not os.path.exists(p):
        return {"kmb": {}, "ctb": {}}
    try:
        d = load(p)
        return d if isinstance(d, dict) else {"kmb": {}, "ctb": {}}
    except Exception as e:
        print("extra_fares.json parse fail:", e)
        return {"kmb": {}, "ctb": {}}


# ---------------------------------------------------------------- routes
class RouteIndex:
    def __init__(self, hk):
        self.stop_ids = {}      # hkbus stop id -> our index
        self.stops = []         # [zh, en, lat, lng]
        self.routes = []        # 精簡路線
        self.by_co_route = {}   # (co, route) -> [route idx]
        stop_list = hk["stopList"]

        def stop_idx(sid):
            if sid not in self.stop_ids:
                s = stop_list.get(sid)
                if s is None:
                    return -1
                self.stop_ids[sid] = len(self.stops)
                self.stops.append([s["name"]["zh"], s["name"]["en"],
                                   round(s["location"]["lat"], 5), round(s["location"]["lng"], 5)])
            return self.stop_ids[sid]

        items = sorted(hk["routeList"].values(),
                       key=lambda v: (route_sort_key(v["route"]), str(v["serviceType"])))
        for v in items:
            cos = [c for c in v["co"] if c in KEEP_CO]
            if not cos:
                continue
            main = next(c for c in CO_PRIORITY if c in v["stops"] and c in cos)
            stops = [stop_idx(s) for s in v["stops"][main]]
            if any(s < 0 for s in stops) or len(stops) < 2:
                continue
            fares = []
            for x in (v.get("fares") or []):
                try:
                    fares.append(round(float(x), 1))
                except (TypeError, ValueError):
                    fares.append(None)
            idx = len(self.routes)
            self.routes.append({
                "r": v["route"], "co": cos, "st": int(v["serviceType"]),
                "o": v["orig"]["zh"], "d": v["dest"]["zh"],
                "oe": v["orig"]["en"], "de": v["dest"]["en"],
                "s": stops, "raw_s": v["stops"][main], "f": fares,
                "gmbId": v.get("gtfsId") if "gmb" in cos else None,
                "bound": v["bound"],
            })
            for c in cos:
                self.by_co_route.setdefault((c, v["route"]), []).append(idx)
        self.fill_missing_fares()
        self.find_twins()

    def is_circular(self, i):
        r = self.routes[i]
        return ("循環線" in r["d"]
                or haversine(self.stops[r["s"][0]], self.stops[r["s"][-1]]) < 500
                or "OI" in r["bound"].values()
                or "IO" in r["bound"].values())

    def monotone_overlap(self, shorter_idx, longer_idx, max_dist=200):
        """檢查較短路線嘅中途站喺較長路線入面有幾多比例按順序出現（喺 200 米內）。"""
        a_stops = self.routes[shorter_idx]["s"][1:-1]
        b_stops = self.routes[longer_idx]["s"]
        if not a_stops:
            return 0.0
        pos = 0
        hits = 0
        for sa in a_stops:
            pa = self.stops[sa]
            found = -1
            for k in range(pos, len(b_stops)):
                if haversine(pa, self.stops[b_stops[k]]) <= max_dist:
                    found = k
                    break
            if found >= 0:
                hits += 1
                pos = found
        return hits / len(a_stops)

    def find_twins(self):
        """同一條線、起終點同中途站都一致嘅重複版本，先共用轉乘優惠。"""
        self.twins = {}
        seen_pairs = set()
        for lst in self.by_co_route.values():
            for p_i in range(len(lst)):
                i = lst[p_i]
                ri = self.routes[i]
                for p_j in range(p_i + 1, len(lst)):
                    j = lst[p_j]
                    if (i, j) in seen_pairs:
                        continue
                    seen_pairs.add((i, j))
                    rj = self.routes[j]
                    if haversine(self.stops[ri["s"][0]], self.stops[rj["s"][0]]) >= 400:
                        continue
                    if haversine(self.stops[ri["s"][-1]], self.stops[rj["s"][-1]]) >= 400:
                        continue
                    mid_i = self.stops[ri["s"][len(ri["s"]) // 2]]
                    mid_j = self.stops[rj["s"][len(rj["s"]) // 2]]
                    if haversine(mid_i, mid_j) >= 1500:
                        continue
                    oi, di = norm(ri["o"]), norm(ri["d"])
                    oj, dj = norm(rj["o"]), norm(rj["d"])
                    # 排除明顯相反方向（起點同對方終點互相配中，而本身起終點唔同）
                    if (self.name_score(oi, di) < 2 and self.name_score(oj, dj) < 2
                            and self.name_score(oi, dj) >= 2 and self.name_score(di, oj) >= 2):
                        continue
                    # 目的地互換兼容檢查：或者較短一方嘅中途站有 ≥50% 按順序對齊較長一方
                    if self.name_score(di, dj) < 2:
                        sh, lg = (i, j) if len(ri["s"]) <= len(rj["s"]) else (j, i)
                        if self.monotone_overlap(sh, lg, 200) < 0.5:
                            continue
                    self.twins.setdefault(i, set()).add(j)
                    self.twins.setdefault(j, set()).add(i)
        print("重複版本組合:", sum(len(v) for v in self.twins.values()) // 2)

    def expand(self, lst):
        out = set(lst)
        for i in lst:
            out |= self.twins.get(i, set())
        return sorted(out)

    def fill_missing_fares(self):
        """補齊缺少或部分缺漏嘅車費：同線借用 → 循環/均一價借用 → 港鐵 CSV → 運輸署 XML。"""
        pass1 = pass2 = pass3 = pass4 = partial_fixed = 0
        # 先補齊原本部分站為 None 嘅路線
        for r in self.routes:
            if r["f"] and any(x is None for x in r["f"]) and any(x is not None for x in r["f"]):
                backfill_fares(r["f"])
                partial_fixed += 1

        # Pass 1: 按車站位置向同線同方向或循環線版本借分段車費
        for lst in self.by_co_route.values():
            for i in lst:
                r = self.routes[i]
                if r["f"] and any(x is not None for x in r["f"]):
                    continue
                best, best_hits = None, 0
                for j in lst:
                    s = self.routes[j]
                    if j == i or not s["f"] or not any(x is not None for x in s["f"]) or s["r"] != r["r"]:
                        continue
                    same_end = haversine(self.stops[r["s"][-1]], self.stops[s["s"][-1]]) <= 1500
                    if not same_end and not self.is_circular(j):
                        continue
                    s_len = min(len(s["s"]) - 1, len(s["f"]))
                    if s_len <= 0:
                        continue
                    hits = sum(1 for a in r["s"][:-1]
                               if min(haversine(self.stops[a], self.stops[b]) for b in s["s"][:s_len]) < 150)
                    if hits > best_hits:
                        best, best_hits = j, hits
                if best is None or best_hits < max(2, (len(r["s"]) - 1) * 0.5):
                    continue
                s = self.routes[best]
                s_len = min(len(s["s"]) - 1, len(s["f"]))
                fares = []
                for a in r["s"][:-1]:
                    k = min(range(s_len), key=lambda k: haversine(self.stops[a], self.stops[s["s"][k]]))
                    d = haversine(self.stops[a], self.stops[s["s"][k]])
                    fares.append(s["f"][k] if d < 150 else None)
                backfill_fares(fares)
                if any(x is not None for x in fares):
                    r["f"] = fares
                    r["fare_from"] = best
                    pass1 += 1

        # Pass 2: 同線另一方向屬均一收費 → 沿用該均一價
        for lst in self.by_co_route.values():
            for i in lst:
                r = self.routes[i]
                if r["f"] and any(x is not None for x in r["f"]):
                    continue
                flat_vals = set()
                for j in lst:
                    s = self.routes[j]
                    if j == i or not s["f"] or s["r"] != r["r"]:
                        continue
                    vals = {x for x in s["f"] if x is not None}
                    if len(vals) == 1:
                        flat_vals |= vals
                if len(flat_vals) == 1:
                    fv = next(iter(flat_vals))
                    r["f"] = [fv] * (len(r["s"]) - 1)
                    r["fare_from"] = "flat"
                    pass2 += 1

        # Pass 3: 港鐵巴士官方 CSV
        mtr_fares = load_mtr_bus_fares()
        if mtr_fares:
            for r in self.routes:
                if (r["f"] and any(x is not None for x in r["f"])) or "lrtfeeder" not in r["co"]:
                    continue
                rt = r["r"].upper()
                fv = mtr_fares.get(rt)
                if fv is None and rt == "K66A":
                    fv = mtr_fares.get("K66")
                if fv is not None:
                    r["f"] = [fv] * (len(r["s"]) - 1)
                    r["fare_from"] = "mtr_csv"
                    pass3 += 1

        # Pass 4: 運輸署 ROUTE_BUS.xml 全程車費
        td_fares = load_td_fares()
        if td_fares:
            for r in self.routes:
                if r["f"] and any(x is not None for x in r["f"]):
                    continue
                entries = []
                for c in r["co"]:
                    entries.extend(td_fares.get((c, r["r"]), []))
                if not entries:
                    continue
                distinct = {e[2] for e in entries}
                fv = None
                if len(distinct) == 1:
                    fv = next(iter(distinct))
                else:
                    ro, rd = norm(r["o"]), norm(r["d"])
                    best_sc, best_fvs = 0, set()
                    for orig, dest, cand_fv in entries:
                        no, nd = norm(orig), norm(dest)
                        sc = max(
                            self.name_score(ro, no) + self.name_score(rd, nd),
                            self.name_score(ro, nd) + self.name_score(rd, no),
                        )
                        if sc > best_sc:
                            best_sc, best_fvs = sc, {cand_fv}
                        elif sc == best_sc and sc > 0:
                            best_fvs.add(cand_fv)
                    if len(best_fvs) == 1 and best_sc >= 4:
                        fv = next(iter(best_fvs))
                if fv is not None:
                    r["f"] = [fv] * (len(r["s"]) - 1)
                    # 城門隧道往荃灣方向：73X/73D 補回後備全程價時，上車站（最後一個城門隧道站）改為免費
                    if "kmb" in r["co"] and r["r"] in ("73X", "73D"):
                        sm_idxs = [k for k, sid in enumerate(r["s"][:-1])
                                   if self.stops[sid][0] == SHING_MUN_NAME and self.stops[sid][2] < 22.3816]
                        if sm_idxs:
                            r["f"][sm_idxs[-1]] = 0.0
                    r["fare_from"] = "td_xml"
                    pass4 += 1

        # Pass 5: 由九巴／城巴官網單線資料補齊缺車費特別線（raw/extra_fares.json）
        extra = load_extra_fares()
        pass5 = 0
        if extra.get("kmb") or extra.get("ctb"):
            for r in self.routes:
                if r["f"] and any(x is not None for x in r["f"]):
                    continue
                if "kmb" in r["co"]:
                    b = r["bound"].get("kmb", "O")
                    ent = extra.get("kmb", {}).get(f"{r['r']}|{b}|{r['st']}")
                    if ent:
                        ef = ent.get("fares") or []
                        if len(ef) == len(r["s"]) - 1 and any(x is not None for x in ef):
                            r["f"] = backfill_fares([round(float(x), 1) if x is not None else None for x in ef])
                        elif ent.get("full") is not None:
                            r["f"] = [round(float(ent["full"]), 1)] * (len(r["s"]) - 1)
                        if r["f"] and any(x is not None for x in r["f"]):
                            r["fare_from"] = "kmb_api"
                            pass5 += 1
                            continue
                if "ctb" in r["co"]:
                    variants = extra.get("ctb", {}).get(r["r"]) or []
                    if variants:
                        rd = norm(r["d"])
                        best_var, best_key = None, (0, 0)
                        for v in variants:
                            smap = v.get("stops") or {}
                            hits = sum(1 for sid in r["raw_s"][:-1] if sid in smap)
                            sc = self.name_score(rd, norm(v.get("dest", "")))
                            key = (hits, sc)
                            if key > best_key:
                                best_var, best_key = v, key
                        if best_var and best_key[0] > 0:
                            fares = [best_var["stops"].get(sid) for sid in r["raw_s"][:-1]]
                            backfill_fares(fares)
                            if any(x is not None for x in fares):
                                r["f"] = fares
                                r["fare_from"] = "ctb_api"
                                pass5 += 1
                                continue
                        fulls = {round(float(v["full"]), 1) for v in variants if v.get("full") is not None}
                        fv = None
                        if len(fulls) == 1:
                            fv = next(iter(fulls))
                        else:
                            matched = [round(float(v["full"]), 1) for v in variants
                                       if v.get("full") is not None and self.name_score(rd, norm(v.get("dest", ""))) >= 2]
                            if len(set(matched)) == 1:
                                fv = matched[0]
                        if fv is not None:
                            r["f"] = [fv] * (len(r["s"]) - 1)
                            r["fare_from"] = "ctb_api"
                            pass5 += 1

        # 修正個別特別班（如 49X 碩門邨班次）於城門隧道轉車站沿用全程價、未同步正班分段/免費收費嘅問題
        sm_ref = {}
        for r in self.routes:
            if "kmb" not in r["co"] or r["st"] != 1 or not r["f"] or r["f"][0] is None:
                continue
            sm_idxs = [k for k, sid in enumerate(r["s"][:-1]) if self.stops[sid][0] == SHING_MUN_NAME]
            if not sm_idxs:
                continue
            last_k = sm_idxs[-1]
            if last_k < len(r["f"]) and r["f"][last_k] is not None and r["f"][last_k] < r["f"][0]:
                key = (r["r"], self.stops[r["s"][last_k]][2] < 22.3816)
                sm_ref[key] = min(sm_ref.get(key, r["f"][last_k]), r["f"][last_k])
        for r in self.routes:
            if "kmb" not in r["co"] or r["st"] == 1 or not r["f"] or r["f"][0] is None:
                continue
            sm_idxs = [k for k, sid in enumerate(r["s"][:-1]) if self.stops[sid][0] == SHING_MUN_NAME]
            if not sm_idxs:
                continue
            last_k = sm_idxs[-1]
            key = (r["r"], self.stops[r["s"][last_k]][2] < 22.3816)
            if key in sm_ref and last_k < len(r["f"]) and r["f"][last_k] == r["f"][0]:
                for k in (sm_idxs if sm_ref[key] == 0.0 else [last_k]):
                    if k < len(r["f"]):
                        r["f"][k] = sm_ref[key]

        still_missing = sum(1 for r in self.routes if not r["f"] or all(x is None for x in r["f"]))
        print(f"補齊車費: 部分缺漏={partial_fixed} 同線借用={pass1} 均一借用={pass2} 港鐵CSV={pass3} 運輸署XML={pass4} 官網補價={pass5} 仍缺={still_missing}")

    def resolve(self, co, route, dest, bound=None):
        """搵 (公司, 路線, 目的地) 對應嘅路線變體。回傳 route idx list。"""
        cands = self.by_co_route.get((co, route), [])
        if not cands:
            return []
        nd = norm(dest)
        if (co, route, nd) in DEST_ALIASES:
            dest = DEST_ALIASES[(co, route, nd)]
            nd = norm(dest)
        for old, new in DEST_PHRASE_ALIASES:
            if old in nd:
                dest = dest.replace(old, new)
                nd = norm(dest)
        best, best_score = [], 0
        for i in cands:
            r = self.routes[i]
            rd = norm(r["d"])
            sc = self.name_score(nd, rd)
            if sc < 4 and "(循環線)" in rd:
                stripped = rd.replace("(循環線)", "")
                if stripped and nd == stripped:
                    sc = 3.5
            if sc > best_score:
                best, best_score = [i], sc
            elif sc == best_score and sc > 0:
                best.append(i)
        if best_score == 0:
            circ = [i for i in cands if self.is_circular(i)]
            if circ and len(circ) == len(cands):
                same_loop = (len(circ) == 1 or all(
                    haversine(self.stops[self.routes[circ[0]]["s"][0]], self.stops[self.routes[i]["s"][0]]) < 500
                    and haversine(self.stops[self.routes[circ[0]]["s"][-1]], self.stops[self.routes[i]["s"][-1]]) < 500
                    for i in circ[1:]
                ))
                if same_loop:
                    return circ
            if circ:
                cb, c_sc = [], 0
                for i in circ:
                    sc = self.name_score(nd, norm(self.routes[i]["o"]))
                    if sc > c_sc:
                        cb, c_sc = [i], sc
                    elif sc == c_sc and sc > 0:
                        cb.append(i)
                if cb:
                    return cb
            best = self.opposite_of_origin(cands, nd) or self.nearest_terminus(cands, dest)
        return best

    def opposite_of_origin(self, cands, nd):
        """地名同某方向嘅『起點』一樣 → 應該係相反方向。"""
        from_here = [i for i in cands if self.name_score(nd, norm(self.routes[i]["o"])) >= 2]
        if not from_here:
            return []
        origin_names = {norm(self.routes[i]["o"]) for i in from_here}
        other = [i for i in cands if i not in from_here
                 and max(self.name_score(norm(self.routes[i]["o"]), o) for o in origin_names) < 2]
        return other

    def place_stops(self, name):
        """搵名入面包含呢個地名嘅車站（用嚟估地名位置）。"""
        if not hasattr(self, "_place_cache"):
            self._place_cache = {}
        if name in self._place_cache:
            return self._place_cache[name]
        n = norm(name)
        parts = [n, strip_brackets(n)] + re.findall(r"\((.*?)\)", n)
        toks = []
        for p in parts:
            p = re.sub(r"(總站|巴士站|站)$", "", p)
            if len(p) >= 2 and p not in toks:
                toks.append(p)
        found = []
        for t in toks:  # 由最完整嘅名開始搵，搵到就停
            found = [i for i, s in enumerate(self.stops) if t in norm(s[0])]
            if found:
                break
        self._place_cache[name] = found[:300]
        return self._place_cache[name]

    def nearest_terminus(self, cands, dest):
        """邊個方向嘅總站最接近呢個地名，就係嗰個方向。"""
        places = self.place_stops(dest)
        if not places:
            return []

        def d_to_place(i):
            last = self.stops[self.routes[i]["s"][-1]]
            return min(haversine(last, self.stops[p]) for p in places)
        dists = {i: d_to_place(i) for i in cands}
        best_d = min(dists.values())
        if best_d > 3500:
            return []
        chosen = [i for i, d in dists.items() if d <= best_d + 500]
        others = [d for i, d in dists.items() if i not in chosen]
        if best_d > 2500:
            if not others or min(others) < 4 * best_d + 1000:
                return []
        elif others and min(others) < 2 * best_d + 300:
            return []  # 兩個方向都差唔多近，唔估
        return chosen

    @staticmethod
    def name_score(nd, rd):
        if not nd or not rd:
            return 0
        if rd == nd:
            return 4
        nb_nd, nb_rd = nd.replace("(", "").replace(")", ""), rd.replace("(", "").replace(")", "")
        if nb_nd and nb_nd == nb_rd:
            return 3.5
        s_nd, s_rd = strip_brackets(nd), strip_brackets(rd)
        if s_rd and s_rd == s_nd:
            return 3
        if nd in rd or rd in nd or (nb_nd and nb_rd and (nb_nd in nb_rd or nb_rd in nb_nd)):
            return 2
        if (len(s_nd) >= 2 and s_nd in s_rd) or (len(s_rd) >= 2 and s_rd in s_nd):
            return 2
        if "/" in s_nd or "/" in s_rd:
            ntoks = {t for t in s_nd.split("/") if len(t) >= 2}
            rtoks = {t for t in s_rd.split("/") if len(t) >= 2}
            if ntoks & rtoks:
                return 2
        p_nd = re.sub(r"[-,，、·]", "", s_nd)
        p_rd = re.sub(r"[-,，、·]", "", s_rd)
        if (len(p_nd) >= 2 and p_nd in p_rd) or (len(p_rd) >= 2 and p_rd in p_nd):
            return 2
        if "," in s_rd or "，" in s_rd:
            rd_head = re.split(r"[,，]", s_rd)[0]
            if len(rd_head) >= 3 and rd_head in s_nd:
                return 2
        return 0


def haversine(a, b):
    """a、b = [名, 英文名, lat, lng]，回傳米。"""
    dy = (a[2] - b[2]) * 111320
    dx = (a[3] - b[3]) * 111320 * math.cos(math.radians(a[2]))
    return math.hypot(dx, dy)


def route_sort_key(r):
    m = re.match(r"([A-Z]*)(\d*)(.*)", r)
    p, n, s = m.groups()
    return (p, int(n) if n else 0, s)


# ---------------------------------------------------------------- KMB
KMB_VALIDITY = {"^": 30, "#": 60, "*": 90, "@": 120, "": 150}


def parse_kmb_discount(raw):
    raw = raw.strip()
    if "免費" in raw:
        return FREE, 0.0
    for pat, t in (("減 \\$([0-9.]+)", MINUS), ("兩程合共 \\$([0-9.]+)", TOTAL),
                   ("付 \\$([0-9.]+)", PAY), ("回贈 \\$([0-9.]+)", REBATE)):
        m = re.match(pat, raw)
        if m:
            return t, float(m.group(1))
    return None, None


def kmb_records():
    """回傳統一格式記錄 list。優先用官方原始檔，冇就用 loohpjames 處理過嘅。"""
    out = []
    for fb in ("f1", "b1"):
        raw_path = os.path.join(RAW, f"kmb_bbi_{fb}.json")
        proc_path = os.path.join(RAW, f"kmb_bbi_{fb}.processed.json")
        if os.path.exists(raw_path):
            data = load(raw_path)
            for route, rd in data.items():
                direction = rd["bus_arr"][0]["dest"]
                for x in rd["Records"]:
                    t, amt = parse_kmb_discount(x["discount_max"])
                    if t is None:
                        continue
                    out.append(dict(a=("kmb", route, direction), b=x["sec_routeno"], bd=x["sec_dest"],
                                    t=t, amt=amt, lim=KMB_VALIDITY.get(x["validity"], 150),
                                    maxc=int(x["success_cnt"] or 1), at=x["xchange"], sch="九巴/龍運轉乘計劃",
                                    rm=(x.get("spec_remark_chi") or "").strip(), src="kmb"))
        elif os.path.exists(proc_path):
            data = load(proc_path)
            for route, lst in data.items():
                for x in lst:
                    t, amt = parse_kmb_discount(x["discount_raw"])
                    if t is None:
                        continue
                    out.append(dict(a=("kmb", route, x["bbi_direction"]), b=x["bbi_route_number"],
                                    bd=x["destination"], t=t, amt=amt, lim=x["time_limit"] or 150,
                                    maxc=x["max_change"], at=x["recommended_bbi"], sch="九巴/龍運轉乘計劃",
                                    rm=(x.get("spec_remark_chi") or "").strip(), src="kmb"))
    # 次程公司：九巴網站用「(城巴)」等後綴標示其他公司
    for r in out:
        b = r["b"]
        m = re.match(r"^(.*?)\s*\((.*?)\)$", b)
        if m:
            name, co = m.group(1).strip(), m.group(2).strip()
            r["b"] = ("ctb" if co == "城巴" else "nlb" if co in ("嶼巴", "新大嶼山") else "other:" + co, name, r["bd"])
        else:
            r["b"] = ("kmb", b.strip(), r["bd"])
    return out


# ---------------------------------------------------------------- CTB
def ctb_records():
    files = sorted(p for p in glob.glob(os.path.join(RAW, "ctb", "*.json"))
                   if not os.path.basename(p).startswith("_"))
    rows = []
    if files:
        for p in files:
            d = load(p)
            if isinstance(d, list):
                rows.extend(d)
    else:
        p = os.path.join(RAW, "ctb_bbi_loohp.json")
        if os.path.exists(p):
            rows = load(p)
    out = []
    for x in rows:
        code = x.get("discount", "").strip()
        amt_adult = (x.get("discountAmount") or {}).get("adult")
        total_adult = (x.get("totalFare") or {}).get("adult")
        if code == "L2":
            t, amt = FREE, 0.0
        elif code in ("FR", "FF"):
            if amt_adult is None:
                continue
            t, amt = MINUS, float(amt_adult)
        elif code == "TF":
            if total_adult is None:
                continue
            t, amt = TOTAL, float(total_adult)
        elif code == "L1":
            t, amt = DIFF, 0.0
        else:
            continue
        a_co = PROVIDER_MAP.get(x["firstProvider"].strip(), "other:" + x["firstProvider"].strip())
        b_co = PROVIDER_MAP.get(x["secondProvider"].strip(), "other:" + x["secondProvider"].strip())
        for ar in expand_route_shorthand(x["firstRoute"]):
            for br in expand_route_shorthand(x["secondRoute"]):
                out.append(dict(a=(a_co, ar, x["firstDirection"]),
                                b=(b_co, br, x["secondDirection"]),
                                t=t, amt=amt, lim=int(x.get("timeLimit") or 150), maxc=1,
                                at=x.get("stopName") or "", sch=x.get("packageDesc") or "城巴轉乘計劃",
                                rm=(x.get("remark") or "").strip(), src="ctb"))
    return out


# ---------------------------------------------------------------- GMB
def gmb_pairs(idx):
    """九巴 ⇄ 小巴：只知道有優惠，金額要睇小巴營辦商公佈。"""
    p = os.path.join(RAW, "kmb_gmb_interchange.json")
    if not os.path.exists(p):
        return []
    d = load(p)
    gmb_by_id = {}
    for i, r in enumerate(idx.routes):
        if r["gmbId"]:
            gmb_by_id.setdefault(str(r["gmbId"]), []).append(i)
    pairs = []
    for key, lst in d.get("gmb", {}).items():
        gid, bound = key.rsplit("_", 1)
        g_routes = [i for i in gmb_by_id.get(gid, []) if idx.routes[i]["bound"].get("gmb") == bound]
        for k in lst:
            for kr in idx.by_co_route.get(("kmb", k["route"]), []):
                if idx.routes[kr]["bound"].get("kmb") != k["bound"]:
                    continue
                for g in g_routes:
                    pairs.append((g, kr))
                    pairs.append((kr, g))
    return pairs


# ---------------------------------------------------------------- 人手規則
TYPE_CODE = {"free": FREE, "minus": MINUS, "total": TOTAL, "pay": PAY, "rebate": REBATE, "diff": DIFF}


def is_hki(stop):
    """粗略判斷車站喺咪港島（唔包離島）。"""
    lat, lng = stop[2], stop[3]
    return 22.19 < lat < 22.2925 and 114.12 < lng < 114.26


def is_taipo(stop):
    """粗略判斷車站喺咪大埔區。"""
    lat, lng = stop[2], stop[3]
    return 22.41 < lat < 22.50 and 114.13 < lng < 114.27


def manual_records(idx):
    p = os.path.join(ROOT, "crawler", "manual_rules.json")
    if not os.path.exists(p):
        return [], [], []
    m = load(p)
    out = []
    # 車站通用規則：途經同一個車站（同一方向 = 同一個站位）嘅路線之間互轉
    for rule in m.get("station_rules", []):
        names = set(rule["stop_names"])
        stop_ids = {i for i, s in enumerate(idx.stops) if s[0] in names}
        inc = re.compile(rule["include_route_regex"]) if rule.get("include_route_regex") else None
        exc = re.compile(rule["exclude_route_regex"]) if rule.get("exclude_route_regex") else None
        by_stop = {}
        for ri, r in enumerate(idx.routes):
            if not set(r["co"]) & set(rule["co"]):
                continue
            if inc and not inc.search(r["r"]):
                continue
            if exc and exc.search(r["r"]):
                continue
            for s in r["s"][:-1]:
                if s in stop_ids:
                    by_stop.setdefault(s, []).append(ri)
        for s, lst in by_stop.items():
            for a in lst:
                for b in lst:
                    ra, rb = idx.routes[a], idx.routes[b]
                    if ra["r"] == rb["r"]:
                        continue
                    lim = rule["limit"]
                    for pat, v in (rule.get("limit_if_route_regex") or {}).items():
                        if re.search(pat, ra["r"]) or re.search(pat, rb["r"]):
                            lim = v
                    out.append(dict(A=[a], B=[b], t=TYPE_CODE[rule["type"]], amt=float(rule.get("amount", 0)),
                                    lim=lim, maxc=1, at=idx.stops[s][0], sch=rule["name"],
                                    rm=rule.get("remark", ""), src="manual"))

    # 城門隧道轉車站同方向轉乘
    sm = m.get("shing_mun_interchange")
    if sm:
        sm_name = sm["stop_name"]
        sm_cos = set(sm["co"])
        exc = re.compile(sm["exclude_route_regex"]) if sm.get("exclude_route_regex") else None
        split_lat = float(sm.get("split_lat", 22.3816))
        west, east = [], []
        for ri, r in enumerate(idx.routes):
            if not (set(r["co"]) & sm_cos):
                continue
            if exc and exc.search(r["r"]):
                continue
            sm_idxs = [k for k, sid in enumerate(r["s"]) if idx.stops[sid][0] == sm_name]
            if not sm_idxs:
                continue
            # 用最後一個城門隧道站（上車站位）判斷方向同轉車車費
            last_k = sm_idxs[-1]
            lat = idx.stops[r["s"][last_k]][2]
            entry = (ri, sm_idxs[0], last_k)
            if lat < split_lat:
                west.append(entry)
            else:
                east.append(entry)
        sm_count = 0
        for group in (west, east):
            for a, a_first, _ in group:
                if a_first <= 0:
                    continue
                ra = idx.routes[a]
                for b, _, b_last in group:
                    rb = idx.routes[b]
                    if ra["r"] == rb["r"] or b_last >= len(rb["s"]) - 1:
                        continue
                    f_sm = rb["f"][b_last] if b_last < len(rb["f"]) else None
                    if f_sm is None:
                        continue
                    if f_sm == 0.0:
                        t, amt = FREE, 0.0
                    else:
                        t, amt = PAY, float(f_sm)
                    out.append(dict(A=[a], B=[b], t=t, amt=amt, lim=0, maxc=1,
                                    at=sm_name, sch=sm["name"], rm=sm.get("remark", ""), src="manual"))
                    sm_count += 1
        print("城門隧道轉車站組合:", sm_count)

    # 港鐵巴士（新界西北）免費互轉
    mb = m.get("mtr_bus_interchange")
    if mb:
        inc = re.compile(mb["include_route_regex"]) if mb.get("include_route_regex") else None
        exc = re.compile(mb["exclude_route_regex"]) if mb.get("exclude_route_regex") else None
        max_walk = float(mb.get("max_walk_m", 500))
        mb_routes = []
        for ri, r in enumerate(idx.routes):
            if mb["co"] not in r["co"]:
                continue
            if inc and not inc.search(r["r"]):
                continue
            if exc and exc.search(r["r"]):
                continue
            mb_routes.append(ri)
        alight_pts = {ri: [idx.stops[s] for s in idx.routes[ri]["s"][1:]] for ri in mb_routes}
        board_pts = {ri: [idx.stops[s] for s in idx.routes[ri]["s"][:-1]] for ri in mb_routes}
        mb_count = 0
        for a in mb_routes:
            ra = idx.routes[a]
            pts_a = alight_pts[a]
            for b in mb_routes:
                rb = idx.routes[b]
                if ra["r"] == rb["r"]:
                    continue
                pts_b = board_pts[b]
                connected = False
                for pa in pts_a:
                    la, lna = pa[2], pa[3]
                    for pb in pts_b:
                        if abs(la - pb[2]) > 0.005 or abs(lna - pb[3]) > 0.005:
                            continue
                        if haversine(pa, pb) <= max_walk:
                            connected = True
                            break
                    if connected:
                        break
                if connected:
                    out.append(dict(A=[a], B=[b], t=FREE, amt=0.0, lim=int(mb.get("limit", 60)), maxc=1,
                                    at=mb.get("at", "任何可接駁之港鐵巴士站"), sch=mb["name"],
                                    rm=mb.get("remark", ""), src="manual"))
                    mb_count += 1
        print("港鐵巴士免費互轉組合:", mb_count)

    # 路線清單規則（進智小巴、嶼巴 NLB 等）
    for rule in m.get("list_rules", []):
        def pick(side):
            orig_re = re.compile(side["orig_regex"]) if side.get("orig_regex") else None
            dest_re = re.compile(side["dest_regex"]) if side.get("dest_regex") else None
            exc_dest_re = re.compile(side["exclude_dest_regex"]) if side.get("exclude_dest_regex") else None
            res = []
            for rt in side["routes"]:
                for ri in idx.by_co_route.get((side["co"], rt), []):
                    r = idx.routes[ri]
                    first, last = idx.stops[r["s"][0]], idx.stops[r["s"][-1]]
                    if side.get("region") == "HKI" and not is_hki(first):
                        continue
                    if side.get("region") == "TAIPO" and not (is_taipo(first) or is_taipo(last)):
                        continue
                    if side.get("to_region") == "HKI" and not is_hki(last):
                        continue
                    if side.get("to_region") == "KLN_NT" and is_hki(last):
                        continue
                    if orig_re and not orig_re.search(r["o"]):
                        continue
                    if dest_re and not dest_re.search(r["d"]):
                        continue
                    if exc_dest_re and exc_dest_re.search(r["d"]):
                        continue
                    res.append(ri)
            return res
        A, B = pick(rule["from"]), pick(rule["to"])
        if A and B:
            out.append(dict(A=A, B=B, t=TYPE_CODE[rule["type"]], amt=float(rule.get("amount", 0)),
                            lim=rule["limit"], maxc=1, at=rule.get("at", "任何能接駁第二程路線的車站"),
                            sch=rule["name"], rm=rule.get("remark", ""), src="manual"))
    return out, m.get("info_schemes", []), m.get("general_notes", [])


def joint_note(idx, a, b, src, a_co, b_co):
    if src not in ("kmb", "ctb"):
        return ""
    a_joint = len(idx.routes[a]["co"]) > 1
    b_joint = len(idx.routes[b]["co"]) > 1
    if not a_joint and not b_joint:
        return ""
    an = CO_ZH.get(a_co)
    bn = CO_ZH.get(b_co)
    if a_joint and b_joint:
        if an and bn and an == bn:
            return f"聯營線只適用於{an}班次。"
        if an and bn:
            return f"首程聯營線只適用於{an}班次，次程只適用於{bn}班次。"
    if a_joint and an:
        return f"首程聯營線只適用於{an}班次。"
    if b_joint and bn:
        return f"次程聯營線只適用於{bn}班次。"
    return ""


# ---------------------------------------------------------------- main
def main():
    hk = load(os.path.join(RAW, "routeFareList.min.json"))
    idx = RouteIndex(hk)
    print(f"routes {len(idx.routes)}  stops {len(idx.stops)}")

    strings, str_idx = [], {}

    def S(s):
        if s not in str_idx:
            str_idx[s] = len(strings)
            strings.append(s)
        return str_idx[s]

    bbi = {}
    seen = set()
    kmb_pairs = set()
    stats = {"kmb": [0, 0], "ctb": [0, 0], "manual": [0, 0]}
    unresolved = {}
    diag = {}
    manual, info_schemes, notes = manual_records(idx)
    for recs in (kmb_records(), ctb_records(), manual):
        for r in recs:
            src = r["src"]
            stats[src][0] += 1
            if "A" in r:
                A, B = r["A"], r["B"]
                a_co = b_co = None
            else:
                a_co, b_co = r["a"][0], r["b"][0]
                if a_co.startswith("other") or b_co.startswith("other"):
                    continue
                A = idx.resolve(*r["a"])
                B = idx.resolve(*r["b"])
            if not A or not B:
                key = r["a"][:2] if not A else r["b"][:2]
                unresolved[key] = unresolved.get(key, 0) + 1
                side = r["a"] if not A else r["b"]
                dkey = (src,) + tuple(side)
                diag[dkey] = diag.get(dkey, 0) + 1
                continue
            stats[src][1] += 1
            if src != "manual":  # 手動／轉車站規則本身已經逐個版本計
                A, B = idx.expand(A), idx.expand(B)
            for a in A:
                for b in B:
                    if a == b:
                        continue
                    if src == "manual" and r["sch"] == "城門隧道轉車站轉乘計劃" and (a, b) in kmb_pairs:
                        continue
                    rm = r["rm"]
                    jn = joint_note(idx, a, b, src, a_co, b_co)
                    if jn and jn not in rm:
                        rm = (jn + " " + rm).strip()
                    k = (a, b, r["t"], r["amt"], r["at"], rm)
                    if k in seen:
                        continue
                    seen.add(k)
                    if src == "kmb":
                        kmb_pairs.add((a, b))
                    amt = r["amt"]
                    amt = int(amt) if amt == int(amt) else amt
                    bbi.setdefault(a, []).append([b, r["t"], amt, r["lim"], r["maxc"],
                                                  S(r["at"]), S(r["sch"]), S(rm)])
    gp = gmb_pairs(idx)
    for a, b in gp:
        k = (a, b, "gmb")
        if k in seen:
            continue
        seen.add(k)
        bbi.setdefault(a, []).append([b, -1, 0, 0, 1, S(""), S("九巴⇄專線小巴轉乘（優惠以小巴公佈為準）"), S("")])

    for src, (n, ok) in stats.items():
        print(f"{src}: {ok}/{n} records resolved")
    print("gmb pairs", len(gp))
    top = sorted(unresolved.items(), key=lambda x: -x[1])[:25]
    print("unresolved (top):", top)
    print("DIAG 未對到（來源, 公司, 路線, 數據寫嘅目的地 → 路線數據有嘅目的地）:")
    for (src, co, rt, dest), n in sorted(diag.items(), key=lambda x: -x[1])[:60]:
        have = sorted({f'{idx.routes[i]["o"]}→{idx.routes[i]["d"]}' for i in idx.by_co_route.get((co, rt), [])})
        print(f"DIAG {n:4d} {src} {co} {rt} 『{dest}』 have={have[:4]}")

    os.makedirs(OUT, exist_ok=True)
    hkt = timezone(timedelta(hours=8))
    updated = datetime.now(hkt).strftime("%Y-%m-%d %H:%M")
    routes_out = [[r["r"], "+".join(r["co"]), r["st"], r["o"], r["d"], r["oe"], r["de"], r["s"], r["f"]]
                  for r in idx.routes]
    dump(os.path.join(OUT, "routes.json"), {"updated": updated, "routes": routes_out})
    dump(os.path.join(OUT, "stops.json"), idx.stops)
    ctb_files = len([p for p in glob.glob(os.path.join(RAW, "ctb", "*.json"))
                     if not os.path.basename(p).startswith("_")])
    dump(os.path.join(OUT, "bbi.json"), {"updated": updated, "strings": strings,
                                         "bbi": {str(k): v for k, v in bbi.items()},
                                         "info": info_schemes, "notes": notes,
                                         "sources": {"kmb": stats["kmb"][1], "ctb": stats["ctb"][1],
                                                     "ctb_schemes": ctb_files, "manual": stats["manual"][1],
                                                     "gmb": len(gp), "pairs": len(seen)}})
    # 香港巴士大典：作參考資料（唔直接計入優惠，因為部分內容未更新）
    wiki_files = sorted(glob.glob(os.path.join(RAW, "wiki", "*.wikitext")))
    if wiki_files:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import wiki_parse
        regions = {}
        for p in wiki_files:
            with open(p, encoding="utf-8") as f:
                regions[os.path.basename(p).split(".")[0]] = wiki_parse.to_output(wiki_parse.parse(f.read()))
        fetched = datetime.fromtimestamp(max(os.path.getmtime(p) for p in wiki_files), hkt).strftime("%Y-%m-%d")
        dump(os.path.join(OUT, "wiki.json"), {"fetched": fetched, "regions": regions})
        print("wiki rows:", {k: len(v) for k, v in regions.items()})
    for f in ("routes.json", "stops.json", "bbi.json", "wiki.json"):
        p = os.path.join(OUT, f)
        if os.path.exists(p):
            print(f, round(os.path.getsize(p) / 1e6, 2), "MB")


def dump(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    main()
