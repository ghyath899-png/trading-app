import os, json, time, subprocess, traceback
from datetime import datetime, timedelta, timezone
import requests

try:
    from zoneinfo import ZoneInfo
    BEIRUT = ZoneInfo("Asia/Beirut")
except Exception:
    BEIRUT = timezone(timedelta(hours=2))

API_KEY = os.environ["TWELVE_API_KEY"]
TG_TOKEN = os.environ["TELEGRAM_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"]

SYMBOL = "XAU/USD"
STATE_FILE = "state.json"
RUN_MINUTES = 55          # الجوب بيشتغل 55 دقيقة والتالي بيحل محلو
TRADE_POLL_SEC = 180      # متابعة الصفقة كل 3 دقايق
MAX_AGE_SEC = 240         # إذا الشمعة سكّرت من أكتر من 4 دقايق = إشارة متأخرة، تنتجاهل
MIN_RISK, MAX_RISK = 3.0, 12.0   # الستوب بالدولار (حد أدنى وحد أعلى)
STOP_BUFFER = 0.40        # مسافة الستوب بعد القمة/القاع
ZONE_PAD = 0.50           # توسيع بسيط للمنطقة (دولار)
FRONT = 0.30              # الهدف بيكون قبل المستوى بـ 30 سنت
MAX_TRADE_HOURS = 12
BLOCK_MIN = 90            # بعد ستوب: ما ندخل بنفس الاتجاه من نفس المنطقة لـ 90 دقيقة
ALERT_EVERY_H = 3         # تنبيه الخطأ مرة كل 3 ساعات بالكتير

# شغّل/طفّي أي سيناريو من هون
SETUPS = {"sweep": True, "bounce": True, "break": True}

API_STATE = {"err": None}
H1 = {"hour": None, "data": []}


def now_utc():
    return datetime.now(timezone.utc)


def bt(dt):
    return dt.astimezone(BEIRUT).strftime("%Y/%m/%d %H:%M")


# ---------- تليغرام ----------
def tg(method, **data):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data=data, timeout=20)
        j = r.json()
        if not j.get("ok") and "not modified" not in str(j.get("description", "")):
            print("telegram:", r.status_code, r.text[:200], flush=True)
        return j
    except Exception as e:
        print("telegram error:", e, flush=True)
        return {}


def send(text, reply_to=None):
    data = {"chat_id": TG_CHAT, "text": text}
    if reply_to:
        data["reply_to_message_id"] = reply_to
        data["allow_sending_without_reply"] = "true"
    j = tg("sendMessage", **data)
    return (j.get("result") or {}).get("message_id")


def edit(msg_id, text):
    if msg_id:
        tg("editMessageText", chat_id=TG_CHAT, message_id=msg_id, text=text)


def alert(st, msg):
    t = st.get("alert_t")
    if t:
        try:
            if now_utc() - datetime.fromisoformat(t) < timedelta(hours=ALERT_EVERY_H):
                return
        except Exception:
            pass
    st["alert_t"] = now_utc().isoformat()
    send("⚠️ " + msg)
    save_state(st)


# ---------- الداتا ----------
def td_series(interval, size):
    for _ in range(3):
        try:
            r = requests.get(
                "https://api.twelvedata.com/time_series",
                params={"symbol": SYMBOL, "interval": interval, "outputsize": size,
                        "timezone": "UTC", "apikey": API_KEY}, timeout=20)
            j = r.json()
            if "values" not in j:
                API_STATE["err"] = str(j.get("message", j))[:120]
                print("API:", API_STATE["err"], flush=True)
                time.sleep(5)
                continue
            out = []
            for v in reversed(j["values"]):
                t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                out.append({"t": t, "o": float(v["open"]), "h": float(v["high"]),
                            "l": float(v["low"]), "c": float(v["close"])})
            API_STATE["err"] = None
            return out
        except Exception as e:
            API_STATE["err"] = str(e)[:120]
            print("fetch error:", e, flush=True)
            time.sleep(5)
    return []


def market_open(t):
    wd = t.weekday()
    hm = t.hour * 60 + t.minute
    if wd == 5:
        return False
    if wd == 6 and hm < 23 * 60 + 15:
        return False
    if wd == 4 and hm >= 21 * 60 + 45:
        return False
    if 21 * 60 + 45 <= hm < 23 * 60 + 15:
        return False
    return True


# ---------- الحالة (بتنحفظ بالريبو حتى ما تضيع) ----------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"trade": None, "last_signal": None}


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f)
    try:
        subprocess.run(["git", "config", "user.name", "gold-bot"], check=False)
        subprocess.run(["git", "config", "user.email", "gold-bot@users.noreply.github.com"], check=False)
        subprocess.run(["git", "add", STATE_FILE], check=False)
        subprocess.run(["git", "commit", "-m", "state"], check=False)
        subprocess.run(["git", "pull", "--rebase", "--autostash"], check=False)
        subprocess.run(["git", "push"], check=False)
    except Exception as e:
        print("git error:", e)


# ---------- أدوات الشموع ----------
def clamp(x, a, b):
    return max(a, min(b, x))


def rng(x):
    return x["h"] - x["l"]


def body(x):
    return abs(x["c"] - x["o"])


def up_wick(x):
    return x["h"] - max(x["o"], x["c"])


def lo_wick(x):
    return min(x["o"], x["c"]) - x["l"]


def cpos(x):
    r = rng(x)
    return (x["c"] - x["l"]) / r if r > 0 else 0.5


def atr(c, n=14):
    if len(c) < n + 1:
        return None
    trs = [max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"]))
           for i in range(1, len(c))]
    return sum(trs[-n:]) / n


def rsi(c, n=14):
    cl = [x["c"] for x in c]
    if len(cl) < n + 1:
        return None
    g = [max(cl[i] - cl[i - 1], 0) for i in range(1, len(cl))]
    l = [max(cl[i - 1] - cl[i], 0) for i in range(1, len(cl))]
    ag, al = sum(g[:n]) / n, sum(l[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + l[i]) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def pivots(c, left, right):
    hi, lo = [], []
    for i in range(left, len(c) - right):
        win = c[i - left:i + right + 1]
        if c[i]["h"] >= max(x["h"] for x in win):
            hi.append((i, c[i]["h"]))
        if c[i]["l"] <= min(x["l"] for x in win):
            lo.append((i, c[i]["l"]))
    return hi, lo


def trend(h1):
    """اتجاه H1 من الهيكل: قمم/قيعان أعلى = صاعد، أدنى = هابط، غير هيك عرضي."""
    hi, lo = pivots(h1, 2, 2)
    if len(hi) < 2 or len(lo) < 2:
        return 0
    if hi[-1][1] > hi[-2][1] and lo[-1][1] > lo[-2][1]:
        return 1
    if hi[-1][1] < hi[-2][1] and lo[-1][1] < lo[-2][1]:
        return -1
    return 0


# ---------- المناطق القوية ----------
def zones_from(c, left, right, tol, min_dep, tf):
    hi, lo = pivots(c, left, right)
    pts = []
    for i, p in hi:
        nxt = c[i + 1:i + 9]
        pts.append((p, i, (p - min(x["l"] for x in nxt)) if nxt else 0.0))
    for i, p in lo:
        nxt = c[i + 1:i + 9]
        pts.append((p, i, (max(x["h"] for x in nxt) - p) if nxt else 0.0))
    pts.sort()
    groups, cur = [], []
    for q in pts:
        if cur and q[0] - cur[0][0] > tol:
            groups.append(cur)
            cur = [q]
        else:
            cur.append(q)
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        touches, last_i = 0, -99
        for i in sorted(q[1] for q in g):
            if i - last_i >= 3:
                touches += 1
                last_i = i
        maxdep = max(q[2] for q in g)
        if touches < 2 and maxdep < min_dep:
            continue           # مش قوية: ما انلمست مرتين وما طلعت منها حركة قوية
        zlo = min(q[0] for q in g) - ZONE_PAD
        zhi = max(q[0] for q in g) + ZONE_PAD
        out.append({"lo": zlo, "hi": zhi, "mid": (zlo + zhi) / 2, "touches": touches,
                    "dep": maxdep, "tf": tf})
    return out


def merge_zones(zs):
    zs = sorted(zs, key=lambda z: z["lo"])
    out = []
    for z in zs:
        if out and z["lo"] <= out[-1]["hi"] + 0.8 and max(z["hi"], out[-1]["hi"]) - out[-1]["lo"] <= 4.0:
            m = out[-1]
            m["hi"] = max(m["hi"], z["hi"])
            m["mid"] = (m["lo"] + m["hi"]) / 2
            m["touches"] = max(m["touches"], z["touches"])
            m["dep"] = max(m["dep"], z["dep"])
            if z["tf"] not in m["tf"]:
                m["tf"] += "+" + z["tf"]
        else:
            out.append(dict(z))
    return out


def prev_day_levels(c, now):
    days = {}
    for x in c:
        d = x["t"].date()
        if d < now.date():
            days.setdefault(d, []).append(x)
    if not days:
        return []
    d = max(days)
    return [max(x["h"] for x in days[d]), min(x["l"] for x in days[d])]


def build_zones(c, h1, a15, a1h, now):
    zs = []
    base = c[:-6]                      # المنطقة لازم تكون قبل الحركة الحالية
    if len(base) > 40 and a15:
        zs += zones_from(base, 3, 3, clamp(0.35 * a15, 1.0, 2.5), 2.0 * a15, "M15")
    if len(h1) > 20 and a1h:
        zs += zones_from(h1, 3, 3, clamp(0.30 * a1h, 1.5, 3.0), 2.0 * a1h, "H1")
    for v in prev_day_levels(c, now):  # أعلى/أدنى أمس = سيولة
        zs.append({"lo": v - 0.5, "hi": v + 0.5, "mid": v, "touches": 2, "dep": 0.0, "tf": "PD"})
    return merge_zones(zs)


def zt(z):
    return f"{z['lo']:.2f}-{z['hi']:.2f}"


# ---------- السيناريوهات ----------
def setup_sweep(c, zones, a15, h1t, dg):
    """سحب سيولة: اختراق قمة/قاع المنطقة وإغلاق راجع جوّا، ثم كسر الهيكل بإغلاق."""
    n = len(c)
    last = c[-1]
    for z in zones:
        for ks in range(max(3, n - 5), n - 1):
            s = c[ks]
            after = c[ks + 1:]
            mid = c[ks + 1:-1]
            # بيع: سحب سيولة فوق المنطقة
            if (z["hi"] + 0.2 < s["h"] <= z["hi"] + 1.5 * a15 and s["c"] < z["hi"]
                    and c[ks - 1]["c"] <= z["hi"] + 0.1 and up_wick(s) >= 0.3 * rng(s)
                    and all(x["c"] < z["hi"] + 0.1 and x["h"] <= s["h"] + 0.3 for x in after)):
                shift = min(x["l"] for x in c[ks - 2:ks + 1])
                if (all(x["c"] >= shift for x in mid) and last["c"] < shift
                        and last["c"] < last["o"] and body(last) >= 0.3 * a15):
                    return {"side": "SELL", "kind": "sweep", "label": "سحب سيولة + كسر هيكل", "zone": z,
                            "stop_ref": max(x["h"] for x in c[ks:]),
                            "reason": (f"سحب سيولة فوق {z['hi']:.2f} (قمة {s['h']:.2f}) ورجع السعر تحت المنطقة "
                                       f"{zt(z)}، وبعدها كسر {shift:.2f} بإغلاق هابط")}
                dg.append(f"sweep SELL {zt(z)}: no structure shift")
            # شراء: سحب سيولة تحت المنطقة
            if (z["lo"] - 1.5 * a15 <= s["l"] < z["lo"] - 0.2 and s["c"] > z["lo"]
                    and c[ks - 1]["c"] >= z["lo"] - 0.1 and lo_wick(s) >= 0.3 * rng(s)
                    and all(x["c"] > z["lo"] - 0.1 and x["l"] >= s["l"] - 0.3 for x in after)):
                shift = max(x["h"] for x in c[ks - 2:ks + 1])
                if (all(x["c"] <= shift for x in mid) and last["c"] > shift
                        and last["c"] > last["o"] and body(last) >= 0.3 * a15):
                    return {"side": "BUY", "kind": "sweep", "label": "سحب سيولة + كسر هيكل", "zone": z,
                            "stop_ref": min(x["l"] for x in c[ks:]),
                            "reason": (f"سحب سيولة تحت {z['lo']:.2f} (قاع {s['l']:.2f}) ورجع السعر فوق المنطقة "
                                       f"{zt(z)}، وبعدها كسر {shift:.2f} بإغلاق صاعد")}
                dg.append(f"sweep BUY {zt(z)}: no structure shift")
    return None


def setup_bounce(c, zones, a15, h1t, dg):
    """ارتداد صحيح: شمعة رفض عند المنطقة + شمعة تأكيد بتكسر طرف شمعة الرفض بإغلاق."""
    last = c[-1]
    for j in (2, 3):
        r = c[-j]
        prev = c[-j - 1]
        between = c[-j + 1:-1]
        for z in zones:
            # بيع من مقاومة
            if (h1t <= 0 and z["lo"] - 0.2 <= r["h"] <= z["hi"] + 0.25 * a15
                    and prev["c"] < z["hi"] and r["c"] < z["hi"]
                    and rng(r) >= 0.5 * a15 and up_wick(r) >= 0.4 * rng(r)
                    and all(x["h"] <= r["h"] and x["c"] < z["hi"] and x["c"] >= r["l"] for x in between)):
                if (last["c"] < r["l"] and last["c"] < last["o"]
                        and body(last) >= 0.3 * a15 and cpos(last) <= 0.45):
                    return {"side": "SELL", "kind": "bounce", "label": "ارتداد من مقاومة", "zone": z,
                            "stop_ref": max(x["h"] for x in c[-j:]),
                            "reason": (f"ارتد من مقاومة {zt(z)} (انلمست {z['touches']} مرات) بشمعة رفض قمتها "
                                       f"{r['h']:.2f}، وتأكد بإغلاق تحت {r['l']:.2f}")}
                dg.append(f"bounce SELL {zt(z)}: no confirmation")
            # شراء من دعم
            if (h1t >= 0 and z["lo"] - 0.25 * a15 <= r["l"] <= z["hi"] + 0.2
                    and prev["c"] > z["lo"] and r["c"] > z["lo"]
                    and rng(r) >= 0.5 * a15 and lo_wick(r) >= 0.4 * rng(r)
                    and all(x["l"] >= r["l"] and x["c"] > z["lo"] and x["c"] <= r["h"] for x in between)):
                if (last["c"] > r["h"] and last["c"] > last["o"]
                        and body(last) >= 0.3 * a15 and cpos(last) >= 0.55):
                    return {"side": "BUY", "kind": "bounce", "label": "ارتداد من دعم", "zone": z,
                            "stop_ref": min(x["l"] for x in c[-j:]),
                            "reason": (f"ارتد من دعم {zt(z)} (انلمس {z['touches']} مرات) بشمعة رفض قاعها "
                                       f"{r['l']:.2f}، وتأكد بإغلاق فوق {r['h']:.2f}")}
                dg.append(f"bounce BUY {zt(z)}: no confirmation")
    return None


def setup_break(c, zones, a15, h1t, dg):
    """كسر صحيح: شمعة كسر قوية بإغلاق برّا المنطقة، بعدها ريتست أول مرة وثبات."""
    n = len(c)
    last = c[-1]
    for z in zones:
        for kb in range(max(3, n - 10), n - 1):
            k = c[kb]
            after = c[kb + 1:]
            mid = c[kb + 1:-1]
            # كسر مقاومة -> شراء على الريتست
            if (h1t >= 0 and k["c"] > z["hi"] + 0.1 and c[kb - 1]["c"] <= z["hi"]
                    and body(k) >= 0.6 * a15 and body(k) >= 0.6 * rng(k) and cpos(k) >= 0.7
                    and all(x["c"] > z["hi"] for x in after)
                    and all(x["l"] > z["hi"] + 0.3 * a15 for x in mid)):
                if (last["l"] <= z["hi"] + 0.3 * a15 and last["l"] >= z["lo"] - 0.2
                        and last["c"] > last["o"] and lo_wick(last) >= 0.25 * rng(last)
                        and rng(last) >= 0.4 * a15):
                    return {"side": "BUY", "kind": "break", "label": "كسر + ريتست", "zone": z,
                            "stop_ref": min(last["l"], z["mid"]),
                            "reason": (f"كسر مقاومة {zt(z)} بإغلاق قوي، ورجع اختبرها وثبت فوق {z['hi']:.2f} "
                                       f"بشمعة رفض")}
                dg.append(f"break BUY {zt(z)}: no valid retest yet")
            # كسر دعم -> بيع على الريتست
            if (h1t <= 0 and k["c"] < z["lo"] - 0.1 and c[kb - 1]["c"] >= z["lo"]
                    and body(k) >= 0.6 * a15 and body(k) >= 0.6 * rng(k) and cpos(k) <= 0.3
                    and all(x["c"] < z["lo"] for x in after)
                    and all(x["h"] < z["lo"] - 0.3 * a15 for x in mid)):
                if (last["h"] >= z["lo"] - 0.3 * a15 and last["h"] <= z["hi"] + 0.2
                        and last["c"] < last["o"] and up_wick(last) >= 0.25 * rng(last)
                        and rng(last) >= 0.4 * a15):
                    return {"side": "SELL", "kind": "break", "label": "كسر + ريتست", "zone": z,
                            "stop_ref": max(last["h"], z["mid"]),
                            "reason": (f"كسر دعم {zt(z)} بإغلاق قوي، ورجع اختبره وانرفض تحت {z['lo']:.2f} "
                                       f"بشمعة رفض")}
                dg.append(f"break SELL {zt(z)}: no valid retest yet")
    return None


# ---------- الستوب والأهداف ----------
def swing_levels(c, h1):
    lv = []
    for data in (c[-150:], h1[-100:]):
        if len(data) > 8:
            hi, lo = pivots(data, 2, 2)
            lv += [p for _, p in hi] + [p for _, p in lo]
    return lv


def context(c, a15, h1t):
    last = c[-1]
    r = rsi(c)
    b = body(last) / a15 if a15 else 0
    strength = "قوي" if b >= 1.0 else "متوسط" if b >= 0.5 else "ضعيف"
    direction = "صاعد" if last["c"] > last["o"] else "هابط"
    tt = {1: "صاعد", -1: "هابط", 0: "عرضي"}[h1t]
    rs = f"RSI(14) {r:.1f} • " if r is not None else ""
    return f"📊 M15 • إغلاق {last['c']:,.2f} • {rs}الزخم {direction} {strength}\n🧭 اتجاه H1: {tt}"


def blocked(st, side, zmid):
    b = st.get("block")
    if not b or b.get("mid") is None:
        return False
    try:
        if now_utc() > datetime.fromisoformat(b["until"]):
            return False
    except Exception:
        return False
    return b.get("side") == side and abs(b["mid"] - zmid) < 3.0


def finalize(cand, c, zones, h1, a15, h1t, slot, st, dg):
    side = cand["side"]
    d = 1 if side == "BUY" else -1
    price = c[-1]["c"]
    stop = cand["stop_ref"] - STOP_BUFFER if side == "BUY" else cand["stop_ref"] + STOP_BUFFER
    risk = (price - stop) * d
    if risk > MAX_RISK:
        dg.append(f"{cand['kind']} {side}: risk too big {risk:.1f}")
        return None
    if risk < MIN_RISK:
        risk = MIN_RISK
        stop = price - d * risk
    if blocked(st, side, cand["zone"]["mid"]):
        dg.append(f"{cand['kind']} {side}: blocked after recent stop")
        return None

    # منطقة معاكسة قريبة = ما في مجال للصفقة
    edges = []
    for z in zones:
        if z is cand["zone"]:
            continue
        e = z["lo"] if side == "BUY" else z["hi"]
        if (e - price) * d > 0:
            edges.append(e)
    for e in edges:
        if (e - price) * d < 1.0 * risk:
            dg.append(f"{cand['kind']} {side}: opposing zone too close ({e:.2f})")
            return None

    levels = edges + swing_levels(c, h1)
    ahead = sorted({round(x - d * FRONT, 2) for x in levels if (x - price) * d > FRONT + 0.5},
                   key=lambda x: abs(x - price))
    t1 = next((x for x in ahead if abs(x - price) >= 1.0 * risk), None)
    if t1 is None or abs(t1 - price) > 3.0 * risk:
        t1 = round(price + d * 1.5 * risk, 2)
    t2 = next((x for x in ahead if abs(x - price) >= max(abs(t1 - price) + 0.6 * risk, 2.0 * risk)), None)
    if t2 is None or abs(t2 - price) > 6.0 * risk:
        t2 = round(price + d * max(2.5 * risk, abs(t1 - price) + risk), 2)

    return {"side": side, "entry": round(price, 2), "stop": round(stop, 2),
            "tp1": round(t1, 2), "tp2": round(t2, 2), "tp1_hit": False,
            "opened": now_utc().isoformat(), "checked": slot.isoformat(),
            "kind": cand["kind"], "label": cand["label"], "reason": cand["reason"],
            "ctx": context(c, a15, h1t), "zmid": round(cand["zone"]["mid"], 2),
            "msg_id": None, "last_shown": None}


# ---------- الرسالة ----------
def pips(a, b):
    return round(abs(a - b) * 10)


def render(tr, last=None, status=None, note=None):
    e = tr["entry"]
    d = 1 if tr["side"] == "BUY" else -1
    head = "شراء 🟢" if d == 1 else "بيع 🔴"
    opened = datetime.fromisoformat(tr["opened"])
    L = ["XAUUSD · الذهب", "📍 " + (status or "التوصية مفتوحة • بانتظار الهدف الأول")]
    if last is not None:
        L.append(f"آخر سعر {last:,.2f} • {bt(now_utc())} (بيروت)")
    L += ["",
          f"توصية #{tr.get('num', '-')} · {head} · {tr.get('label', '')}",
          f"الدخول 📍 {e:,.2f}",
          f"استوب الخطة 🛑 {tr['stop']:,.2f} ({pips(e, tr['stop'])} بيب)",
          f"الهدف الأول ◻ {tr['tp1']:,.2f} ({pips(e, tr['tp1'])} بيب)",
          f"الهدف الثاني ◻ {tr['tp2']:,.2f} ({pips(e, tr['tp2'])} بيب)",
          "",
          f"🕒 وقت الدخول: {bt(opened)} (بيروت)"]
    if last is not None:
        L.append(f"الحركة من الدخول: {(last - e) * d * 10:+.0f} بيب")
    if tr.get("reason"):
        L += ["", f"💡 {tr['reason']}"]
    if tr.get("ctx"):
        L += ["", tr["ctx"]]
    if note:
        L += ["", note]
    return "\n".join(L)


# ---------- البحث عن إشارة ----------
def get_h1(slot):
    hs = slot.replace(minute=0)
    if H1["hour"] != hs or not H1["data"]:
        d = [x for x in td_series("1h", 200) if x["t"] <= hs - timedelta(hours=1)]
        if d:
            H1["data"], H1["hour"] = d, hs
    return H1["data"]


def check_signal(st, slot):
    want = slot - timedelta(minutes=15)      # بداية الشمعة اللي سكّرت هلق
    if not market_open(slot):
        print("DIAG market closed", flush=True)
        return
    closed = None
    for _ in range(4):
        data = [x for x in td_series("15min", 300) if x["t"] <= want]
        if data and data[-1]["t"] == want:
            closed = data
            break
        time.sleep(10)
    if not closed:
        print("DIAG no fresh candle -> السوق سكران أو الداتا ما وصلت", flush=True)
        return
    if (now_utc() - slot).total_seconds() > MAX_AGE_SEC:
        print("DIAG late, skip", flush=True)
        return
    if st.get("last_signal") == want.isoformat():
        return
    if len(closed) < 60 or all(rng(x) < 0.05 for x in closed[-4:]):
        print("DIAG not enough/flat data", flush=True)
        return

    a15 = atr(closed)
    h1 = get_h1(slot)
    a1h = atr(h1) if len(h1) > 15 else None
    h1t = trend(h1) if len(h1) > 20 else 0
    zones = build_zones(closed, h1, a15, a1h, slot)
    last = closed[-1]
    near = [z for z in zones if z["lo"] - 5 * a15 <= last["h"] and z["hi"] + 5 * a15 >= last["l"]]

    dg = []
    tr = None
    for name, fn in (("sweep", setup_sweep), ("bounce", setup_bounce), ("break", setup_break)):
        if not SETUPS.get(name):
            continue
        cand = fn(closed, near, a15, h1t, dg)
        if cand:
            tr = finalize(cand, closed, zones, h1, a15, h1t, slot, st, dg)
            if tr:
                break
    print(f"DIAG {want:%H:%M} close={last['c']:.2f} atr15={a15:.2f} h1trend={h1t} "
          f"zones={len(zones)} near={len(near)} | " + ("; ".join(dg) if dg else "no setup nearby"), flush=True)
    if not tr:
        return

    st["count"] = st.get("count", 0) + 1
    tr["num"] = st["count"]
    st["trade"] = tr
    st["last_signal"] = want.isoformat()
    tr["msg_id"] = send(render(tr, last=tr["entry"],
                               note=f"قبل الهدف الأول خليك على الخطة الأصلية. الستوب {tr['stop']:,.2f} "
                                    f"والهدف {tr['tp1']:,.2f}"))
    save_state(st)


# ---------- متابعة الصفقة ----------
def finish(st, tr, status, reply, last):
    edit(tr.get("msg_id"), render(tr, last=last, status=status))
    send(reply, reply_to=tr.get("msg_id"))
    st["trade"] = None
    save_state(st)


def monitor(st):
    tr = st["trade"]
    d = 1 if tr["side"] == "BUY" else -1
    opened = datetime.fromisoformat(tr["opened"])
    since = datetime.fromisoformat(tr["checked"]) if tr.get("checked") else opened
    data = [x for x in td_series("1min", 40) if x["t"] >= since]
    e = tr["entry"]

    for x in data:
        worst = x["l"] if d == 1 else x["h"]
        best = x["h"] if d == 1 else x["l"]
        stop_hit = (worst - tr["stop"]) * d <= 0
        t1_hit = (best - tr["tp1"]) * d >= 0
        t2_hit = (best - tr["tp2"]) * d >= 0

        if stop_hit:
            if tr["tp1_hit"]:
                finish(st, tr, "⛔ ضرب الستوب بعد الهدف الأول • الصفقة انتهت",
                       "⛔ ضرب الستوب بعد الهدف الأول\nالصفقة انتهت", tr["stop"])
            else:
                if tr.get("zmid") is not None:
                    st["block"] = {"side": tr["side"], "mid": tr["zmid"],
                                   "until": (now_utc() + timedelta(minutes=BLOCK_MIN)).isoformat()}
                finish(st, tr, "❌ ضرب الستوب • الصفقة انتهت خاسرة",
                       f"❌ ضرب الستوب (-{pips(e, tr['stop'])} بيب)\nالصفقة انتهت خاسرة", tr["stop"])
            return
        if t2_hit:
            finish(st, tr, "✅✅ الهدف الثاني تحقق • الصفقة انتهت رابحة",
                   f"✅✅ الهدف الثاني تحقق (+{pips(e, tr['tp2'])} بيب)\nالصفقة انتهت رابحة", tr["tp2"])
            return
        if t1_hit and not tr["tp1_hit"]:
            tr["tp1_hit"] = True
            edit(tr.get("msg_id"), render(tr, last=tr["tp1"], status="✅ الهدف الأول تحقق • بانتظار الهدف الثاني"))
            send(f"✅ الهدف الأول تحقق (+{pips(e, tr['tp1'])} بيب)\nننتظر الهدف الثاني", reply_to=tr.get("msg_id"))
            save_state(st)

    if data:
        tr["checked"] = data[-1]["t"].isoformat()
        last = data[-1]["c"]
        if last != tr.get("last_shown"):
            tr["last_shown"] = last
            status = ("✅ الهدف الأول تحقق • بانتظار الهدف الثاني" if tr["tp1_hit"]
                      else "التوصية مفتوحة • بانتظار الهدف الأول")
            note = None if tr["tp1_hit"] else (f"قبل الهدف الأول خليك على الخطة الأصلية. "
                                                f"الستوب {tr['stop']:,.2f} والهدف {tr['tp1']:,.2f}")
            edit(tr.get("msg_id"), render(tr, last=last, status=status, note=note))

    if now_utc() - opened > timedelta(hours=MAX_TRADE_HOURS):
        finish(st, tr, "⏱ انتهت بدون هدف أو ستوب (12 ساعة)",
               "⏱ الصفقة انتهت بدون هدف أو ستوب (مرّ عليها 12 ساعة)", tr["entry"])
        return
    save_state(st)


# ---------- التشغيل ----------
def main():
    st = load_state()
    end = now_utc() + timedelta(minutes=RUN_MINUTES)
    last_slot = None
    last_mon = 0
    print("bot started", now_utc().isoformat(), "trade open:", bool(st.get("trade")), flush=True)
    test = td_series("15min", 3)
    print("data check:", len(test), "candles, last:", test[-1]["t"] if test else None, flush=True)
    while now_utc() < end:
        try:
            n = now_utc()
            if st.get("trade"):
                if time.time() - last_mon >= TRADE_POLL_SEC:
                    last_mon = time.time()
                    monitor(st)
            else:
                slot = n.replace(minute=n.minute // 15 * 15, second=0, microsecond=0)
                age = (n - slot).total_seconds()
                if slot != last_slot and age >= 5:
                    last_slot = slot
                    if age <= MAX_AGE_SEC:
                        check_signal(st, slot)
                    else:
                        print("slot too old, skip", flush=True)
            if API_STATE["err"]:
                alert(st, f"البوت ما عم يقدر يجيب الداتا ({API_STATE['err']})")
                API_STATE["err"] = None
        except Exception as e:
            traceback.print_exc()
            alert(st, f"خطأ بالبوت: {e}")
        time.sleep(5)


if __name__ == "__main__":
    main()
