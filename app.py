from flask import Flask, render_template, request, make_response
import requests, warnings, time, json, urllib.parse, os, re, tempfile
from datetime import datetime, timedelta
from collections import defaultdict
warnings.filterwarnings("ignore", category=DeprecationWarning)
app = Flask(__name__)
app.config["TEMPLATES_AUTO_RELOAD"] = True
CACHE = {}
CACHE_TTL = 300
LIVE_TTL = 60
COOKIE_NAME = "vatsim_prefs"
COOKIE_MAX_AGE = 365 * 24 * 3600
NAMES_DB_PATH = os.path.join(tempfile.gettempdir(), "vatsim_dashboard_names.json")

def load_names_db():
    try:
        if os.path.exists(NAMES_DB_PATH):
            with open(NAMES_DB_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
                if isinstance(d, dict):
                    return {str(k): str(v) for k, v in d.items() if v}
    except Exception:
        pass
    return {}

KNOWN_NAMES = load_names_db()
_LAST_NAMES_SAVE = 0.0

def save_names_db(force=False):
    global _LAST_NAMES_SAVE
    now = time.time()
    if not force and (now - _LAST_NAMES_SAVE < 30):
        return
    try:
        with open(NAMES_DB_PATH, "w", encoding="utf-8") as f:
            json.dump(KNOWN_NAMES, f, ensure_ascii=False)
        _LAST_NAMES_SAVE = now
    except Exception:
        pass

def clean_person_name(raw_name, cid="", strip_icao=False):
    if not raw_name:
        return None
    ns = str(raw_name).strip()
    if strip_icao:
        cleaned = re.sub(r"\s+[A-Z]{4}$", "", ns).strip()
        if len(cleaned) >= 2:
            ns = cleaned
    if not ns or ns.isdigit() or re.fullmatch(r"[\d\s_\-]+", ns):
        return None
    if ns.lower() in ("none", "null", "unknown", str(cid).lower()):
        return None
    return ns

def read_prefs_cookie(req):
    raw = req.cookies.get(COOKIE_NAME)
    if not raw:
        return {"default_cid": "", "last_cid": "", "mode": "rolling", "sort": "hours", "profiles": [], "cid_cfg": {}}
    try:
        decoded = urllib.parse.unquote(raw)
        data = json.loads(decoded)
        if not isinstance(data, dict):
            raise ValueError()
        data.setdefault("default_cid", "")
        data.setdefault("last_cid", "")
        data.setdefault("mode", "rolling")
        data.setdefault("sort", "hours")
        data.setdefault("profiles", [])
        data.setdefault("cid_cfg", {})
        return data
    except Exception:
        return {"default_cid": "", "last_cid": "", "mode": "rolling", "sort": "hours", "profiles": [], "cid_cfg": {}}

def clear_cid_cache(cid):
    prefix_tuple = (f"member:{cid}", f"noname:{cid}", f"live:{cid}", f"sessions:{cid}:")
    for k in list(CACHE.keys()):
        if k in prefix_tuple[:3] or k.startswith(prefix_tuple[3]):
            del CACHE[k]
    CACHE.pop("live:feed_all", None)
MODE_LABELS = {
    "rolling": "Rolling 3M",
    "rolling2": "Rolling 2M",
    "h1": "H1", "h2": "H2",
    "q1": "Q1", "q2": "Q2", "q3": "Q3", "q4": "Q4",
}

def cache_get(k):
    e = CACHE.get(k)
    if not e: return None
    ttl = LIVE_TTL if k.startswith("live:") else CACHE_TTL
    if time.time() - e["t"] > ttl:
        del CACHE[k]; return None
    return e["data"]
def cache_set(k, d): CACHE[k] = {"t": time.time(), "data": d}

RATING_MAP = {
    -1: "INA", 0: "SUS", 1: "OBS", 2: "S1", 3: "S2", 4: "S3",
    5: "C1", 6: "C2", 7: "C3", 8: "I1", 9: "I2", 10: "I3", 11: "SUP", 12: "ADM"
}

POSITION_CONFIG = {
    "CTR": {"name": "Center / Radar", "icon": "📡", "color": "#3b82f6", "order": 1},
    "APP": {"name": "Approach / Departure", "icon": "🛬", "color": "#06b6d4", "order": 2},
    "TWR": {"name": "Tower", "icon": "🗼", "color": "#22c55e", "order": 3},
    "GND": {"name": "Ground", "icon": "🚜", "color": "#f59e0b", "order": 4},
    "DEL": {"name": "Delivery", "icon": "📋", "color": "#a855f7", "order": 5},
    "FSS": {"name": "Flight Service", "icon": "📻", "color": "#ec4899", "order": 6},
}

def classify_position(callsign):
    cs = callsign.upper().strip()
    parts = cs.split("_")
    for part in reversed(parts):
        if part in ("DEL", "CD", "CLEARANCE"): return "DEL"
        if part in ("GND", "GROUND", "RAMP", "APRON", "TAX", "TAXI"): return "GND"
        if part in ("TWR", "TOWER", "AIR"): return "TWR"
        if part in ("APP", "DEP", "APPROACH", "DEPARTURE", "DIR", "DIRECTOR", "RAD", "FIN", "FINAL", "ARR", "ARRIVAL", "TMA"): return "APP"
        if part in ("CTR", "CENTER", "CENTRE", "ACC", "RADAR", "ENR", "CONTROL", "AREA"): return "CTR"
        if part in ("FSS", "RDO", "RADIO", "INFO", "INFORMATION", "OCN", "OCEANIC"): return "FSS"
    if "_DEL" in cs or "_CD" in cs: return "DEL"
    if "_GND" in cs or "_RAMP" in cs: return "GND"
    if "_TWR" in cs: return "TWR"
    if "_APP" in cs or "_DEP" in cs or "_DIR" in cs or "_FIN" in cs: return "APP"
    if "_CTR" in cs or "_ACC" in cs or "EDYY" in cs or "LON_" in cs: return "CTR"
    if "_FSS" in cs or "_RDO" in cs: return "FSS"
    return "CTR" if ("CTR" in cs or "ACC" in cs) else "APP" if ("APP" in cs or "DEP" in cs) else "TWR" if "TWR" in cs else "GND" if "GND" in cs else "OTHER"

def fetch_member_info(cid):
    k = f"member:{cid}"
    c = cache_get(k)
    if c is not None: return c
    info = {"name": None, "rating": None, "rating_code": "", "division": None, "subdivision": None}
    headers = {"Accept": "application/json"}
    api_key = os.environ.get("VATSIM_API_KEY", "").strip()
    if api_key:
        headers["X-API-Key"] = api_key
    try:
        r = requests.get(f"https://api.vatsim.net/v2/members/{cid}", headers=headers, timeout=8)
        if r.status_code == 200:
            j = r.json()
            rtg = j.get("rating", 0)
            info["rating"] = rtg
            info["rating_code"] = RATING_MAP.get(rtg, "")
            info["division"] = j.get("division_id")
            info["subdivision"] = j.get("subdivision_id")
            first = str(j.get("name_first") or "").strip()
            last = str(j.get("name_last") or "").strip()
            combined = f"{first} {last}".strip() if (first or last) else ""
            raw_name = j.get("name") or j.get("full_name") or combined
            cn = clean_person_name(raw_name, cid)
            if cn:
                info["name"] = cn
                KNOWN_NAMES[str(cid)] = cn
                save_names_db()
    except Exception:
        pass
    cache_set(k, info)
    return info

def get_vatsim_live_feed():
    c = cache_get("live:feed_all")
    if c is not None:
        return c
    feed = {"controllers_by_cid": {}}
    try:
        r = requests.get("https://data.vatsim.net/v3/vatsim-data.json", timeout=8)
        if r.status_code == 200:
            j = r.json()
            new_names = False
            for section, strip_ic in (("prefiles", True), ("pilots", True), ("atis", False), ("controllers", False)):
                for item in j.get(section, []):
                    icid = str(item.get("cid", "")).strip()
                    if not icid:
                        continue
                    cn = clean_person_name(item.get("name"), icid, strip_icao=strip_ic)
                    if cn and KNOWN_NAMES.get(icid) != cn:
                        KNOWN_NAMES[icid] = cn
                        new_names = True
                    if section == "controllers":
                        feed["controllers_by_cid"][icid] = {
                            "online": True,
                            "callsign": item.get("callsign"),
                            "frequency": item.get("frequency"),
                            "name": cn
                        }
            if new_names:
                save_names_db()
    except Exception:
        pass
    cache_set("live:feed_all", feed)
    return feed

def fetch_live_status(cid):
    feed = get_vatsim_live_feed()
    c_ = feed.get("controllers_by_cid", {}).get(str(cid))
    if c_:
        return c_
    return {"online": False, "name": KNOWN_NAMES.get(str(cid))}

def fetch_vatusa_name(cid):
    try:
        r = requests.get(f"https://api.vatusa.net/v2/user/{cid}", headers={"Accept": "application/json"}, timeout=4)
        if r.status_code == 200:
            d = r.json().get("data", {})
            if isinstance(d, dict):
                fn = str(d.get("fname") or "").strip()
                ln = str(d.get("lname") or "").strip()
                cn = clean_person_name(f"{fn} {ln}".strip(), cid)
                if cn:
                    KNOWN_NAMES[str(cid)] = cn
                    save_names_db(force=True)
                    return cn
    except Exception:
        pass
    return None

def resolve_member_name(cid, member_info=None, live_status=None):
    scid = str(cid).strip()
    if not scid.isdigit():
        return None
    if live_status and live_status.get("name"):
        return live_status["name"]
    if member_info and member_info.get("name"):
        return member_info["name"]
    get_vatsim_live_feed()
    if scid in KNOWN_NAMES:
        return KNOWN_NAMES[scid]
    if cache_get(f"noname:{scid}") is not None:
        return None
    vn = fetch_vatusa_name(scid)
    if vn:
        return vn
    if member_info is None:
        mi = fetch_member_info(scid)
        if mi.get("name"):
            return mi["name"]
    cache_set(f"noname:{scid}", True)
    return None

def enrich_saved_profiles(profiles):
    changed = False
    out = []
    for p in profiles:
        if not isinstance(p, dict) or not str(p.get("cid", "")).isdigit():
            continue
        p = dict(p)
        pcid = str(p["cid"])
        if not p.get("name"):
            nm = KNOWN_NAMES.get(pcid) or resolve_member_name(pcid)
            if nm:
                p["name"] = nm
                changed = True
        elif pcid not in KNOWN_NAMES and clean_person_name(p.get("name"), pcid):
            KNOWN_NAMES[pcid] = p["name"]
        out.append(p)
    return out, changed

def fetch_sessions(cid, start_date):
    k = f"sessions:{cid}:{start_date}"
    c = cache_get(k)
    if c is not None: return c
    try:
        r = requests.get(f"https://api.vatsim.net/api/ratings/{cid}/atcsessions/?start={start_date}", headers={'Accept':'application/json'}, timeout=15)
        if r.status_code != 200: return {"error": r.status_code, "results": []}
        d = {"error": None, "results": r.json().get("results", [])}
        cache_set(k, d); return d
    except Exception:
        return {"error": 500, "results": []}

def format_hhmm(m):
    t = int(round(m)); return f"{t//60:02d}:{t%60:02d}"

def calc_streaks(daily, today):
    active = sorted([d for d, m in daily.items() if m > 0])
    if not active: return {"current": 0, "best": 0, "longest_break": 0}
    best = cur = 1
    for i in range(1, len(active)):
        if (active[i] - active[i-1]).days == 1: cur += 1; best = max(best, cur)
        else: cur = 1
    aset = set(active); current = 0
    chk = today if today in aset else today - timedelta(days=1)
    while chk in aset: current += 1; chk -= timedelta(days=1)
    lb = 0
    for i in range(1, len(active)):
        g = (active[i] - active[i-1]).days - 1
        if g > lb: lb = g
    return {"current": current, "best": best, "longest_break": lb}

def build_heatmap(all_sessions, period_start=None, period_end=None):
    today = datetime.utcnow().date(); start = today - timedelta(days=364)
    daily = defaultdict(float)
    daily_sessions = defaultdict(list)
    for s in all_sessions:
        d = s["start_dt"].date()
        if start <= d <= today:
            m = float(s.get("minutes_on_callsign", 0))
            daily[d] += m
            daily_sessions[d].append({"callsign": s.get("callsign","?"), "hhmm": format_hhmm(m)})
    max_min = max(daily.values()) if daily else 0
    grid_start = start - timedelta(days=start.weekday())
    weeks = []; current = grid_start; month_labels = []; last_month = None
    while current <= today:
        week = []; wf = None
        for _ in range(7):
            if start <= current <= today:
                m = daily.get(current, 0)
                if m == 0: lvl = 0
                else:
                    r = m / max_min if max_min else 0
                    lvl = 4 if r >= 0.75 else 3 if r >= 0.5 else 2 if r >= 0.25 else 1
                in_period = bool(period_start and period_end and period_start <= current <= period_end)
                week.append({
                    "date": current.strftime("%Y-%m-%d"),
                    "date_pretty": current.strftime("%b %d, %Y"),
                    "hhmm": format_hhmm(m),
                    "minutes": m,
                    "level": lvl,
                    "in_range": True,
                    "in_period": in_period,
                    "sessions": daily_sessions.get(current, [])
                })
                if wf is None: wf = current
            else:
                week.append({"in_range": False, "level": -1, "in_period": False})
            current += timedelta(days=1)
        if wf:
            mn = wf.strftime("%b")
            if mn != last_month:
                month_labels.append({"col": len(weeks), "label": mn}); last_month = mn
        weeks.append(week)
    tm = sum(daily.values()); ad = sum(1 for v in daily.values() if v > 0)
    st = calc_streaks(daily, today)
    return {"weeks": weeks, "month_labels": month_labels, "total_hhmm": format_hhmm(tm),
            "active_days": ad, "current_streak": st["current"], "best_streak": st["best"],
            "longest_break": st["longest_break"], "has_data": tm > 0}

def calc_streak_level(streak_days):
    if streak_days >= 30:
        return {
            "level": 5,
            "name": "VATSIM Legend",
            "icon": "👑",
            "title": "VATSIM Legend",
            "color": "#eab308",
            "glow_class": "streak-lvl-5",
            "badge_class": "streak-badge-5",
            "next_threshold": None,
            "next_name": "Max Rank Reached",
            "days_to_next": 0,
            "pct_to_next": 100,
            "msg": f"👑 {streak_days} days streak! You are an absolute legend on the VATSIM network!"
        }
    elif streak_days >= 14:
        prev_t = 14; next_t = 30
        pct = min(100, max(0, round((streak_days - prev_t) / (next_t - prev_t) * 100)))
        return {
            "level": 4,
            "name": "Unstoppable",
            "icon": "💎",
            "title": "Radar Veteran",
            "color": "#8b5cf6",
            "glow_class": "streak-lvl-4",
            "badge_class": "streak-badge-4",
            "next_threshold": 30,
            "next_name": "VATSIM Legend (30d)",
            "days_to_next": 30 - streak_days,
            "pct_to_next": pct,
            "msg": f"💎 {streak_days} days streak! Unstoppable radar presence."
        }
    elif streak_days >= 7:
        prev_t = 7; next_t = 14
        pct = min(100, max(0, round((streak_days - prev_t) / (next_t - prev_t) * 100)))
        return {
            "level": 3,
            "name": "On Fire",
            "icon": "🔥",
            "title": "Streak Master",
            "color": "#ef4444",
            "glow_class": "streak-lvl-3",
            "badge_class": "streak-badge-3",
            "next_threshold": 14,
            "next_name": "Radar Veteran (14d)",
            "days_to_next": 14 - streak_days,
            "pct_to_next": pct,
            "msg": f"🔥 {streak_days} days streak! The frequencies are blazing hot."
        }
    elif streak_days >= 3:
        prev_t = 3; next_t = 7
        pct = min(100, max(0, round((streak_days - prev_t) / (next_t - prev_t) * 100)))
        return {
            "level": 2,
            "name": "Heating Up",
            "icon": "⚡",
            "title": "Dedicated Controller",
            "color": "#f59e0b",
            "glow_class": "streak-lvl-2",
            "badge_class": "streak-badge-2",
            "next_threshold": 7,
            "next_name": "Streak Master (7d)",
            "days_to_next": 7 - streak_days,
            "pct_to_next": pct,
            "msg": f"⚡ {streak_days} days in a row! Solid momentum building up."
        }
    elif streak_days >= 1:
        prev_t = 1; next_t = 3
        pct = min(100, max(0, round((streak_days - prev_t) / (next_t - prev_t) * 100)))
        return {
            "level": 1,
            "name": "Warming Up",
            "icon": "🌱",
            "title": "Active Controller",
            "color": "#10b981",
            "glow_class": "streak-lvl-1",
            "badge_class": "streak-badge-1",
            "next_threshold": 3,
            "next_name": "Heating Up (3d)",
            "days_to_next": 3 - streak_days,
            "pct_to_next": pct,
            "msg": f"🌱 {streak_days} day streak started! Keep it going tomorrow."
        }
    else:
        return {
            "level": 0,
            "name": "Cold Start",
            "icon": "💤",
            "title": "Inactive",
            "color": "#64748b",
            "glow_class": "streak-lvl-0",
            "badge_class": "streak-badge-0",
            "next_threshold": 1,
            "next_name": "Warming Up (1d)",
            "days_to_next": 1,
            "pct_to_next": 0,
            "msg": "No active streak. Open a station today to ignite your streak!"
        }

GROUPS = {
    "VATSIM Germany": {"prefixes": ("ED",), "min_hours": 3, "flags": ["de"]},
    "TRvACC": {"prefixes": ("ANK","IST","LT"), "min_hours": 3, "flags": ["tr"]},
    "VATSIM Egyptian vACC": {"prefixes": ("HE",), "min_hours": 3, "visiting_min_hours": 2, "verified_note": "Verified 8.12.2026", "flags": ["eg"]},
    "Latvia vACC": {"prefixes": ("EV",), "min_hours": 3, "flags": ["lv"]},
    "Arabian vACC": {"prefixes": ("OO","OM"), "min_hours": 3, "flags": ["ae","om"]},
    "Saudi Arabia vACC": {"prefixes": ("OE",), "min_hours": 3, "flags": ["sa"]},
    "VACC Czechia": {"prefixes": ("LK",), "min_hours": 3, "flags": ["cz"]},
    "vACC Slovakia": {"prefixes": ("LZ",), "min_hours": 3, "flags": ["sk"]},
    "Maghreb vACC": {"prefixes": ("GM","DA","DT"), "min_hours": 3, "flags": ["ma","dz","tn"]},
    "Khaleej vACC": {"prefixes": ("OT","OB"), "min_hours": 3, "flags": ["qa","bh"]},
    "VATSSA": {"prefixes": ("FA","FI","FM","FQ","FV","FB","FY","FN","FL","FW","HT","HB","HR","FZ","FC","HK","DG","DB","DU","GK","GI","GV","DR","FT","FS"), "min_hours": 3, "flags": ["za"]},
    "vZMA ARTCC": {"prefixes": ("TPA","RSW","PBI","MIA"), "min_hours": 3, "flags": ["us"]},
    "Atlanta ARTCC": {"prefixes": ("CLT","ATL"), "min_hours": 3, "flags": ["us"]},
    "VATSIM North East Africa": {"prefixes": ("HS","HJ","HA","HH","HC","HD"), "min_hours": 3, "flags": ["sd"]},
    "VATITA": {"prefixes": ("LI",), "min_hours": 3, "flags": ["it"]},
    "Polish vACC": {"prefixes": ("EP",), "min_hours": 3, "flags": ["pl"]},
    "Romanian vACC": {"prefixes": ("LR","LU"), "min_hours": 3, "flags": ["ro","md"]},
    "Bulgarian vACC": {"prefixes": ("LB",), "min_hours": 3, "flags": ["bg"]},
    "BELUX vACC": {"prefixes": ("EB","EL"), "min_hours": 3, "flags": ["be","lu"]},
    "Lithuania vACC": {"prefixes": ("EY",), "min_hours": 3, "flags": ["lt"]},
    "Iraq & Kuwait": {"prefixes": ("OK","OR"), "min_hours": 3, "flags": ["iq","kw"]},
    "VATAdria": {"prefixes": ("ADR","LJ","LQ","LD","LY","LW","LA"), "min_hours": 3, "flags": ["si"]},
    "vACC Hungary": {"prefixes": ("LH",), "min_hours": 3, "flags": ["hu"]},
    "vACC Austria": {"prefixes": ("LO",), "min_hours": 3, "flags": ["at"]},
    "Spain vACC": {"prefixes": ("LE",), "min_hours": 3, "flags": ["es"]},
    "VATSIM Scandinavia": {"prefixes": ("BI","EK","EN","EF","ES"), "min_hours": 3, "flags": ["se"]},
    "VATSIM UK": {"prefixes": ("EG","THAMES","LON","ESSEX"), "min_hours": 3, "flags": ["gb"]},
    "VATéir": {"prefixes": ("EI",), "min_hours": 3, "flags": ["ie"]},
    "French vACC": {"prefixes": ("LF",), "min_hours": 3, "flags": ["fr"]},
    "vACC Switzerland": {"prefixes": ("LS",), "min_hours": 3, "flags": ["ch"]},
    "Portugal vACC": {"prefixes": ("LP",), "min_hours": 3, "flags": ["pt"]},
    "Hellenic vACC": {"prefixes": ("LG",), "min_hours": 3, "flags": ["gr"]},
    "vACC Estonia": {"prefixes": ("EE",), "min_hours": 3, "flags": ["ee"]},
    "Dutch vACC": {"prefixes": ("EH",), "min_hours": 3, "flags": ["nl"]},
    "VATSIM Iran": {"prefixes": ("TEH","OI"), "min_hours": 3, "flags": ["ir"]},
    "Caucasus ACC": {"prefixes": ("UB","UD","UG","UR"), "min_hours": 3, "flags": ["az"]},
    "vACC Ukraine": {"prefixes": ("UK",), "min_hours": 3, "flags": ["ua"]},
    "vACC-THA": {"prefixes": ("VT",), "min_hours": 3, "flags": ["th"]},

}
EDYY_DUTCH = {"EDYY_D_CTR"}
EDYY_BELUX = {"EDYY_N_CTR","EDYY_K_CTR","EDYY_L_CTR","EDYY_O_CTR","EDYY_BRU_CTR","EDYY_BR_CTR","EDYY_O__CTR"}

def classify(cs):
    if cs in EDYY_DUTCH: return "Dutch vACC"
    if cs in EDYY_BELUX: return "BELUX vACC"
    for name, info in GROUPS.items():
        if cs.startswith(info["prefixes"]): return name
    return None

@app.route("/", methods=["GET"])
def home():
    prefs = read_prefs_cookie(request)
    is_shared = request.args.get("shared") == "1"
    is_welcome = request.args.get("welcome") == "1"

    raw_cid = request.args.get("cid")
    if raw_cid is None and not is_welcome:
        auto_cid = (prefs.get("default_cid") or prefs.get("last_cid") or "").strip()
        if auto_cid.isdigit():
            raw_cid = auto_cid

    cid = raw_cid.strip() if raw_cid is not None else ""

    if "sort" in request.args or is_shared:
        sort_by = request.args.get("sort", "hours")
    else:
        sort_by = prefs.get("sort", "hours")
    if sort_by not in ("hours", "last"):
        sort_by = "hours"

    if "mode" in request.args or is_shared:
        mode = request.args.get("mode", "rolling")
    else:
        mode = prefs.get("mode", "rolling")

    saved_cid_cfg = prefs.get("cid_cfg", {}).get(cid, {}) if (cid and not is_shared) else {}

    if "exclude" in request.args or is_shared:
        excluded = set(filter(None, request.args.get("exclude", "").split("|")))
    else:
        excluded = set(filter(None, saved_cid_cfg.get("excluded", [])))

    if "home" in request.args or is_shared:
        home_override = request.args.get("home", "").strip()
    else:
        home_override = str(saved_cid_cfg.get("home", "")).strip()

    if "pin" in request.args or is_shared:
        pinned = set(filter(None, request.args.get("pin", "").split("|")))
    else:
        pinned = set(filter(None, saved_cid_cfg.get("pinned", [])))

    if cid and cid.isdigit() and request.args.get("refresh") == "1":
        clear_cid_cache(cid)

    cy = datetime.now().year; cm = datetime.now().month
    available_periods = ["h1"]
    if cm >= 7: available_periods.append("h2")
    available_quarters = ["q1"]
    if cm >= 4: available_quarters.append("q2")
    if cm >= 7: available_quarters.append("q3")
    if cm >= 10: available_quarters.append("q4")
    available_modes = ["rolling", "rolling2"] + available_periods + available_quarters
    if mode not in available_modes: mode = "rolling"
    mode_label = MODE_LABELS.get(mode, mode.upper())

    if mode == "h1": since, until = datetime(cy,1,1), datetime(cy,6,30,23,59,59)
    elif mode == "h2": since, until = datetime(cy,7,1), datetime(cy,12,31,23,59,59)
    elif mode == "q1": since, until = datetime(cy,1,1), datetime(cy,3,31,23,59,59)
    elif mode == "q2": since, until = datetime(cy,4,1), datetime(cy,6,30,23,59,59)
    elif mode == "q3": since, until = datetime(cy,7,1), datetime(cy,9,30,23,59,59)
    elif mode == "q4": since, until = datetime(cy,10,1), datetime(cy,12,31,23,59,59)
    elif mode == "rolling2": since, until = datetime.now() - timedelta(days=61), datetime.now()
    else: since, until = datetime.now() - timedelta(weeks=13), datetime.now()
    now_dt = datetime.now()
    period_countdown = None
    if mode not in ("rolling", "rolling2"):
        total_days = (until.date() - since.date()).days + 1
        days_left = max(0, (until.date() - now_dt.date()).days)
        days_elapsed = max(0, total_days - days_left)
        pct_elapsed = round(days_elapsed / total_days * 100, 1) if total_days else 0
        period_countdown = {"label": mode.upper(),"end_date": until.strftime("%b %d, %Y"),"days_left": days_left,"total_days": total_days,"days_elapsed": days_elapsed,"pct_elapsed": pct_elapsed,"is_over": now_dt > until}

    def render_error(err_text):
        enriched_profiles, prof_changed = enrich_saved_profiles(prefs.get("profiles", []))
        prefs["profiles"] = enriched_profiles
        empty_heatmap = {"weeks": [], "month_labels": [], "total_hhmm": "00:00", "active_days": 0, "current_streak": 0, "best_streak": 0, "longest_break": 0, "has_data": False}
        empty_period = {"has_data": False, "total_hhmm": "00:00", "home_name": None, "home_flags": [], "home_hhmm": "00:00", "visiting_hhmm": "00:00", "home_minutes": 0, "visiting_minutes": 0, "home_pct": 0, "visiting_pct": 0, "sessions_count": 0, "home_meets_50": False, "home_buffer_hhmm": "00:00", "home_need_hhmm": "00:00", "is_manual": False}
        resp_err = make_response(render_template(
            "index.html",
            active_cid=cid if not err_text else "",
            sort_by=sort_by,
            results=[],
            request=request,
            mode=mode,
            mode_label=mode_label,
            available_quarters=available_quarters,
            available_periods=available_periods,
            pilot_name=None,
            member_info={"rating_code": "", "division": None, "subdivision": None},
            live_status={"online": False, "name": None},
            fulfilled_count=0,
            not_fulfilled_count=0,
            top_callsigns=[],
            all_callsigns=[],
            position_breakdown=[],
            period_stats=empty_period,
            goal_calc=None,
            heatmap=empty_heatmap,
            streak_info=calc_streak_level(0),
            all_fulfilled=False,
            excluded=excluded,
            pinned=pinned,
            saved_profiles=enriched_profiles,
            default_cid=prefs.get("default_cid", ""),
            period_countdown=period_countdown,
            selectable_homes=[],
            home_override=home_override,
            error_message=err_text
        ))
        if prof_changed and not is_shared:
            encoded_cookie = urllib.parse.quote(json.dumps(prefs, separators=(",", ":")), safe="")
            resp_err.set_cookie(COOKIE_NAME, encoded_cookie, max_age=COOKIE_MAX_AGE, path="/", samesite="Lax")
        return resp_err

    if raw_cid is None:
        return render_error(None)

    if not cid or not cid.isdigit():
        return render_error("Invalid CID")

    member_info = fetch_member_info(cid)
    live_status = fetch_live_status(cid)
    existing_prof_name = next((p.get("name") for p in prefs.get("profiles", []) if isinstance(p, dict) and str(p.get("cid")) == cid and p.get("name")), None)
    pilot_name = resolve_member_name(cid, member_info=member_info, live_status=live_status) or clean_person_name(existing_prof_name, cid)

    start_date = (datetime.now() - timedelta(days=548)).strftime("%Y-%m-%d")
    sr = fetch_sessions(cid, start_date)
    if sr.get("error"):
        if sr["error"] in (404, 400, 422):
            return render_error("Invalid CID")
        return render_error("VATSIM API Error")
    all_sessions = []
    for s in sr["results"]:
        s = dict(s); s["start_dt"] = datetime.fromisoformat(s["start"]); all_sessions.append(s)
    filtered_data = [s for s in all_sessions if since <= s["start_dt"] <= until]
    callsign_stats = defaultdict(lambda: {"minutes": 0, "sessions": 0})
    group_callsigns = defaultdict(lambda: defaultdict(lambda: {"minutes": 0, "sessions": 0}))
    pos_minutes = defaultdict(float)
    pos_sessions = defaultdict(int)

    for s in filtered_data:
        cs = s.get("callsign", "UNKNOWN").upper()
        mins = float(s.get("minutes_on_callsign", 0))
        callsign_stats[cs]["minutes"] += mins
        callsign_stats[cs]["sessions"] += 1
        pos = classify_position(cs)
        pos_minutes[pos] += mins
        pos_sessions[pos] += 1
        n = classify(cs)
        if n:
            group_callsigns[n][cs]["minutes"] += mins
            group_callsigns[n][cs]["sessions"] += 1

    total_pos_minutes = sum(pos_minutes.values())
    position_breakdown = []
    for code, cfg in sorted(POSITION_CONFIG.items(), key=lambda x: x[1]["order"]):
        mins = pos_minutes.get(code, 0)
        if mins > 0:
            pct = round(mins / total_pos_minutes * 100, 1) if total_pos_minutes else 0
            position_breakdown.append({
                "code": code,
                "name": cfg["name"],
                "icon": cfg["icon"],
                "color": cfg["color"],
                "minutes": mins,
                "hours_hhmm": format_hhmm(mins),
                "percent": pct,
                "sessions": pos_sessions.get(code, 0)
            })

    all_callsigns = []
    for c, st in callsign_stats.items():
        pos = classify_position(c)
        all_callsigns.append({
            "callsign": c,
            "position": pos,
            "pos_color": POSITION_CONFIG.get(pos, {}).get("color", "#64748b"),
            "minutes": st["minutes"],
            "hours_hhmm": format_hhmm(st["minutes"]),
            "sessions": st["sessions"]
        })
    all_callsigns.sort(key=lambda x: x["minutes"], reverse=True)
    top_callsigns = all_callsigns[:5]

    totals = {k: 0 for k in GROUPS}; active_groups = set()
    for s in all_sessions:
        n = classify(s.get("callsign","").upper())
        if n: active_groups.add(n)
    for s in filtered_data:
        n = classify(s.get("callsign","").upper())
        if n and n not in excluded:
            totals[n] += float(s.get("minutes_on_callsign", 0))
    total_all_minutes = sum(totals.values())
    home_name = None; home_minutes = 0
    if home_override and home_override in GROUPS and home_override in active_groups and home_override not in excluded:
        home_name = home_override; home_minutes = totals[home_override]; home_is_manual = True
    else:
        if totals:
            home_name = max(totals, key=lambda k: totals[k]); home_minutes = totals[home_name]
            if home_minutes == 0: home_name = None
        home_is_manual = False
    selectable_homes = sorted([n for n in active_groups if n not in excluded])
    visiting_minutes = total_all_minutes - home_minutes
    home_meets_50 = home_minutes >= visiting_minutes and total_all_minutes > 0
    home_buffer = max(home_minutes - visiting_minutes, 0)
    home_need = max(visiting_minutes - home_minutes, 0)
    home_flags = GROUPS[home_name]["flags"] if home_name and home_name in GROUPS else []
    home_pct = round(home_minutes / total_all_minutes * 100, 1) if total_all_minutes > 0 else 0
    visiting_pct = round(visiting_minutes / total_all_minutes * 100, 1) if total_all_minutes > 0 else 0
    period_stats = {"total_hhmm": format_hhmm(total_all_minutes), "home_name": home_name,
                    "home_flags": home_flags, "home_hhmm": format_hhmm(home_minutes),
                    "visiting_hhmm": format_hhmm(visiting_minutes),
                    "home_minutes": round(home_minutes, 1), "visiting_minutes": round(visiting_minutes, 1),
                    "home_pct": home_pct,
                    "visiting_pct": visiting_pct, "sessions_count": len(filtered_data),
                    "home_meets_50": home_meets_50,
                    "home_buffer_hhmm": format_hhmm(home_buffer), "home_need_hhmm": format_hhmm(home_need),
                    "has_data": total_all_minutes > 0, "is_manual": home_is_manual}
    def get_effective_min_hours(div_name):
        g = GROUPS[div_name]
        if div_name != home_name and "visiting_min_hours" in g:
            return g["visiting_min_hours"]
        return g["min_hours"]

    goal_calc = None
    if total_all_minutes > 0 and home_name:
        home_req_min = get_effective_min_hours(home_name) * 60
        visiting_divs = {name: totals[name] for name in active_groups if name != home_name and name not in excluded}
        visiting_need = sum(max(0, get_effective_min_hours(vn) * 60 - m) for vn, m in visiting_divs.items())
        home_min_need = max(0, home_req_min - home_minutes)
        future_visiting = sum(max(m, get_effective_min_hours(vn) * 60) for vn, m in visiting_divs.items())
        home_for_50_total = max(0, future_visiting - home_minutes)
        home_add_total = max(home_min_need, home_for_50_total)
        home_50_now = max(0, visiting_minutes - home_minutes)
        visiting_afford = max(0, home_minutes - future_visiting) if (home_add_total == 0 and visiting_need == 0) else 0
        final_needed = home_add_total + visiting_need
        goal_calc = {"needed_min": final_needed,"needed_hhmm": format_hhmm(final_needed),"home_50_now_hhmm": format_hhmm(home_50_now),"home_min_need_hhmm": format_hhmm(home_min_need),"visiting_need_hhmm": format_hhmm(visiting_need),"home_for_50_total_hhmm": format_hhmm(home_for_50_total),"home_add_total_hhmm": format_hhmm(home_add_total),"visiting_afford_hhmm": format_hhmm(visiting_afford),"visiting_afford_min": visiting_afford}
    def future_expiry(sessions, name, min_hours):
        if mode == "rolling":
            window = timedelta(weeks=13)
        elif mode == "rolling2":
            window = timedelta(days=61)
        else:
            return "Half/Quarter mode"
        rel = [s for s in sessions if classify(s["callsign"].upper()) == name]
        times = [(s["start_dt"].date(), float(s["minutes_on_callsign"])) for s in rel]
        td = datetime.utcnow().date(); ed = td + timedelta(weeks=52)
        ct = sum(m for d, m in times if td - window <= d <= td)
        if ct / 60 < min_hours: return "Not fulfilled"
        cd = td
        while cd <= ed:
            ws = cd - window
            tm = sum(m for d, m in times if ws <= d <= cd)
            if tm / 60 < min_hours: return cd.strftime("%Y-%m-%d")
            cd += timedelta(days=1)
        return "Will not expire"
    def callsigns_for(name):
        items = []
        for c, st in group_callsigns[name].items():
            pos = classify_position(c)
            items.append({
                "callsign": c,
                "position": pos,
                "pos_color": POSITION_CONFIG.get(pos, {}).get("color", "#64748b"),
                "minutes": st["minutes"],
                "hours_hhmm": format_hhmm(st["minutes"]),
                "sessions": st["sessions"]
            })
        items.sort(key=lambda x: x["minutes"], reverse=True)
        return items
    results = []; fulfilled_count = 0; not_fulfilled_count = 0
    for name, info in GROUPS.items():
        if name not in active_groups or name in excluded: continue
        mins = totals[name]; hours = mins / 60
        pct = (mins / total_all_minutes * 100) if total_all_minutes else 0
        is_home_div = (name == home_name)
        eff_min_hours = get_effective_min_hours(name)
        verified_note = info.get("verified_note") if (not is_home_div and "visiting_min_hours" in info) else None
        st = hours >= eff_min_hours
        if st: fulfilled_count += 1
        else: not_fulfilled_count += 1
        exp = future_expiry(filtered_data, name, eff_min_hours)
        exp_days = None
        if exp not in ("Will not expire", "Not fulfilled", "Half/Quarter mode"):
            try:
                exp_days = (datetime.strptime(exp, "%Y-%m-%d").date() - datetime.utcnow().date()).days
            except Exception:
                exp_days = None
        min_mins = eff_min_hours * 60
        min_pct = min(100.0, round(mins / min_mins * 100, 1)) if min_mins > 0 else 100.0
        missing_hhmm = format_hhmm(max(0, min_mins - mins))
        ld = [s["start_dt"] for s in all_sessions if classify(s.get("callsign","").upper()) == name]
        if ld:
            lc = max(ld); da = (datetime.utcnow() - lc).days; lct = f"{da}d ago" if da > 0 else "Today"
        else: da = 999999; lct = "Never"
        results.append({"name": name, "flags": info["flags"], "minutes": mins,
                        "hours": round(hours,2), "hours_hhmm": format_hhmm(mins),
                        "minimum": eff_min_hours, "minimum_hhmm": format_hhmm(min_mins),
                        "verified_note": verified_note,
                        "min_pct": min_pct, "missing_hhmm": missing_hhmm,
                        "is_home": is_home_div,
                        "is_pinned": (name in pinned),
                        "percent": round(pct,1), "status": st, "expiry": exp,
                        "expiry_days": exp_days,
                        "last_controlled": lct, "last_controlled_days": da,
                        "callsigns": callsigns_for(name)})
    if sort_by == "last":
        results.sort(key=lambda x: (0 if x["is_pinned"] else 1, x["last_controlled_days"]))
    else:
        results.sort(key=lambda x: (0 if x["is_pinned"] else 1, -x["hours"]))

    heatmap = build_heatmap(all_sessions, since.date(), until.date())
    streak_info = calc_streak_level(heatmap["current_streak"])
    all_fulfilled = fulfilled_count > 0 and not_fulfilled_count == 0

    if not is_shared:
        prefs["last_cid"] = cid
        if not prefs.get("default_cid"):
            prefs["default_cid"] = cid
        prefs["mode"] = mode
        prefs["sort"] = sort_by
        other_profiles = [p for p in prefs.get("profiles", []) if isinstance(p, dict) and str(p.get("cid")) != cid]
        other_profiles, _ = enrich_saved_profiles(other_profiles)
        other_profiles.insert(0, {"cid": cid, "name": pilot_name or "", "rating": member_info.get("rating_code", "")})
        prefs["profiles"] = other_profiles[:6]
        cid_cfg_map = prefs.get("cid_cfg", {})
        if not isinstance(cid_cfg_map, dict):
            cid_cfg_map = {}
        cid_cfg_map[cid] = {
            "excluded": sorted(excluded),
            "home": home_override,
            "pinned": sorted(pinned)
        }
        # Keep at most 8 CID configs to ensure cookie stays compact
        if len(cid_cfg_map) > 8:
            keep_cids = {p["cid"] for p in prefs["profiles"]} | {cid}
            cid_cfg_map = {k: v for k, v in cid_cfg_map.items() if k in keep_cids}
        prefs["cid_cfg"] = cid_cfg_map

    resp = make_response(render_template(
        "index.html",
        active_cid=cid,
        sort_by=sort_by,
        results=results,
        request=request,
        mode=mode,
        mode_label=mode_label,
        available_quarters=available_quarters,
        available_periods=available_periods,
        pilot_name=pilot_name,
        member_info=member_info,
        live_status=live_status,
        fulfilled_count=fulfilled_count,
        not_fulfilled_count=not_fulfilled_count,
        top_callsigns=top_callsigns,
        all_callsigns=all_callsigns,
        position_breakdown=position_breakdown,
        period_stats=period_stats,
        goal_calc=goal_calc,
        heatmap=heatmap,
        streak_info=streak_info,
        all_fulfilled=all_fulfilled,
        excluded=excluded,
        pinned=pinned,
        saved_profiles=prefs.get("profiles", []),
        default_cid=prefs.get("default_cid", ""),
        period_countdown=period_countdown,
        selectable_homes=selectable_homes,
        home_override=home_override,
        error_message=None
    ))
    if not is_shared:
        encoded_cookie = urllib.parse.quote(json.dumps(prefs, separators=(",", ":")), safe="")
        resp.set_cookie(COOKIE_NAME, encoded_cookie, max_age=COOKIE_MAX_AGE, path="/", samesite="Lax")
    return resp

if __name__ == "__main__":
    import os
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
