"""关注清单读写。watchlist.json 是唯一数据源，界面和盯梢进程都只读写它。"""

import json
import os
import re
import secrets
import tempfile
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.environ.get("FW_WATCHLIST", os.path.join(HERE, "watchlist.json"))

DEFAULTS = {
    "origin": "",
    "destination": "",
    "from": "",
    "to": "",
    "max_price": None,          # 理想价 AUD，低于等于它才推送
    "max_stops": 1,             # None = 不限
    "allow_self_transfer": False,
    "need_bag": False,          # True = 只算含托运行李的票
    "adults": 1,
    "enabled": True,
    "auto_prepare": False,      # 达标时在 Mac 上自动把下单页第 1 页填好、停在 Next 前等你点
    "exclude": [],              # 不考虑的出发日
    "depart_slots": [],         # 出发时段 morning/afternoon/evening，空 = 不限
    "promo_code": "",           # 占位时在订票页填的优惠码（当天有活动时用）
    "arrive_by": "",            # 最晚到达：YYYY-MM-DDTHH:MM（目的地当地时间），晚于它到的航班不算
    "snipe_at": "",             # 定时盯价：YYYY-MM-DDTHH:MM（悉尼时间），到点前后密集查价、达标立刻加急推送
    # 中转偏好：cheap = 只看最便宜；fast = 越快越好（限总时长/单次等待）；stopover = 在中转城市停留玩一玩
    "transfer_pref": "cheap",
    "max_duration_h": None,     # fast：全程最多几小时（None = 不限）
    "max_layover_h": None,      # fast：每次中转最多等几小时（None = 不限）
    "low_margin": 2,            # 7 天新低推送：要比前低至少便宜多少澳元（0 = 只要更低就推）
    "stopover_city": "",        # stopover：停留城市代码，如 BKK
    "stopover_min_h": 12,       # stopover：至少停几小时
    "stopover_max_h": 48,       # stopover：最多停几小时
    # 票种：oneway = 单程；return = 两地往返的一张票（盯往返总价，回程日固定）。往返是独立的一条航线，
    # 理想价、降价幅度、历史、推送记录都和同路线的单程分开算（见 trip_key）。
    "trip_type": "oneway",
    "return_date": "",          # return：最早回程日 YYYY-MM-DD
    "return_to": "",            # return：最晚回程日。gap 模式下自动 = 最晚出发 + 间隔，不由人填
    # 回程怎么排：gap = 间隔固定（默认，出发和回程差的天数 = 最早回程 − 最早出发，组合数 = 出发天数）；
    # all = 出发日 × 回程日所有组合（备用，组合多、轮得慢）
    "return_mode": "gap",
    "pairs_per_round": None,    # 往返每轮实搜几对；None = 一轮查完（上限 MAX_PAIRS_PER_ROUND，超过就轮流查）
    # 航空公司：airlines_only = 只看这些（行程每一段都得是其中之一）；airlines_exclude = 不坐这些（任何一段是就不算）。
    # 填航司名（如 Scoot、Thai Airways，不分大小写，写一部分也行）或两位代码（如 TR、TG）。
    "airlines_only": [],
    "airlines_exclude": [],
    "note": "",
}
SETTINGS_DEFAULTS = {
    "interval_minutes": 60,
    "passenger_name": "乘机人",   # 推送里提醒你下单时勾选的常用旅客
    "report_hour": 21,              # 每日价格报告的推送时间（悉尼时间，0–23；-1 = 不发）
}

_CODE = re.compile(r"^[A-Z]{3}$")


def _iso(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def normalize(entry):
    e = {**DEFAULTS, **{k: v for k, v in entry.items() if k in DEFAULTS or k == "id"}}
    e["id"] = e.get("id") or secrets.token_hex(3)
    e["origin"] = str(e["origin"]).strip().upper()
    e["destination"] = str(e["destination"]).strip().upper()
    e["to"] = e["to"] or e["from"]
    for k in ("origin", "destination"):
        if not _CODE.match(e[k]):
            raise ValueError(f"{k} 必须是 3 位机场代码，收到 {e[k]!r}")
    d1, d2 = _iso(e["from"]), _iso(e["to"])
    if d2 < d1:
        raise ValueError(f"结束日期 {e['to']} 早于开始日期 {e['from']}")
    if (d2 - d1).days > 40:
        raise ValueError("日期区间最多 41 天（价格日历只覆盖前后 3 周）")
    if e["max_price"] in ("", None):
        e["max_price"] = None
    else:
        e["max_price"] = float(e["max_price"])
    if e["max_stops"] in ("", None, "any"):
        e["max_stops"] = None
    else:
        e["max_stops"] = int(e["max_stops"])
    e["adults"] = max(1, int(e["adults"]))
    for k in ("allow_self_transfer", "need_bag", "enabled", "auto_prepare"):
        e[k] = bool(e[k])
    e["exclude"] = sorted({str(x) for x in e.get("exclude") or []})
    e["depart_slots"] = [s for s in SLOTS if s in (e.get("depart_slots") or [])]
    e["promo_code"] = re.sub(r"\s+", "", str(e.get("promo_code") or ""))[:40]
    snipe = str(e.get("snipe_at") or "").strip()
    if snipe:
        try:
            snipe = datetime.fromisoformat(snipe).strftime("%Y-%m-%dT%H:%M")
        except ValueError:
            raise ValueError(f"定时抢票时间格式不对：{snipe!r}")
    e["snipe_at"] = snipe
    arrive_by = str(e.get("arrive_by") or "").strip()
    if arrive_by:
        try:
            arrive_by = datetime.fromisoformat(arrive_by).strftime("%Y-%m-%dT%H:%M")
        except ValueError:
            raise ValueError(f"最晚到达时间格式不对：{arrive_by!r}")
        if arrive_by[:10] < e["from"]:
            raise ValueError("最晚到达早于最早出发日期")
    e["arrive_by"] = arrive_by

    if e["transfer_pref"] not in TRANSFER_PREFS:
        e["transfer_pref"] = "cheap"
    for k in ("max_duration_h", "max_layover_h"):
        e[k] = None if e[k] in ("", None) else float(e[k])
        if e[k] is not None and e[k] <= 0:
            raise ValueError(f"{k} 必须大于 0")
    try:
        e["low_margin"] = max(0.0, float(e["low_margin"] if e["low_margin"] not in ("", None) else 2))
    except (TypeError, ValueError):
        raise ValueError("新低降幅要填数字（澳元）")
    e["stopover_city"] = str(e["stopover_city"] or "").strip().upper()
    e["stopover_min_h"] = float(e["stopover_min_h"] if e["stopover_min_h"] not in ("", None) else 12)
    e["stopover_max_h"] = float(e["stopover_max_h"] if e["stopover_max_h"] not in ("", None) else 48)
    if e["transfer_pref"] == "stopover":
        if not _CODE.match(e["stopover_city"]):
            raise ValueError(f"中转停留要填停留城市的 3 位代码，收到 {e['stopover_city']!r}")
        if e["stopover_city"] in (e["origin"], e["destination"]):
            raise ValueError("停留城市不能和出发地或目的地相同")
        if not 1 <= e["stopover_min_h"] < e["stopover_max_h"] <= 72:
            raise ValueError("停留时长要在 1–72 小时之间，且最少小于最多")
        if e["snipe_at"]:
            raise ValueError("中转停留每轮要查好几次，做不到每 45 秒一次的定时盯价，请清空定时盯价")
        e["auto_prepare"] = False      # 两张票的组合没法自动备下单页

    for k in ("airlines_only", "airlines_exclude"):
        v = e.get(k) or []
        if isinstance(v, str):
            v = re.split(r"[,，、;；\n]+", v)
        seen, out = set(), []
        for x in v:
            x = str(x).strip()
            if x and x.lower() not in seen:
                seen.add(x.lower())
                out.append(x[:40])
        e[k] = out[:20]
    clash = {x.lower() for x in e["airlines_only"]} & {x.lower() for x in e["airlines_exclude"]}
    if clash:
        raise ValueError(f"同一家航司不能既「只看」又「不坐」：{'、'.join(sorted(clash))}")

    if e["trip_type"] not in TRIP_TYPES:
        e["trip_type"] = "oneway"
    if e["trip_type"] == "return":
        rd = str(e.get("return_date") or "").strip()
        if not rd:
            raise ValueError("往返要填回程日期")
        try:
            rd = _iso(rd).isoformat()
        except ValueError:
            raise ValueError(f"回程日期格式不对：{rd!r}")
        if rd <= e["from"]:
            raise ValueError("回程要晚于去程：最早回程至少是最早出发的第二天")
        if e.get("return_mode") not in RETURN_MODES:
            e["return_mode"] = "gap"
        if e["return_mode"] == "gap":
            rt = (_iso(e["to"]) + (_iso(rd) - _iso(e["from"]))).isoformat()
        else:
            rt = str(e.get("return_to") or "").strip() or rd
        try:
            rt = _iso(rt).isoformat()
        except ValueError:
            raise ValueError(f"最晚回程日期格式不对：{rt!r}")
        if rt < rd:
            raise ValueError("最晚回程早于最早回程，日期填反了")
        if rt < e["to"]:
            raise ValueError("最晚回程早于最晚出发日期")
        if (_iso(rt) - _iso(rd)).days > 40:
            raise ValueError("回程区间最多 41 天")
        if len(return_pairs({**e, "return_date": rd, "return_to": rt}, today=False)) > MAX_RETURN_PAIRS:
            raise ValueError(f"出发日 × 回程日的组合超过 {MAX_RETURN_PAIRS} 个，查一轮太久，请缩小日期区间")
        e["return_to"] = rt
        ppr = e.get("pairs_per_round")
        if ppr in ("", None):
            e["pairs_per_round"] = None
        else:
            try:
                ppr = int(ppr)
            except (TypeError, ValueError):
                raise ValueError("每轮查几对要填整数")
            if not 1 <= ppr <= MAX_PAIRS_PER_ROUND:
                raise ValueError(f"每轮查几对要在 1–{MAX_PAIRS_PER_ROUND} 之间")
            e["pairs_per_round"] = ppr
        if e["transfer_pref"] == "stopover":
            raise ValueError("往返不支持「中转玩一玩」，请改成便宜优先或越快越好")
        e["return_date"] = rd
        e["auto_prepare"] = False      # 下单页第二步选回程没验证过，往返不自动备下单页
    else:
        e["return_date"] = e["return_to"] = ""
    return e


TRANSFER_PREFS = ("cheap", "fast", "stopover")
TRIP_TYPES = ("oneway", "return")
RETURN_MODES = ("gap", "all")


def _airline_hit(token, name, code):
    t = token.strip().lower()
    return bool(t) and (t == (code or "").lower() or t in (name or "").lower())


def airlines_ok(segments, e):
    """segments：[{airline, airline_code}, …]。只看：每段都命中名单；不坐：任何一段命中就不算。"""
    only, excl = e.get("airlines_only") or [], e.get("airlines_exclude") or []
    for s in segments:
        name, code = s.get("airline"), s.get("airline_code")
        if excl and any(_airline_hit(t, name, code) for t in excl):
            return False
        if only and not any(_airline_hit(t, name, code) for t in only):
            return False
    return True


def trip_key(e):
    """统计口径：单程 oneway，往返 return:回程日。历史、7 天新低、推送去重都按 entry_id + 它分开算，
    把一条航线从单程改成往返（或改回程日）后，新旧价格不会混在一起。旧数据没有这个字段 = oneway。"""
    if e.get("trip_type") == "return" and e.get("return_date"):
        rt = e.get("return_to") or e["return_date"]
        if rt == e["return_date"]:
            return f"return:{e['return_date']}"
        return f"return:{e['return_date']}~{rt}" + (":all" if e.get("return_mode") == "all" else "")
    return "oneway"


MAX_RETURN_PAIRS = 60
# 一条往返每轮最多实搜几对：一次约 45 秒，20 对约 15 分钟，云端单次运行上限 25 分钟还要留给其他航线
MAX_PAIRS_PER_ROUND = 20


def return_pairs(e, today=True):
    """往返要实搜的 (出发日, 回程日) 组合，回程不早于出发。today=True 时去掉已过去的出发日。"""
    departs = entry_dates(e) if today else [d.isoformat() for d in _days(e["from"], e["to"])
                                             if d.isoformat() not in (e.get("exclude") or [])]
    if e.get("return_mode", "gap") != "all":
        gap = _iso(e["return_date"]) - _iso(e["from"])
        return [(d, (_iso(d) + gap).isoformat()) for d in departs]
    rets = [d.isoformat() for d in _days(e["return_date"], e.get("return_to") or e["return_date"])]
    return [(d, r) for d in departs for r in rets if r > d]


def _days(a, b):
    d, end = _iso(a), _iso(b)
    while d <= end:
        yield d
        d += timedelta(days=1)

# 同一城市的多个机场：停留城市填城市码，中转记录里是机场码
CITY_AIRPORTS = {
    "BKK": {"BKK", "DMK"}, "KUL": {"KUL", "SZB"}, "TYO": {"NRT", "HND"}, "OSA": {"KIX", "ITM"},
    "SEL": {"ICN", "GMP"}, "SHA": {"PVG", "SHA"}, "BJS": {"PEK", "PKX"}, "TPE": {"TPE", "TSA"},
    "JKT": {"CGK", "HLP"}, "MEL": {"MEL", "AVV"}, "LON": {"LHR", "LGW", "STN", "LTN"},
    "NYC": {"JFK", "EWR", "LGA"}, "PAR": {"CDG", "ORY"}, "ROM": {"FCO", "CIA"}, "MIL": {"MXP", "LIN", "BGY"},
    "WAS": {"IAD", "DCA", "BWI"}, "MOW": {"SVO", "DME", "VKO"}, "IST": {"IST", "SAW"},
}


def city_airports(code):
    return CITY_AIRPORTS.get(code, {code})


# 出发时段：起飞时刻（当地时间）落在 [start, end) 小时内
SLOTS = {"morning": (0, 12), "afternoon": (12, 18), "evening": (18, 24)}


def arrives_in_time(arrive, arrive_by):
    """arrive 形如 '2026-12-07 10:00'（当地时间），arrive_by 为空表示不限。"""
    return not arrive_by or not arrive or arrive.replace(" ", "T")[:16] <= arrive_by


def in_slots(depart, slots):
    """depart 形如 '2026-12-06 16:30'。slots 为空表示不限。"""
    if not slots:
        return True
    hour = int(depart[11:13])
    return any(SLOTS[s][0] <= hour < SLOTS[s][1] for s in slots)


def entry_dates(e):
    d, end = _iso(e["from"]), _iso(e["to"])
    out = []
    while d <= end:
        s = d.isoformat()
        if s not in e["exclude"] and d >= date.today():
            out.append(s)
        d += timedelta(days=1)
    return out


def load():
    try:
        with open(PATH) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    data.setdefault("entries", [])
    data["settings"] = {**SETTINGS_DEFAULTS, **(data.get("settings") or {})}
    return data


def save(data):
    data["entries"] = [normalize(e) for e in data.get("entries", [])]
    data["settings"] = {**SETTINGS_DEFAULTS, **(data.get("settings") or {})}
    data["settings"]["interval_minutes"] = max(30, int(data["settings"]["interval_minutes"]))
    for k in ("auto_hold_enabled", "hold_mode", "check_requested_at"):   # 旧版本遗留的设置
        data["settings"].pop(k, None)
    data["settings"]["passenger_name"] = str(data["settings"]["passenger_name"]).strip() or "乘机人"
    data["settings"]["report_hour"] = max(-1, min(23, int(data["settings"]["report_hour"])))
    data["updated"] = datetime.now().isoformat(timespec="seconds")
    fd, tmp = tempfile.mkstemp(dir=HERE, suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PATH)
    return data


def signature():
    try:
        return os.stat(PATH).st_mtime
    except OSError:
        return 0
