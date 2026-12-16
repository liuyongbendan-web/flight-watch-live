#!/usr/bin/env python3
"""
机票盯价 —— 照 doc-booking（Milford）的套路：后台常驻、按清单查价、跌破理想价推手机。

    python3 watch.py              # 常驻盯价（launchd 用这个）
    python3 watch.py --once       # 立刻查一轮并打印，不常驻
    python3 watch.py --health     # 看是否在正常跑
    python3 watch.py --test-push  # 发一条测试推送

取价走本机 tripcom-mcp（127.0.0.1:18061），不自己开浏览器。
推送复用 doc-booking/watch_config.py 里的 ntfy 地址（同一个手机主题，密钥只存一处）。
"""

import csv
import importlib.util
import json
import os
import signal
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import watchlist  # noqa: E402

TRIP_MCP = "http://127.0.0.1:18061/mcp"
# 云端（GitHub Actions）跑同一份代码：FW_CLOUD=1 时直接调 tripcom 包查价，数据放 FW_DATA_DIR
CLOUD = os.environ.get("FW_CLOUD") == "1"
DATA = os.environ.get("FW_DATA_DIR", HERE)
STATE = os.path.join(DATA, "state.json")
SENT = os.path.join(DATA, "notify_sent.json")
HEARTBEAT = os.path.join(HERE, "heartbeat.json")
HISTORY = os.path.join(DATA, "history.csv")
TYPES_HISTORY = os.path.join(DATA, "history_types.csv")   # 每轮廉航 / 全服务各自的最低价，日报画两条线用
CLOUD_STALE = timedelta(hours=3)   # 云端超过 3 小时没更新，Mac 就接手推送
CHECK_NOW = os.path.join(HERE, "check_now")
LOG = os.path.join(HERE, "watch.log")
PIDFILE = os.path.join(HERE, "watch.pid")
DOC_CONFIG = ""
MAX_SEARCHES_PER_ENTRY = 3


# ── 基础 ────────────────────────────────────────────────────

def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def webhook_url():
    """ntfy 地址只在 doc-booking 存一份，这里运行时读取，不复制密钥。"""
    url = os.environ.get("FW_WEBHOOK_URL")
    if url:
        return url
    if not os.path.exists(DOC_CONFIG):
        return ""
    spec = importlib.util.spec_from_file_location("doc_watch_config", DOC_CONFIG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    url = getattr(mod, "WEBHOOK_URL", "") or ""
    if url and "://" not in url:
        url = "https://ntfy.sh/" + url.lstrip("/")
    return url


def push(title, body, click=None, priority="high"):
    url = webhook_url()
    if not url:
        raise RuntimeError("没有配置推送地址（doc-booking/watch_config.py 的 WEBHOOK_URL）")
    # ntfy 的 header 只能 latin-1，中文标题放正文第一行
    headers = {"Title": "Flight price alert", "Priority": priority, "Tags": "airplane"}
    if click:
        headers["Click"] = click
    req = urllib.request.Request(url, data=f"{title}\n{body}".encode(), headers=headers)
    urllib.request.urlopen(req, timeout=15)


# ── 调 tripcom-mcp ──────────────────────────────────────────

def mcp_call(tool, args, timeout=200):
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": tool, "arguments": args}}
    req = urllib.request.Request(TRIP_MCP, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.loads(r.read())
    if "error" in resp:
        raise RuntimeError(resp["error"].get("message"))
    result = resp["result"]
    text = result["content"][0]["text"]
    if result.get("isError"):
        raise RuntimeError(text)
    return text


def trip_healthy():
    if CLOUD:
        return True
    try:
        with urllib.request.urlopen("http://127.0.0.1:18061/health", timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


_worker = None


def _return_arg(entry):
    """往返：带上回程日，Trip.com 返回往返总价（列表只列去程航班，回程在它页面第二步选）。
    回程是区间时由 check_return 逐个组合传入具体回程日（entry["_ret"]）。"""
    if watchlist.trip_key(entry) == "oneway":
        return {}
    return {"return_date": entry.get("_ret") or entry["return_date"]}


def search(entry, day):
    data = _search(entry, day)
    for fl in data.get("flights") or []:
        _SEEN_AIRLINES.update(s.get("airline") for s in fl["outbound"]["segments"] if s.get("airline"))
    return data


def _search(entry, day):
    if CLOUD:
        global _worker
        from tripcom import flights
        from tripcom.browser import BrowserWorker
        if _worker is None:
            _worker = BrowserWorker()
        return flights.search_flights(_worker, origin=entry["origin"], destination=entry["destination"],
                                      depart_date=day, adults=entry["adults"], limit=500, **_return_arg(entry))
    text = mcp_call("search_flights", {
        "origin": entry["origin"], "destination": entry["destination"],
        "depart_date": day, "adults": entry["adults"], "limit": 500, "detail": True, **_return_arg(entry),
    })
    marker = "--- 完整数据 ---"
    if marker not in text:
        raise RuntimeError(f"tripcom-mcp 返回格式不对：{text[:120]}")
    return json.loads(text.split(marker, 1)[1])


_SEEN_AIRLINES = set()       # 本轮这条航线搜到过的航司，给页面做「选航空公司」用


def _airlines_ok(f, entry):
    return watchlist.airlines_ok(f["outbound"]["segments"], entry)


def qualifies(f, entry):
    if entry["max_stops"] is not None and f["stops"] > entry["max_stops"]:
        return False
    if f.get("self_transfer") and not entry["allow_self_transfer"]:
        return False
    if entry["need_bag"] and not f.get("checked_baggage"):
        return False
    if not watchlist.in_slots(f["depart"], entry.get("depart_slots")):
        return False
    if not watchlist.arrives_in_time(f.get("arrive"), entry.get("arrive_by")):
        return False
    if not _airlines_ok(f, entry):
        return False
    if entry.get("transfer_pref") == "fast":
        if entry.get("max_duration_h") and (f.get("duration_min") or 1e9) > entry["max_duration_h"] * 60:
            return False
        if entry.get("max_layover_h") and any(
                (l.get("minutes") or 0) > entry["max_layover_h"] * 60 for l in f["outbound"]["layovers"]):
            return False
    return f.get("price_total") is not None


CATEGORIES = (("direct", "直飞"), ("connecting", "转机"), ("self_transfer", "自行转机"))


def category(f):
    if f["stops"] == 0:
        return "direct"
    return "self_transfer" if f.get("self_transfer") else "connecting"


# 推送时「同类比同类」的种类；一班机可以同时属于两类（比如 转机 + 廉航）
KINDS = (("direct", "直飞"), ("connecting", "转机"), ("self_transfer", "自行转机"),
         ("lcc", "廉航"), ("full_service", "全服务航空"),
         ("stopover_one", "一张票停留"), ("stopover_two", "两张票停留"))


def kinds_of(data, entry, day):
    """只算完全符合这条航线条件的航班，按种类各取最低价。推送和 7 天新低用它；
    页面上的格子另走 by_category（没选的种类也留着当参考）。"""
    out = {}
    for f in data["flights"]:
        if not qualifies(f, entry):
            continue
        for k in (category(f), "lcc" if f.get("budget_airline") else "full_service"):
            if k not in out or f["price_total"] < out[k]["price"]:
                out[k] = _summary(f, data, day)
    return out


def _keep_lowest(into, new):
    for k, v in new.items():
        if k not in into or v["price"] < into[k]["price"]:
            into[k] = v


def by_category(data, entry, day):
    """像 Trip.com 那样把直飞、转机、自行转机分开给最低价。
    「最多几转」设了 1 转或以上时，转机和自行转机两格也按它筛（Robin 2026-12-16 要求：自行转机同样不能超过）；
    设成「只要直飞」时这两格不筛，留着当参考（页面标「未选」）。"""
    ms = entry.get("max_stops")
    out = {}
    for f in data["flights"]:
        if f.get("price_total") is None or (entry["need_bag"] and not f.get("checked_baggage")):
            continue
        if not watchlist.in_slots(f["depart"], entry.get("depart_slots")):
            continue
        if not watchlist.arrives_in_time(f.get("arrive"), entry.get("arrive_by")):
            continue
        if not _airlines_ok(f, entry):
            continue
        if ms and f["stops"] > ms:
            continue
        c = category(f)
        if c not in out or f["price_total"] < out[c]["price"]:
            out[c] = _summary(f, data, day)
        # 廉航 / 全服务各取一个最低价：这一组按你的中转条件筛（几转、自行转机、快慢），方便同条件下比。
        # Trip.com 只要有一段是廉航就标廉航（如 Jetstar+Qantas 联程算廉航）。
        if qualifies(f, entry):
            a = "lcc" if f.get("budget_airline") else "full_service"
            if a not in out or f["price_total"] < out[a]["price"]:
                out[a] = _summary(f, data, day)
    return out


def best_of(data, entry, day):
    ok = [f for f in data["flights"] if qualifies(f, entry)]
    if not ok:
        return None
    return _summary(min(ok, key=lambda x: x["price_total"]), data, day)


def _segments_detail(f):
    """逐段航班和每次中转：自行转机下单、核对中转时间都靠它。"""
    segs = f["outbound"]["segments"]
    out = [{k: s.get(k) for k in ("flight_no", "airline", "from", "from_city", "from_terminal",
                                   "to", "to_city", "to_terminal", "depart", "arrive")} for s in segs]
    lays = []
    for a, b, l in zip(segs, segs[1:], f["outbound"]["layovers"]):
        lays.append({"airport": l.get("airport"), "city": l.get("city"), "minutes": l.get("minutes"),
                     "duration": l.get("duration"), "next_airport": b.get("from"),
                     "change_airport": bool(a.get("to") and b.get("from") and a["to"] != b["from"]),
                     "terminals": [a.get("to_terminal"), b.get("from_terminal")]})
    return out, lays


def _summary(f, data, day):
    segs, lays = _segments_detail(f)
    return {
        "segments": segs, "layovers": lays,
        "date": day,
        "price": f["price_total"],
        "currency": data.get("currency", "AUD"),
        "airlines": "/".join(f["airlines"]),
        "flights": " ".join(s["flight_no"] for s in f["outbound"]["segments"]),
        "depart": f["depart"], "arrive": f["arrive"],
        "duration": f["duration"], "stops": f["stops"],
        "via": "/".join(l["airport"] for l in f["outbound"]["layovers"] if l["airport"]),
        "self_transfer": f.get("self_transfer", False),
        "checked_baggage": f.get("checked_baggage", False),
        "seats_left": f.get("seats_left"),
        "budget": bool(f.get("budget_airline")),
        "complete": data.get("complete", True),
        "url": data["query"]["url"],
        "trip_type": "return" if data["query"].get("return_date") else "oneway",
        "return_date": data["query"].get("return_date") or "",
    }


# ── 一条清单的一轮检查 ──────────────────────────────────────

def check_entry(entry, prev=None):
    """prev：这条航线上一轮的结果（往返区间靠它接着轮查下一批组合）。"""
    _SEEN_AIRLINES.clear()
    if watchlist.trip_key(entry) != "oneway":
        r = check_return(entry, prev or {})
    elif entry.get("transfer_pref") == "stopover":
        r = check_stopover(entry)
    else:
        r = check_direct(entry)
    r["airlines_seen"] = sorted(_SEEN_AIRLINES)
    return r


def pairs_per_round(entry, total):
    """往返这一轮实搜几对：默认一轮查完；Robin 在页面上设了每轮几对就按他的；都不超过 MAX_PAIRS_PER_ROUND。"""
    n = entry.get("pairs_per_round") or total
    return max(1, min(int(n), total, watchlist.MAX_PAIRS_PER_ROUND))


def check_return(entry, prev):
    """往返：出发日 × 回程日的每个组合都要单独实搜（Trip.com 往返价格日历只随出发日变、偏差大，挑不了回程日）。
    默认一轮查完；组合多、Robin 设了每轮几对时，先复查上一轮最便宜的那一对，再按游标轮流查后面的组合。
    推送只认本轮实搜到的价格。"""
    pairs = watchlist.return_pairs(entry)
    if not pairs:
        return {"status": "expired", "per_day": {}, "calendar": []}
    pb = (prev.get("best") or {}) if prev.get("trip") == watchlist.trip_key(entry) else {}
    todo = []
    last = (pb.get("date"), pb.get("return_date"))
    if last in pairs:
        todo.append(last)
    cursor = prev.get("rt_cursor", 0) if prev.get("trip") == watchlist.trip_key(entry) else 0
    i = cursor % len(pairs)
    while len(todo) < pairs_per_round(entry, len(pairs)):
        if pairs[i] not in todo:
            todo.append(pairs[i])
        i = (i + 1) % len(pairs)

    per_day, types, kinds, pair_prices, calendar = {}, {}, {}, {}, []
    for n, (d, r) in enumerate(todo):
        if n:
            time.sleep(5)
        e2 = {**entry, "_ret": r}
        data = search(e2, d)
        b = best_of(data, e2, d)
        pair_prices[f"{d}|{r}"] = b["price"] if b else None
        if b and (d not in per_day or not per_day[d] or b["price"] < per_day[d]["price"]):
            per_day[d] = b
        per_day.setdefault(d, None)
        _keep_lowest(types, by_category(data, e2, d))
        _keep_lowest(kinds, kinds_of(data, e2, d))
    found = [b for b in per_day.values() if b]
    best = min(found, key=lambda b: b["price"]) if found else None
    return {"status": "ok", "per_day": per_day, "calendar": calendar, "best": best, "by_type": types,
            "kinds": kinds, "trip": watchlist.trip_key(entry), "rt_cursor": i, "rt_total": len(pairs), "rt_per_round": len(todo),
            "rt_checked": pair_prices}


def check_direct(entry):
    """单日：查一次。区间：先查中间那天拿价格日历，再挑日历最便宜的日子实搜确认。

    价格日历是缓存值，只用来挑日子；推送只认实搜到的价格。
    """
    days = watchlist.entry_dates(entry)
    if not days:
        return {"status": "expired", "per_day": {}, "calendar": []}

    per_day, calendar, types, kinds = {}, [], {}, {}

    def take(day, data):
        per_day[day] = best_of(data, entry, day)
        _keep_lowest(types, by_category(data, entry, day))
        _keep_lowest(kinds, kinds_of(data, entry, day))

    first = days[len(days) // 2]
    data = search(entry, first)
    take(first, data)
    calendar = [c for c in data.get("price_calendar") or [] if c["date"] in days]

    if len(days) > 1:
        candidates = [c["date"] for c in sorted(calendar, key=lambda c: c["price"])
                      if c["date"] not in per_day]
        for day in candidates[:MAX_SEARCHES_PER_ENTRY - 1]:
            time.sleep(5)
            take(day, search(entry, day))

    found = [b for b in per_day.values() if b]
    best = min(found, key=lambda b: b["price"]) if found else None
    return {"status": "ok", "per_day": per_day, "calendar": calendar, "best": best, "by_type": types,
            "kinds": kinds}


# ── 中转停留：在中转城市待够时间、玩一玩 ─────────────────────
# 两个来源一起比：
#   一张票：出发地→目的地的搜索结果里，本来就在停留城市中转、且等待时间落在区间内的行程（有联程保障）
#   两张票：出发地→停留城市 + 停留城市→目的地 各买一张单程，按到达/出发时间拼出停留时长合适的组合
# 两张票是各自独立的机票：前一段延误导致误了后一段，航空公司不管。所以停留时间至少 12 小时起步。

MAX_STOPOVER_SEARCHES = 7
STOPOVER_POOL = 40          # 每段只拿最便宜的 40 班来拼


def _fmt_min(m):
    m = int(round(m))
    return f"{m // 60}h{m % 60:02d}m"


def _gap_h(arrive, depart):
    return (datetime.fromisoformat(depart) - datetime.fromisoformat(arrive)).total_seconds() / 3600


def _leg_ok(f, entry, first):
    if entry.get("max_stops") is not None and f["stops"] > entry["max_stops"]:
        return False
    if f.get("self_transfer") and not entry.get("allow_self_transfer"):
        return False
    if entry.get("need_bag") and not f.get("checked_baggage"):
        return False
    if first and not watchlist.in_slots(f["depart"], entry.get("depart_slots")):
        return False
    if not first and not watchlist.arrives_in_time(f.get("arrive"), entry.get("arrive_by")):
        return False
    if not _airlines_ok(f, entry):
        return False
    return f.get("price_total") is not None


def _leg(f, data):
    segs = f["outbound"]["segments"]
    return {"flights": " ".join(s["flight_no"] for s in segs), "airlines": "/".join(f["airlines"]),
            "from": segs[0]["from"], "to": segs[-1]["to"], "depart": f["depart"], "arrive": f["arrive"],
            "duration": f["duration"], "stops": f["stops"], "price": f["price_total"],
            "checked_baggage": f.get("checked_baggage", False), "url": data["query"]["url"]}


def _combo(day, city, a, da, b, db):
    stay = _gap_h(a["arrive"], b["depart"])
    la, lb = _leg(a, da), _leg(b, db)
    seats = [x for x in (a.get("seats_left"), b.get("seats_left")) if x]
    return {
        "date": day, "price": a["price_total"] + b["price_total"], "currency": da.get("currency", "AUD"),
        "airlines": f"{la['airlines']} ＋ {lb['airlines']}", "flights": f"{la['flights']} ＋ {lb['flights']}",
        "depart": a["depart"], "arrive": b["arrive"],
        "duration": _fmt_min((a["duration_min"] or 0) + stay * 60 + (b["duration_min"] or 0)),
        "stops": a["stops"] + b["stops"] + 1, "via": f"{city} 停 {stay:.0f}h",
        "self_transfer": False,
        "checked_baggage": la["checked_baggage"] and lb["checked_baggage"],
        "seats_left": min(seats) if seats else None,
        "complete": da.get("complete", True) and db.get("complete", True), "url": la["url"],
        "stopover": {"city": city, "hours": round(stay, 1), "kind": "two_tickets", "legs": [la, lb]},
    }


def _single_stopover(f, data, day, city, lo, hi):
    """一张票里本来就在停留城市长时间中转的行程。"""
    ports = watchlist.city_airports(city)
    for l in f["outbound"]["layovers"]:
        if l.get("airport") in ports and lo * 60 <= (l.get("minutes") or 0) <= hi * 60:
            out = _summary(f, data, day)
            out["via"] = f"{city} 停 {l['minutes'] / 60:.0f}h"
            out["stopover"] = {"city": city, "hours": round(l["minutes"] / 60, 1), "kind": "one_ticket"}
            return out
    return None


def check_stopover(entry):
    """日期区间指的是第一段（离开出发地）的日期。每轮最多搜 MAX_STOPOVER_SEARCHES 次。"""
    days = watchlist.entry_dates(entry)
    if not days:
        return {"status": "expired", "per_day": {}, "calendar": []}
    o, d, city = entry["origin"], entry["destination"], entry["stopover_city"]
    lo = float(entry.get("stopover_min_h") or 12)
    hi = float(entry.get("stopover_max_h") or 48)
    ms = entry.get("max_stops")
    one_ticket_entry = {**entry, "max_stops": None if ms is None else 2 * ms + 1}

    cache, errors, budget = {}, [], [MAX_STOPOVER_SEARCHES]

    def get(a, b, day):
        k = (a, b, day)
        if k not in cache:
            if budget[0] <= 0:
                return None
            budget[0] -= 1
            if cache:
                time.sleep(5)
            try:
                cache[k] = search({**entry, "origin": a, "destination": b}, day)
            except Exception as e:
                log(f"{a}→{b} {day} 查价失败: {type(e).__name__}: {e}")
                errors.append(f"{a}→{b} {day}: {e}")
                cache[k] = None
        return cache[k]

    first = days[len(days) // 2]
    l1 = get(o, city, first)
    calendar = [c for c in (l1 or {}).get("price_calendar") or [] if c["date"] in days]
    order = [first] + [c["date"] for c in sorted(calendar, key=lambda c: c["price"]) if c["date"] != first]

    per_day, best_two, best_one = {}, None, None
    for day in order:
        if budget[0] <= 0 and (o, city, day) not in cache:
            break
        l1 = get(o, city, day)
        whole = get(o, d, day)
        one = None
        if whole:
            for f in sorted(whole["flights"], key=lambda f: f.get("price_total") or 1e12):
                if qualifies(f, one_ticket_entry):
                    one = _single_stopover(f, whole, day, city, lo, hi)
                    if one:
                        break
        two = None
        if l1:
            A = sorted((f for f in l1["flights"] if _leg_ok(f, entry, True)),
                       key=lambda f: f["price_total"])[:STOPOVER_POOL]
            if A:
                arr = [datetime.fromisoformat(f["arrive"]) for f in A]
                start = (min(arr) + timedelta(hours=lo)).date()
                end = (max(arr) + timedelta(hours=hi)).date()
                leg2_days = []
                while start <= end and len(leg2_days) < 3:
                    leg2_days.append(start.isoformat())
                    start += timedelta(days=1)
                for day2 in leg2_days:
                    l2 = get(city, d, day2)
                    if not l2:
                        continue
                    B = sorted((f for f in l2["flights"] if _leg_ok(f, entry, False)),
                               key=lambda f: f["price_total"])[:STOPOVER_POOL]
                    for a in A:
                        for b in B:
                            if lo <= _gap_h(a["arrive"], b["depart"]) <= hi:
                                if not two or a["price_total"] + b["price_total"] < two["price"]:
                                    two = _combo(day, city, a, l1, b, l2)
        found = [x for x in (one, two) if x]
        per_day[day] = min(found, key=lambda x: x["price"]) if found else None
        if two and (not best_two or two["price"] < best_two["price"]):
            best_two = two
        if one and (not best_one or one["price"] < best_one["price"]):
            best_one = one

    if not any(cache.values()):
        raise RuntimeError("中转停留的几次搜索都失败了：" + "; ".join(errors[:2]))
    found = [b for b in per_day.values() if b]
    best = min(found, key=lambda b: b["price"]) if found else None
    types = {k: v for k, v in (("stopover_one", best_one), ("stopover_two", best_two)) if v}
    return {"status": "ok", "per_day": per_day, "calendar": calendar, "best": best, "by_type": types,
            "kinds": types}


HISTORY_COLS = ["checked_at", "route", "depart_date", "price", "airlines", "flights", "stops",
                "self_transfer", "checked_baggage", "data_type", "entry_id", "trip"]


def _migrate_csv(path, cols):
    """表头少了新列就补上，旧行新列留空（trip 空 = 单程）。"""
    if not os.path.exists(path):
        return
    with open(path) as f:
        header = f.readline().strip().split(",")
    if header == cols:
        return
    with open(path) as f:
        rows = list(csv.reader(f))[1:]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        w.writerows(r + [""] * (len(cols) - len(r)) for r in rows)


def row_trip(r):
    return r.get("trip") or "oneway"


def record_history(entry, per_day):
    """每轮每条清单写一行/日期。entry_id 用来区分同航线同日期、筛选条件不同的两条清单。"""
    _migrate_csv(HISTORY, HISTORY_COLS)       # 旧格式：补上表头列，旧行 entry_id / trip 留空
    new = not os.path.exists(HISTORY)
    with open(HISTORY, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(HISTORY_COLS)
        now = datetime.now().isoformat(timespec="minutes")
        for day, b in sorted(per_day.items()):
            if b:
                w.writerow([now, f"{entry['origin']}-{entry['destination']}", day, b["price"],
                            b["airlines"], b["flights"], b["stops"], b["self_transfer"],
                            b["checked_baggage"], "actual" if b["complete"] else "upper-bound", entry["id"],
                            watchlist.trip_key(entry)])


TYPES_COLS = ["checked_at", "entry_id", "route", "kind", "price", "depart_date", "airlines", "flights", "trip"]


def record_types(entry, kinds):
    """每轮每条清单每个种类一行（见 KINDS），都按这条清单的全部条件筛过。"""
    rows = [(k, kinds[k]) for k, _ in KINDS if kinds.get(k)]
    if not rows:
        return
    _migrate_csv(TYPES_HISTORY, TYPES_COLS)
    new = not os.path.exists(TYPES_HISTORY)
    with open(TYPES_HISTORY, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(TYPES_COLS)
        now = datetime.now().isoformat(timespec="minutes")
        for k, b in rows:
            w.writerow([now, entry["id"], f"{entry['origin']}-{entry['destination']}", k, b["price"],
                        b["date"], b["airlines"], b["flights"], watchlist.trip_key(entry)])


def cloud_alive():
    """云端在正常干活吗：仓库里的 status.json 是云端写的、且 3 小时内更新过。只在 Mac 上有意义。"""
    if CLOUD:
        return True
    try:
        import sync
        st = load_json(sync.REMOTE_ST, {})
        if st.get("source") != "cloud":
            return False
        if datetime.now() - datetime.fromisoformat(st["generated_at"]) < CLOUD_STALE:
            return True
        # 本地克隆里的状态旧了：只有刚刚成功拉过仓库、确认云端真的没更新，才算云端停了。
        # 醒来时网络还没通、拉不到最新状态，不能据此就接手（10-14 的误报就是这么来的）。
        return not _pulled_recently()
    except Exception:
        return True


_last_pull_ok = [0.0]


def _pulled_recently():
    return time.time() - _last_pull_ok[0] < 15 * 60


LOW_WINDOW = timedelta(days=7)
LOW_MIN_DROP = 2          # 默认值；每条清单可在 low_margin 里自己设


def _recent_rows(path, entry, now=None):
    """过去 7 天里属于这条清单的历史行。只认现在的票种、方向、日期范围：同一条清单改过路线后
    （如 SYD→HND 改成 TYO→SYD），旧路线的价格还挂在同一个 id 下，不能拿来比。"""
    now = now or datetime.now()
    route = f"{entry['origin']}-{entry['destination']}"
    try:
        with open(path) as f:
            for r in csv.DictReader(f):
                if r.get("entry_id") != entry["id"] or row_trip(r) != watchlist.trip_key(entry):
                    continue
                if r.get("route") != route or not entry["from"] <= r["depart_date"] <= entry["to"]:
                    continue
                if datetime.fromisoformat(r["checked_at"]) >= now - LOW_WINDOW:
                    yield r
    except (OSError, ValueError, KeyError):
        return


def recent_low(entry, now=None):
    """过去 7 天的最低价；None = 这条航线还没有历史（刚添加、刚改路线）。
    必须在本轮 record_history 之前调用，否则本轮自己的价格会被算进去。"""
    return min((float(r["price"]) for r in _recent_rows(HISTORY, entry, now)), default=None)


def kind_lows(entry, now=None):
    """每个种类各自过去 7 天的最低价。必须在本轮 record_types 之前调用。"""
    lows = {}
    for r in _recent_rows(TYPES_HISTORY, entry, now):
        p = float(r["price"])
        if p < lows.get(r["kind"], p + 1):
            lows[r["kind"]] = p
    return lows


def maybe_notify(entry, best, sent, passenger="乘机人", urgent=False, send=True, week_low=None,
                 kinds=None, lows=None):
    """有 7 天历史时同类比同类（直飞比直飞、转机比转机、全服务比全服务……）：某一类低于理想价、
    且比这一类的 7 天前低便宜至少 low_margin 才推；某一类第一次出现只记下价格。
    没有历史（刚添加、刚改路线、定时盯价）时按当前最低价推，同一天比上次再便宜 ≥A$5 才再发。
    推送了返回推的那一班，否则 False。

    Trip.com 会拦截自动化浏览器的下单流程，所以这里不替你下单，
    只把「怎么最快手动订到这一班」写清楚，你点开照做约 1 分钟。
    """
    if not best or entry["max_price"] is None or best["price"] > entry["max_price"]:
        return False
    trip = watchlist.trip_key(entry)
    margin = entry.get("low_margin")
    margin = LOW_MIN_DROP if margin is None else margin
    # 上次该推但没发出去（ntfy 出错）的，价格还在就补发；否则这轮价格已进历史，不会再算新低
    retry = f"retry|{entry['id']}|{entry['origin']}-{entry['destination']}|{trip}|"

    def owed(kind, price):
        o = sent.get(retry + kind)
        return bool(o) and price <= o["price"]

    hits = []          # [(种类, 中文名, 那一班, 这一类的前低)]
    if week_low is not None:
        for k, label in KINDS:
            f = (kinds or {}).get(k)
            if not f or f["price"] > entry["max_price"]:
                continue
            low = (lows or {}).get(k)
            dropped = low is not None and (f["price"] < low if margin <= 0 else f["price"] <= low - margin)
            if dropped or owed(k, f["price"]):
                hits.append((k, label, f, low))
        if not hits:
            return False
        hits.sort(key=lambda h: h[2]["price"])
        best = hits[0][2]          # 标题和下单步骤写降价种类里最便宜的那班

    # 按「航线+日期」记上次推送价
    key = f"{entry['origin']}-{entry['destination']}|{best['date']}"
    if best.get("stopover"):
        key = f"{entry['origin']}-{best['stopover']['city']}-{entry['destination']}|{best['date']}"
    if trip != "oneway":
        # 往返单独记，和同路线同日的单程互不挡（旧键 = 单程）；回程是区间时再按具体回程日分开
        key += f"|{trip}|{best.get('return_date', '')}"
    if week_low is None:
        last = sent.get(key)
        if last and best["price"] >= last["price"] - 5 and not owed("best", best["price"]):
            return False

    # 标题标出哪几类创新低；别的班次也创了新低的，在正文后面列出来
    flight_id = lambda f: (f["date"], f["flights"], f["price"])
    low_text = lambda low: f"（前低 {low:.0f}）" if low is not None else ""
    mine = [h for h in hits if flight_id(h[2]) == flight_id(best)]
    note = " 🔻7天新低：" + "、".join(h[1] + low_text(h[3]) for h in mine) if mine else ""
    others = [f"{label}也是 7 天新低：A${f['price']:.0f} {f['date'][5:]} {f['airlines']} [{f['flights']}]{low_text(low)}"
              for _, label, f, low in hits if flight_id(f) != flight_id(best)]

    def deliver(title, body, click):
        owing = [(k, f["price"]) for k, _, f, _ in hits] or [("best", best["price"])]
        if others:
            body += "\n\n" + "\n".join(others)
        if send:
            try:
                push(title, body, click=click, priority="urgent" if urgent else "high")
            except Exception:
                for k, price in owing:
                    sent[retry + k] = {"price": price}
                raise
        for k, _ in owing:
            sent.pop(retry + k, None)
        sent[key] = {"price": best["price"], "at": datetime.now().isoformat(timespec="minutes")}
        log(f"已推送 {title}")
        return best

    if best.get("stopover", {}).get("kind") == "two_tickets":
        title, body, click = _stopover_message(entry, best, passenger)
        title += note
        return deliver(title, body, click)

    if trip != "oneway":
        title, body = _return_message(entry, best, passenger)
        title += note
        return deliver(title, body, best["url"])

    route = f"{entry['origin']}→{entry['destination']}"
    title = f"✈️ {route} {best['date'][5:]} A${best['price']:.0f}（理想价 {entry['max_price']:.0f}）"
    title += note
    tags = []
    tags.append("直飞" if best["stops"] == 0 else f"{best['stops']}转 经{best['via']}")
    tags.append("含托运" if best["checked_baggage"] else "仅手提")
    if best["self_transfer"]:
        tags.append("⚠️自行转机")
    if best.get("stopover"):
        tags.insert(0, f"在 {best['stopover']['city']} 停 {best['stopover']['hours']:.0f} 小时（一张票）")
    if best["seats_left"] and best["seats_left"] <= 5:
        tags.append(f"仅剩{best['seats_left']}座")
    promo = entry.get("promo_code")
    body = (f"{best['airlines']} [{best['flights']}]\n"
            f"{best['depart'][11:]} 起飞 → {best['arrive'][5:]} 到达，{best['duration']}\n"
            f"{' · '.join(tags)}\n"
            + ("" if best["complete"] else "（本次只解析到部分结果，实际可能更便宜）\n")
            + (self_transfer_text(best) if best.get("self_transfer") else "")
            + "\n手动下单（约 1 分钟）：\n"
            f"1. 点开本通知 → 点「Cheapest」\n"
            f"2. 找 {best['depart'][11:]} 起飞、{best['flights']} 那班 → View Details → Select\n"
            f"3. 勾 {passenger} → 保险/TripFlex 选不要 → Next → Next step\n"
            + (f"4. 优惠码栏填 {promo}\n" if promo else
               "4. 页面会自动套一张银联优惠码，不用银联付款就点掉「Applied」\n")
            + "5. 到付款页，有倒计时，付款前核对总价")
    return deliver(title, body, best["url"])


def _term(t):
    t = str(t or "").strip()
    return "" if not t else " " + (t if t.upper().startswith("T") else "T" + t)


def itinerary_lines(best):
    """逐段：航班、起降时刻和航站楼；段与段之间写中转机场和等待时间。"""
    segs, lays = best.get("segments") or [], best.get("layovers") or []
    out = []
    for i, sg in enumerate(segs):
        t1, t2 = _term(sg.get("from_terminal")), _term(sg.get("to_terminal"))
        out.append(f"{i + 1}) {sg.get('flight_no')} {sg.get('airline')}  {sg.get('from')}{t1} {(sg.get('depart') or '')[5:]}"
                   f" → {sg.get('to')}{t2} {(sg.get('arrive') or '')[5:]}")
        if i < len(lays):
            l = lays[i]
            move = f"，要换机场到 {l['next_airport']}" if l.get("change_airport") else ""
            out.append(f"   在 {l.get('city') or l.get('airport')} 转机，等 {l.get('duration')}{move}")
    return out


def self_transfer_text(best):
    """自行转机：怎么订、中转时要自己做什么。"""
    lines = ["", "⚠️ 自行转机：Trip.com 一次下单、一个总价，但各段是独立机票，误了后一段航空公司不负责。"]
    lines += itinerary_lines(best)
    lines.append("中转时：取回托运行李 → 出到达口（可能要入境，看护照免签/过境签）→ 到下一段柜台重新值机托运 → 再过安检。"
                 "等待时间短于 3 小时要慎重。")
    return "\n".join(lines) + "\n"


def _return_message(entry, best, passenger):
    rd = best.get("return_date") or entry["return_date"]
    title = (f"✈️ {entry['origin']}⇄{entry['destination']} 往返 {best['date'][5:]}–{rd[5:]} "
             f"A${best['price']:.0f}（理想价 {entry['max_price']:.0f}）")
    tags = ["直飞" if best["stops"] == 0 else f"{best['stops']}转 经{best['via']}",
            "含托运" if best["checked_baggage"] else "仅手提"]
    if best["self_transfer"]:
        tags.append("⚠️自行转机")
    if best["seats_left"] and best["seats_left"] <= 5:
        tags.append(f"仅剩{best['seats_left']}座")
    promo = entry.get("promo_code")
    body = (f"往返总价 A${best['price']:.0f}，回程 {rd}\n"
            f"去程：{best['airlines']} [{best['flights']}]\n"
            f"{best['depart'][11:]} 起飞 → {best['arrive'][5:]} 到达，{best['duration']}\n"
            f"{' · '.join(tags)}\n"
            "回程具体哪班 Trip.com 列表页不显示，要在它页面第二步选。\n"
            + ("" if best["complete"] else "（本次只解析到部分结果，实际可能更便宜）\n")
            + "\n手动下单：\n"
            f"1. 点开本通知 → 点「Cheapest」\n"
            f"2. 找 {best['depart'][11:]} 起飞、{best['flights']} 那班 → Select\n"
            "3. 第二步选回程：按价格排，最便宜那班就是推送价\n"
            f"4. 勾 {passenger} → 保险/TripFlex 选不要 → Next\n"
            + (f"5. 优惠码栏填 {promo}\n" if promo else "5. 自动套的银联优惠码不用就点掉「Applied」\n")
            + "6. 到付款页，有倒计时，付款前核对总价")
    return title, body


def _stopover_message(entry, best, passenger):
    so = best["stopover"]
    a, b = so["legs"]
    title = (f"✈️ {entry['origin']}→{so['city']}→{entry['destination']} {best['date'][5:]} "
             f"A${best['price']:.0f}（理想价 {entry['max_price']:.0f}）")
    same_port = "" if a["to"] == b["from"] else f"（到达 {a['to']}，下一段从 {b['from']} 出发，不同机场）"

    def leg_line(n, x):
        return (f"第{n}段 {x['from']}→{x['to']} {x['depart'][5:]} 起飞 → {x['arrive'][5:]} 到达，"
                f"{x['airlines']} [{x['flights']}]，A${x['price']:.0f}，"
                f"{'含托运' if x['checked_baggage'] else '仅手提'}\n{x['url']}")

    body = (f"在 {so['city']} 停留 {so['hours']:.0f} 小时{same_port}，全程 {best['duration']}\n\n"
            f"{leg_line(1, a)}\n\n{leg_line(2, b)}\n\n"
            "这是两张独立的单程票：第一段延误误了第二段，航空公司不负责；"
            "行李要在停留城市取出、重新托运；入境要看护照对该国的免签/落地签规定。\n"
            f"下单：先订第一段（点开本通知），再用上面第二个链接订第二段，乘机人都勾 {passenger}。")
    return title, body, a["url"]


def maybe_daily_report():
    """到了 report_hour 且今天还没发，就发每日价格报告。Mac 那个点在睡眠的话，醒来后补发一次。"""
    if not CLOUD:
        return                      # 日报只由云端发：Mac 常睡眠，本机历史不全，发出来会是空图
    hour = watchlist.load()["settings"].get("report_hour", 21)
    now = datetime.now()
    if hour < 0 or now.hour < hour:
        return
    state = load_json(STATE, {})
    today = now.date().isoformat()
    if state.get("report_sent") == today:
        return
    try:
        import report
        lines = report.build(now)
        if lines:
            report.push_report(f"📈 机票日报 {now:%m-%d}", "\n".join(lines))
            log("已推送每日价格报告")
    except Exception as e:
        log(f"每日报告失败: {type(e).__name__}: {e}")
        return
    state = load_json(STATE, {})
    state["report_sent"] = today
    save_json(STATE, state)


def launch_prepare(entry):
    """价格达标且开了「自动准备下单页」：另起进程在 Mac 上把下单页第 1 页填好、停在 Next 前。

    独立进程，因为它要开着浏览器等你最多 30 分钟，不能卡住盯价主循环。
    prepare.py 从 state.json 读这一班，所以调用前最新结果要已写进 state（见 check_once 的顺序）。
    """
    import subprocess
    log(f"启动自动准备下单页 {entry['origin']}→{entry['destination']}")
    subprocess.Popen([sys.executable, os.path.join(HERE, "prepare.py"), "--auto", entry["id"]],
                     cwd=HERE, stdout=open(os.path.join(HERE, "prepare.log"), "a"),
                     stderr=subprocess.STDOUT, start_new_session=True)


SNIPE_LEAD_MIN = 1        # 提前 1 分钟开始
SNIPE_WINDOW_MIN = 20     # 到点后持续 20 分钟
SNIPE_EVERY_SEC = 45


def due_snipes():
    """到了抢票时间窗口、且这次还没抢过的航线。"""
    data = watchlist.load()
    state = load_json(STATE, {})
    done = state.get("snipes_done", {})
    now = datetime.now()
    out = []
    for e in data["entries"]:
        s = e.get("snipe_at")
        if not s or not e.get("enabled", True) or done.get(e["id"]) == s or e.get("transfer_pref") == "stopover":
            continue
        t = datetime.fromisoformat(s)
        if t - timedelta(minutes=SNIPE_LEAD_MIN) <= now <= t + timedelta(minutes=SNIPE_WINDOW_MIN):
            out.append(e)
    return out


def run_snipe(entry):
    """定时盯价：到点前后每 45 秒实搜一次，一达标立刻加急推送（你手动下单）。"""
    s = entry["snipe_at"]
    end = datetime.fromisoformat(s) + timedelta(minutes=SNIPE_WINDOW_MIN)
    route = f"{entry['origin']}→{entry['destination']}"
    log(f"⏰ 定时盯价开始 {route}（到 {end:%H:%M}）")
    try:
        push(f"⏰ 开始定时盯价 {route}",
             f"{entry['from']}~{entry['to']}，理想价 A${entry['max_price']:.0f}，每 45 秒查一次，持续到 {end:%H:%M}。"
             "达标会立刻再推一条，准备好手机。", priority="default")
    except Exception as e:
        log(f"推送失败: {e}")

    outcome = "窗口内没出现达标价格"
    passenger = watchlist.load()["settings"].get("passenger_name", "乘机人")
    snap = None                    # 往返区间：每次接着上一轮的游标查下一批组合
    while datetime.now() <= end:
        try:
            snap = check_entry(entry, snap)
            best = snap.get("best")
            log(f"⏰ {route} 当前最低 " + (f"A${best['price']} {best['date']}" if best else "无"))
            sent = load_json(SENT, {})
            if maybe_notify(entry, best, sent, passenger=passenger, urgent=True):
                save_json(SENT, sent)
                if entry.get("auto_prepare") and watchlist.trip_key(entry) == "oneway":
                    st = load_json(STATE, {})
                    st.setdefault("entries", {}).setdefault(entry["id"], {})["best"] = best
                    save_json(STATE, st)
                    launch_prepare(entry)
                outcome = f"已推送 A${best['price']}"
                break
        except Exception as e:
            log(f"⏰ 定时盯价查价失败: {type(e).__name__}: {e}")
        time.sleep(SNIPE_EVERY_SEC)

    state = load_json(STATE, {})
    state.setdefault("snipes_done", {})[entry["id"]] = s
    save_json(STATE, state)
    log(f"⏰ 定时盯价结束 {route}：{outcome}")
    if outcome.startswith("窗口内"):
        try:
            push(f"⏰ 定时盯价结束 {route}", outcome, priority="default")
        except Exception:
            pass


def check_once(verbose=False):
    data = watchlist.load()
    state = load_json(STATE, {})
    sent = load_json(SENT, {})
    results = state.setdefault("entries", {})

    if not trip_healthy():
        msg = "tripcom-mcp 没响应（127.0.0.1:18061），本轮跳过"
        log(msg)
        state["last_error"] = msg
        today = date.today().isoformat()
        if state.get("service_alert_day") != today:
            try:
                push("⚠️ 机票盯价暂停", msg + "\n检查: launchctl list | grep tripcom", priority="default")
                state["service_alert_day"] = today
            except Exception as e:
                log(f"推送失败: {e}")
        save_json(STATE, state)
        return state

    state.pop("last_error", None)
    for entry in data["entries"]:
        if not entry.get("enabled", True):
            continue
        route = f"{entry['origin']}→{entry['destination']} {entry['from']}~{entry['to']}"
        try:
            r = check_entry(entry, results.get(entry["id"]))
        except Exception as e:
            log(f"{route} 查价失败: {type(e).__name__}: {e}")
            results[entry["id"]] = {**results.get(entry["id"], {}), "error": str(e),
                                    "checked_at": datetime.now().isoformat(timespec="minutes")}
            continue
        week_low, lows = recent_low(entry), kind_lows(entry)      # 先取，再写入本轮记录
        record_history(entry, r["per_day"])
        record_types(entry, r.get("kinds") or {})
        best = r.get("best")
        if verbose or best:
            log(f"{route} 最低 " + (f"A${best['price']} {best['date']} {best['airlines']}"
                                   if best else "无符合条件的航班"))
        results[entry["id"]] = {
            "checked_at": datetime.now().isoformat(timespec="minutes"),
            "status": r["status"], "best": best,
            "per_day": r["per_day"], "calendar": r["calendar"], "by_type": r["by_type"],
            **{k: r[k] for k in ("trip", "rt_cursor", "rt_total", "rt_per_round", "rt_checked", "airlines_seen") if k in r},
        }
        try:
            # 云端在跑时，推送由云端发；Mac 只负责「自动备好下单页」，自己不再推，免得重复
            pushed = maybe_notify(entry, best, sent, passenger=data["settings"].get("passenger_name", "乘机人"),
                                  send=CLOUD or not cloud_alive(), week_low=week_low,
                                  kinds=r.get("kinds"), lows=lows)
            if pushed:
                save_json(SENT, sent)
                # 备页用的是「当前最低」那班，推的是别的班（如全服务降价）时不自动备
                same = (pushed["date"], pushed["flights"]) == (best["date"], best["flights"])
                if (same and entry.get("auto_prepare") and not CLOUD and not best.get("stopover")
                        and watchlist.trip_key(entry) == "oneway"):
                    save_json(STATE, state)   # prepare.py 从 state 读这一班，必须先落盘
                    launch_prepare(entry)
        except Exception as e:
            log(f"推送失败: {e}")
        time.sleep(5)

    known = {e["id"] for e in data["entries"]}
    for k in list(results):
        if k not in known:
            del results[k]
    state["last_cycle"] = datetime.now().isoformat(timespec="seconds")
    save_json(STATE, state)
    save_json(SENT, sent)
    return state


# ── 手机端同步（GitHub 私有仓库）────────────────────────────

CLOUD_PULL_EVERY = 300
_cloud_err_day = [None]


def _cloud_fail(what, e):
    log(f"手机同步{what}失败: {e}")
    today = date.today().isoformat()
    if _cloud_err_day[0] != today:      # 同步坏了每天只提醒一次，免得刷屏
        _cloud_err_day[0] = today
        try:
            push("⚠️ 机票盯价：手机同步出错", f"{what}失败：{e}\n本机盯价照常运行，只是手机上改的清单暂时同步不过来。",
                 priority="default")
        except Exception:
            pass


def cloud_pull():
    try:
        import sync
        r = sync.sync_watchlist()
        _last_pull_ok[0] = time.time()
        if r == "pulled":
            log("已采用手机上改的航线清单")
    except Exception as e:
        _cloud_fail("拉取清单", e)


def cloud_push_status():
    if cloud_alive():
        return                      # 云端在写 status.json，Mac 不抢
    try:
        import sync
        sync.push_status(load_json(STATE, {}), {"trip_ok": trip_healthy()})
    except Exception as e:
        _cloud_fail("上传结果", e)


# ── 按需酒店查询（Mac 代办）──────────────────────────────────
# 聊天里的 Claude 往仓库写 flight-watch/query/request.json。机票由云端 flight-query.yml 查；
# 酒店云端查不了（Trip.com 不给机房 IP 返回房源），由这台 Mac 每分钟看一次、用本机 tripcom-mcp 查完写回。

QUERY_POLL_EVERY = 60
HOTEL_KINDS = {"hotels": "search_hotels", "hotel_detail": "hotel_detail"}
HOTEL_ARGS = ("city", "checkin", "checkout", "adults", "children", "rooms", "currency", "limit", "hotel_id", "city_id")


def handle_hotel_query():
    if CLOUD:
        return
    try:
        import sync
        qdir = os.path.join(sync.REPO, sync.SUB, "query")
        sync._pull()
        req = load_json(os.path.join(qdir, "request.json"), {})
        res = load_json(os.path.join(qdir, "result.json"), {})
        kind = req.get("kind")
        if kind not in HOTEL_KINDS or not req.get("id") or res.get("id") == req["id"]:
            return
        out = {"id": req["id"], "kind": kind, "status": "error", "source": "mac",
               "request": {k: v for k, v in req.items() if k != "id"}}
        try:
            args = {k: req[k] for k in HOTEL_ARGS if req.get(k) not in ("", None)}
            if "limit" in args:
                args["limit"] = max(1, min(int(args["limit"]), 40))
            text = mcp_call(HOTEL_KINDS[kind], {**args, "detail": True})
            marker = "--- 完整数据 ---"
            out["text"] = text.split(marker, 1)[0].strip()
            if marker in text:
                out["data"] = json.loads(text.split(marker, 1)[1])
            out["status"] = "ok"
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
        out["finished_at"] = datetime.now().isoformat(timespec="seconds")
        save_json(os.path.join(qdir, "result.json"), out)
        sync._push([os.path.join(sync.SUB, "query", "result.json")], "按需查询：酒店结果（Mac）")
        log(f"按需酒店查询 {req['id']}：{out['status']} {out.get('error', '')}")
    except Exception as e:
        log(f"按需酒店查询出错: {type(e).__name__}: {e}")


# ── 常驻 ────────────────────────────────────────────────────

def heartbeat(**kv):
    hb = load_json(HEARTBEAT, {})
    hb.update(kv, pid=os.getpid(), alive_at=datetime.now().isoformat(timespec="seconds"))
    save_json(HEARTBEAT, hb)


def running_pid():
    try:
        pid = int(open(PIDFILE).read())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def main_loop():
    other = running_pid()
    if other and other != os.getpid():
        log(f"已有盯价进程在跑 (pid {other})，退出")
        sys.exit(0)
    with open(PIDFILE, "w") as f:
        f.write(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log("机票盯价启动")

    while True:
        cloud_pull()
        sig = watchlist.signature()
        try:
            check_once()
            heartbeat(last_ok=datetime.now().isoformat(timespec="seconds"))
        except Exception as e:
            log(f"本轮异常: {type(e).__name__}: {e}")
            heartbeat(last_error=f"{type(e).__name__}: {e}")
        cloud_push_status()
        interval = watchlist.load()["settings"]["interval_minutes"] * 60
        deadline = time.time() + interval
        next_pull = time.time() + CLOUD_PULL_EVERY
        next_query = 0
        while time.time() < deadline:
            time.sleep(15)
            heartbeat()
            if time.time() >= next_query:
                handle_hotel_query()
                next_query = time.time() + QUERY_POLL_EVERY
            maybe_daily_report()
            for e in due_snipes():
                run_snipe(e)
                cloud_push_status()
            if time.time() >= next_pull:
                cloud_pull()          # 手机上改了清单，最多 5 分钟就会被发现并立即查价
                next_pull = time.time() + CLOUD_PULL_EVERY
            if os.path.exists(CHECK_NOW) or watchlist.signature() != sig:
                try:
                    os.remove(CHECK_NOW)
                except OSError:
                    pass
                log("清单有变化或手动触发，立即查价")
                break


def health():
    hb = load_json(HEARTBEAT, {})
    st = load_json(STATE, {})
    pid = running_pid()
    print(f"进程: {'✅ 在跑 pid ' + str(pid) if pid else '❌ 没在跑'}")
    print(f"心跳: {hb.get('alive_at', '无')}")
    print(f"上一轮查价: {st.get('last_cycle', '还没跑过')}")
    print(f"tripcom-mcp: {'✅' if trip_healthy() else '❌ 没响应'}")
    if st.get("last_error"):
        print(f"⚠️ {st['last_error']}")
    wl = watchlist.load()
    for e in wl["entries"]:
        r = st.get("entries", {}).get(e["id"], {})
        b = r.get("best")
        mark = "⏸" if not e["enabled"] else ("🔥" if b and e["max_price"] and b["price"] <= e["max_price"] else "·")
        print(f" {mark} {e['origin']}→{e['destination']} {e['from']}~{e['to']} 理想价 {e['max_price']}  "
              + (f"当前最低 A${b['price']} ({b['date']} {b['airlines']})" if b else r.get("error", "暂无结果")))


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--once":
        check_once(verbose=True)
    elif arg == "--health":
        health()
    elif arg == "--test-push":
        push("✈️ 机票盯价测试推送", "收到这条说明手机推送配好了。", priority="default")
        print("已发送")
    else:
        main_loop()
