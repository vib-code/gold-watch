#!/usr/bin/env python3
"""金价观测台 —— 本地采集 + 服务 + SQLite 存储。

每 3 秒从新浪财经取一次行情：
  · nf_AU0     沪金连续（人民币/克，真实成交价）
  · hf_XAU     伦敦金现货（美元/盎司）
  · fx_susdcny 在岸人民币汇率

数据落 data/gold.db（SQLite，WAL），表：
  ticks(ts, iso, cny_gram, source, xau_usd, usdcny)
  alerts(ts, iso, direction, basis, delta_abs, delta_pct, from_price, to_price,
         from_iso, window_seconds, window_high, window_low, simulated)
旧的 data/ticks-*.jsonl 会在启动时自动导入并挪到 data/legacy/。

报警规则（近 30 分钟区间，绝对价差）：
  低点 = 窗口内最低价，高点 = 窗口内最高价
  当前价 − 低点 ≥ threshold_abs 元/克  → 激增
  高点 − 当前价 ≥ threshold_abs 元/克  → 急跌

用法：
    python3 server.py                 # http://127.0.0.1:8765
    python3 server.py --port 9000
    python3 server.py --no-poll       # 只做服务，不采集（调试页面用）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
DB_PATH = DATA / "gold.db"
LEGACY = DATA / "legacy"

POLL_SECONDS = 3.0
STALE_SECONDS = 120          # 行情时间戳超过这么久没动，视为该市场已收盘
OUNCE_IN_GRAMS = 31.1034768
CHART_POINTS = 900           # 下发给页面的当日折线点数上限
SINA = "https://hq.sinajs.cn/list=nf_AU0,hf_XAU,fx_susdcny"
HEADERS = {
    "Referer": "https://finance.sina.com.cn",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
}

# ── 境外部署备用源（2026-11-27 新加坡实测：新浪 hq.sinajs.cn 对境外 IP 一律 403）──
EM_AU0 = ("https://push2.eastmoney.com/api/qt/stock/get?secid=113.aum"
          "&fields=f43,f44,f45,f46,f57,f58,f60,f86,f169,f170"
          "&ut=fa5fd1943c7b386f172d6893dbfba10b")
EM_FX = ("https://push2.eastmoney.com/api/qt/stock/get?secid=133.USDCNH"
         "&fields=f43,f57,f58,f86&ut=fa5fd1943c7b386f172d6893dbfba10b")
TENCENT_XAU = "https://qt.gtimg.cn/q=hf_XAU"
YAHOO_FX = "https://query1.finance.yahoo.com/v8/finance/chart/CNY=X?interval=1m&range=1d"
YAHOO_GC = "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1m&range=1d"
GOLD_API = "https://api.gold-api.com/price/XAU"
ER_API = "https://open.er-api.com/v6/latest/USD"
SGE_AU = "https://www.sge.com.cn/graph/quotations?instid=Au99.99"
EM_HEADERS = {"User-Agent": HEADERS["User-Agent"], "Referer": "https://quote.eastmoney.com/"}

DEFAULT_CONFIG = {
    # 相对窗口极值的绝对价差（元/克）达到该值即报警
    "threshold_abs": 5.0,
    # 观察窗口（秒）：取这段时间内的最高点与最低点作为基准
    "window_seconds": 1800,
    # 两次报警的最小间隔（秒），防止连环刷屏
    "cooldown_seconds": 300,
    # 报警方式
    "sound": True,
    "notify": True,
}

TICK_COLUMNS = ("ts", "iso", "cny_gram", "source", "xau_usd", "usdcny")

state = {
    "latest": None,
    "series": deque(maxlen=40000),  # 近两天内存副本，供图表与窗口统计
    "alerts": deque(maxlen=200),
    "status": {"polling": False, "last_ok": None, "last_error": None, "ticks": 0, "source": "sina"},
    "config": dict(DEFAULT_CONFIG),
}
lock = threading.Lock()
db_write_lock = threading.Lock()
_last_alert_at = 0.0
_local = threading.local()


# ── 数据库 ──────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS ticks (
  ts       REAL PRIMARY KEY,
  iso      TEXT NOT NULL,
  cny_gram REAL NOT NULL,
  source   TEXT NOT NULL,
  xau_usd  REAL,
  usdcny   REAL
);
CREATE TABLE IF NOT EXISTS alerts (
  ts             REAL PRIMARY KEY,
  iso            TEXT NOT NULL,
  direction      TEXT NOT NULL,
  basis          TEXT NOT NULL,
  delta_abs      REAL NOT NULL,
  delta_pct      REAL NOT NULL,
  from_price     REAL NOT NULL,
  to_price       REAL NOT NULL,
  from_iso       TEXT,
  window_seconds INTEGER NOT NULL,
  window_high    REAL,
  window_low     REAL,
  simulated      INTEGER NOT NULL DEFAULT 0
);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def db() -> sqlite3.Connection:
    """每个线程一个连接：sqlite3 连接不能跨线程共享。"""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = connect()
        _local.conn = conn
    return conn


def init_db() -> None:
    conn = connect()
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


def insert_tick(tick: dict) -> None:
    row = tuple(tick.get(c) for c in TICK_COLUMNS)
    with db_write_lock:
        db().execute(
            "INSERT OR REPLACE INTO ticks(ts,iso,cny_gram,source,xau_usd,usdcny) VALUES (?,?,?,?,?,?)",
            row,
        )
        db().commit()


def insert_alert(alert: dict) -> None:
    with db_write_lock:
        db().execute(
            """INSERT OR REPLACE INTO alerts
               (ts,iso,direction,basis,delta_abs,delta_pct,from_price,to_price,
                from_iso,window_seconds,window_high,window_low,simulated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (alert["ts"], alert["iso"], alert["direction"], alert["basis"],
             alert["delta_abs"], alert["delta_pct"], alert["from_price"], alert["to_price"],
             alert.get("from_iso"), alert["window_seconds"], alert.get("window_high"),
             alert.get("window_low"), int(bool(alert.get("simulated")))),
        )
        db().commit()


def fetch_rows(start_ts: float, end_ts: float | None = None) -> list[dict]:
    sql = "SELECT ts,iso,cny_gram,source,xau_usd,usdcny FROM ticks WHERE ts >= ?"
    params: list = [start_ts]
    if end_ts is not None:
        sql += " AND ts <= ?"
        params.append(end_ts)
    sql += " ORDER BY ts"
    return [dict(r) for r in db().execute(sql, params)]


def fetch_recent_alerts(limit: int = 20) -> list[dict]:
    rows = db().execute(
        "SELECT * FROM alerts ORDER BY ts DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["simulated"] = bool(item["simulated"])
        out.append(item)
    return list(reversed(out))


def import_legacy_jsonl() -> None:
    """把老版本的 ticks-*.jsonl 一次性导入数据库，然后挪到 data/legacy/。"""
    files = sorted(DATA.glob("ticks-*.jsonl"))
    if not files:
        return
    LEGACY.mkdir(exist_ok=True)
    conn = connect()
    total = 0
    for path in files:
        rows = []
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not item.get("ts") or item.get("cny_gram") is None:
                    continue
                rows.append(tuple(item.get(c) for c in TICK_COLUMNS))
        if rows:
            conn.executemany(
                "INSERT OR IGNORE INTO ticks(ts,iso,cny_gram,source,xau_usd,usdcny) "
                "VALUES (?,?,?,?,?,?)", rows)
            conn.commit()
            total += len(rows)
        shutil.move(str(path), str(LEGACY / path.name))
        print(f"[migrate] {path.name}: {len(rows)} 行 → gold.db，原文件移到 data/legacy/", flush=True)
    conn.close()
    print(f"[migrate] 共导入 {total} 行", flush=True)


# ── 配置 ────────────────────────────────────────────────────────────────

def load_config() -> None:
    p = DATA / "config.json"
    if p.exists():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            # 旧版本用百分比阈值，迁移时丢掉，避免两套口径并存
            loaded.pop("threshold_pct", None)
            loaded.setdefault("threshold_abs", DEFAULT_CONFIG["threshold_abs"])
            state["config"].update(loaded)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] config.json 读取失败，用默认值：{exc}", file=sys.stderr)
    save_config()


def save_config() -> None:
    (DATA / "config.json").write_text(
        json.dumps(state["config"], ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ── 行情抓取 ────────────────────────────────────────────────────────────

def _ssl_context() -> ssl.SSLContext:
    """python.org 的 framework 版常常没有内置根证书（CERTIFICATE_VERIFY_FAILED），
    这里依次尝试 certifi、系统 Keychain 导出包、默认路径。"""
    candidates = []
    try:
        import certifi  # type: ignore
        candidates.append(certifi.where())
    except Exception:  # noqa: BLE001
        pass
    candidates += ["/etc/ssl/cert.pem", "/usr/local/etc/openssl/cert.pem"]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                return ssl.create_default_context(cafile=path)
            except Exception:  # noqa: BLE001
                continue
    return ssl.create_default_context()


SSL_CONTEXT = _ssl_context()


def _http_bytes(url: str, headers: dict, timeout: float = 8) -> bytes:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
        return resp.read()


def _jget(url: str, headers: dict | None = None, timeout: float = 8) -> dict:
    return json.loads(_http_bytes(url, headers or EM_HEADERS, timeout).decode("utf-8", "replace"))


_CACHE: dict[str, tuple] = {}
_SINA_WARN_AT: list[float] = [0.0]


def _cached(key: str, ttl: float, fn) -> dict | None:
    """备用源做短缓存：3 秒一采不必每次把三家都打一遍。"""
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception as exc:  # noqa: BLE001
        print("[warn] %s 失败：%r" % (key, exc))
        return None
    if val:
        _CACHE[key] = (time.time(), val)
    return val


def _au0_em() -> dict | None:
    d = _jget(EM_AU0).get("data") or {}
    if not d.get("f43"):
        return None
    dt = datetime.fromtimestamp(int(d.get("f86") or 0))
    return {"last": d["f43"] / 100.0, "date": dt.strftime("%Y-%m-%d"),
            "time": dt.strftime("%H%M%S"), "src": "em"}


def _au0_sge() -> dict | None:
    """上海黄金交易所 Au99.99（现货，带 15 分钟延时；只作最后兜底）。"""
    j = _jget(SGE_AU, {"User-Agent": HEADERS["User-Agent"]})
    data = j.get("data") or []
    price = _num(str(data[-1])) if data else None
    if not price:
        return None
    dt = None
    try:
        dt = datetime.strptime((j.get("delaystr") or "").strip(), "%Y年%m月%d日 %H:%M:%S")
    except ValueError:
        pass
    return {"last": price, "date": dt.strftime("%Y-%m-%d") if dt else "",
            "time": dt.strftime("%H%M%S") if dt else "", "src": "sge"}


def _xau_tx() -> dict | None:
    raw = _http_bytes(TENCENT_XAU, {"User-Agent": HEADERS["User-Agent"]}).decode("gbk", "replace")
    f = raw.split('="', 1)[1].rsplit('"', 1)[0].split(",") if '="' in raw else []
    if len(f) <= 6:
        return None
    return {"last": _num(f[0]), "prev": _num(f[7]) if len(f) > 7 else None,
            "time": f[6], "src": "tx"}


def _xau_goldapi() -> dict | None:
    j = _jget(GOLD_API, {"User-Agent": HEADERS["User-Agent"]})
    price = _num(str(j.get("price")))
    return {"last": price, "prev": None, "time": "", "src": "goldapi"} if price else None


def _xau_yahoo() -> dict | None:
    meta = _jget(YAHOO_GC, {"User-Agent": HEADERS["User-Agent"]})["chart"]["result"][0]["meta"]
    price = _num(str(meta.get("regularMarketPrice")))
    return {"last": price, "prev": _num(str(meta.get("chartPreviousClose"))), "time": "", "src": "yahoo:GC"} if price else None


def _fx_yahoo() -> dict | None:
    meta = _jget(YAHOO_FX, {"User-Agent": HEADERS["User-Agent"]})["chart"]["result"][0]["meta"]
    rate = _num(str(meta.get("regularMarketPrice")))
    return {"last": rate, "time": "", "src": "yahoo"} if rate else None


def _fx_erapi() -> dict | None:
    rate = _num(str((_jget(ER_API, {"User-Agent": HEADERS["User-Agent"]}).get("rates") or {}).get("CNY")))
    return {"last": rate, "time": "", "src": "erapi"} if rate else None


def _fx_em() -> dict | None:
    d = _jget(EM_FX).get("data") or {}
    return {"last": d["f43"] / 10000.0, "time": "", "src": "em:CNH"} if d.get("f43") else None


def fetch_quotes_fallback() -> dict:
    """新浪被境外 IP 拒绝（403）时的备用链，逐品种按序尝试：
    沪金  东财 → 上金所Au99.99
    伦敦金 腾讯 → gold-api.com → Yahoo GC=F
    汇率  Yahoo → er-api.com → 东财 USDCNH
    """
    out: dict[str, dict] = {}
    for key, ttl, chain in (
        ("au0", 2.0, (_au0_em, _au0_sge)),
        ("xau", 2.0, (_xau_tx, _xau_goldapi, _xau_yahoo)),
        ("fx", 30.0, (_fx_em, _fx_erapi, _fx_yahoo)),
    ):
        for fn in chain:
            val = _cached("%s:%s" % (key, fn.__name__), ttl, fn)
            if val:
                out[key] = val
                break
    return out


def fetch_quotes() -> dict:
    """返回 {'au0': {...}, 'xau': {...}, 'fx': {...}}，缺失的键表示该源没取到。
    先走新浪（境内）；任一键缺失时用东财/腾讯/Yahoo 补齐（境外 IP 访问新浪恒 403）。"""
    out: dict[str, dict] = {}
    try:
        raw = _http_bytes(SINA, HEADERS).decode("gbk", "replace")
    except Exception as exc:  # noqa: BLE001
        if time.time() - _SINA_WARN_AT[0] > 600:      # 境外 IP 必然 403，每 10 分钟提示一次即可
            print("[warn] 新浪行情失败（境外 IP 常见 403）：%r" % (exc,))
            _SINA_WARN_AT[0] = time.time()
        raw = ""

    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("var hq_str_"):
            continue
        try:
            name, payload = line.split("=", 1)
            key = name[len("var hq_str_"):].strip()
            payload = payload.strip().strip(";").strip('"')
            if not payload:
                continue
            f = payload.split(",")
            if key == "nf_AU0" and len(f) > 8:
                out["au0"] = {
                    "time": f[1],
                    "last": _num(f[8]),
                    "date": f[17] if len(f) > 17 else "",
                    "src": "sina",
                }
            elif key == "hf_XAU" and len(f) > 8:
                out["xau"] = {"last": _num(f[0]), "prev": _num(f[7]), "time": f[6], "src": "sina"}
            elif key == "fx_susdcny" and len(f) > 8:
                out["fx"] = {"last": _num(f[8]), "time": f[0], "src": "sina"}
        except (ValueError, IndexError):
            continue

    if not all(k in out for k in ("au0", "xau", "fx")):
        for k, v in fetch_quotes_fallback().items():
            out.setdefault(k, v)
    return out


def _num(text: str) -> float | None:
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if v != 0 else None


def _au0_age(au0: dict, now: float) -> float | None:
    """沪金行情自带的 date + time（HHMMSS）转成时间戳，用来判断是否已收盘。"""
    date_s, time_s = au0.get("date"), au0.get("time")
    if not date_s or not time_s or len(time_s) < 6:
        return None
    try:
        stamp = datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H%M%S").timestamp()
    except ValueError:
        return None
    return max(0.0, now - stamp)


def build_tick(quotes: dict) -> dict | None:
    au0 = quotes.get("au0") or {}
    xau = quotes.get("xau") or {}
    fx = quotes.get("fx") or {}

    now = time.time()
    age = _au0_age(au0, now)
    converted = None
    if xau.get("last") and fx.get("last"):
        converted = round(xau["last"] * fx["last"] / OUNCE_IN_GRAMS, 3)

    # 沪金收盘后行情不再更新，改用伦敦金 × 汇率折算，页面才不会停在一个死数上
    _pa = au0.get("src", "sina")
    _px = xau.get("src", "sina")
    _pf = fx.get("src", "sina")
    if au0.get("last") and age is not None and age <= STALE_SECONDS:
        cny_gram, source = au0["last"], "%s:AU0" % _pa
    elif converted:
        cny_gram = converted
        source = ("%s:XAU/%s(收盘折算)" % (_px, _pf)) if au0.get("last") else ("%s:XAU/%s" % (_px, _pf))
    elif au0.get("last"):
        cny_gram, source = au0["last"], "%s:AU0(滞后)" % _pa
    else:
        return None
    if not cny_gram:
        return None

    return {
        "ts": now,
        "iso": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "cny_gram": round(cny_gram, 3),
        "source": source,
        "xau_usd": xau.get("last"),
        "usdcny": fx.get("last"),
        # 以下不落库，只给页面用
        "_au0_close_iso": None if age is None else datetime.fromtimestamp(now - age).strftime("%H:%M"),
        "_xau_prev": xau.get("prev"),
    }


# ── 窗口统计 ────────────────────────────────────────────────────────────

def window_stats(now: float | None = None, source: str | None = None) -> dict | None:
    """近 window_seconds 内的最高/最低点。返回 None 表示样本不足。

    只统计同一来源的点：沪金收盘切到国际金折算时，两者价位差着升水，
    混在一起算极值会出现假跳变。
    """
    now = now or time.time()
    window = float(state["config"]["window_seconds"])
    start = now - window
    src = source or (state["latest"] or {}).get("source")
    pts = [p for p in state["series"]
           if p["ts"] >= start and p.get("cny_gram") and p.get("source") == src]
    if len(pts) < 3:
        return None
    hi = max(pts, key=lambda p: p["cny_gram"])
    lo = min(pts, key=lambda p: p["cny_gram"])
    return {
        "from_iso": datetime.fromtimestamp(start).isoformat(timespec="seconds"),
        "to_iso": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
        "window_seconds": int(window),
        "high": hi["cny_gram"],
        "high_iso": hi["iso"],
        "low": lo["cny_gram"],
        "low_iso": lo["iso"],
        "range_pct": round((hi["cny_gram"] - lo["cny_gram"]) / lo["cny_gram"] * 100, 3),
        "count": len(pts),
    }


def detect_spike(tick: dict) -> dict | None:
    """当前价与窗口最低点/最高点的绝对价差，超过 threshold_abs（元/克）即报警。"""
    stats = window_stats(tick["ts"], source=tick["source"])
    if not stats:
        return None
    cur = tick["cny_gram"]
    threshold = float(state["config"]["threshold_abs"])
    up_abs = cur - stats["low"]
    down_abs = stats["high"] - cur

    fire_up = up_abs >= threshold
    fire_down = down_abs >= threshold
    if not fire_up and not fire_down:
        return None

    if fire_up and (not fire_down or up_abs >= down_abs):
        return {
            "ts": tick["ts"], "iso": tick["iso"], "direction": "up", "basis": "low",
            "delta_abs": round(up_abs, 3),
            "delta_pct": round(up_abs / stats["low"] * 100, 3),
            "from_price": stats["low"], "to_price": cur, "from_iso": stats["low_iso"],
            "window_seconds": stats["window_seconds"],
            "window_high": stats["high"], "window_low": stats["low"],
        }
    return {
        "ts": tick["ts"], "iso": tick["iso"], "direction": "down", "basis": "high",
        "delta_abs": round(-down_abs, 3),
        "delta_pct": round(-down_abs / stats["high"] * 100, 3),
        "from_price": stats["high"], "to_price": cur, "from_iso": stats["high_iso"],
        "window_seconds": stats["window_seconds"],
        "window_high": stats["high"], "window_low": stats["low"],
    }


# ── 报警落地 ────────────────────────────────────────────────────────────

def fire_macos_alert(alert: dict) -> None:
    cfg = state["config"]
    up = alert["direction"] == "up"
    title = "金价激增" if up else "金价急跌"
    minutes = round(alert["window_seconds"] / 60)
    basis = f"自{minutes}分钟低点" if up else f"自{minutes}分钟高点"
    body = (f"{basis} {alert['delta_abs']:+.2f} 元 · "
            f"{alert['from_price']:.2f} → {alert['to_price']:.2f} 元/克")
    if cfg.get("notify", True):
        script = (
            f'display notification {json.dumps(body)} with title {json.dumps(title)} '
            f'subtitle "沪金" sound name {"Glass" if up else "Basso"}'
        )
        _spawn(["osascript", "-e", script])
    if cfg.get("sound", True):
        sound = "/System/Library/Sounds/Glass.aiff" if up else "/System/Library/Sounds/Sosumi.aiff"
        _spawn(["afplay", sound])


def _spawn(argv: list[str]) -> None:
    try:
        subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 系统提醒失败：{exc}", file=sys.stderr)


# ── 采集循环 ────────────────────────────────────────────────────────────

def poll_once() -> dict | None:
    quotes = fetch_quotes()
    tick = build_tick(quotes)
    if tick is None:
        raise RuntimeError("行情为空（新浪接口未返回有效价格）")

    global _last_alert_at
    with lock:
        state["latest"] = tick
        state["series"].append(tick)
        state["status"].update(
            last_ok=tick["iso"], last_error=None, ticks=state["status"]["ticks"] + 1,
            source=tick["source"],
        )
        alert = detect_spike(tick)
        if alert and tick["ts"] - _last_alert_at >= float(state["config"]["cooldown_seconds"]):
            _last_alert_at = tick["ts"]
            state["alerts"].append(alert)

    insert_tick(tick)
    if alert and state["alerts"] and state["alerts"][-1] is alert:
        insert_alert(alert)
        fire_macos_alert(alert)
        print(f"[alert] {alert['iso']} {alert['direction']} {alert['delta_abs']:+.2f} 元 "
              f"(窗口 {alert['window_low']:.2f}–{alert['window_high']:.2f})", flush=True)
    return tick


def poll_loop(stop: threading.Event) -> None:
    with lock:
        state["status"]["polling"] = True
    while not stop.is_set():
        started = time.monotonic()
        try:
            poll_once()
        except Exception as exc:  # noqa: BLE001
            with lock:
                state["status"]["last_error"] = f"{type(exc).__name__}: {exc}"
            print(f"[warn] 抓取失败：{exc}", file=sys.stderr, flush=True)
        stop.wait(max(0.5, POLL_SECONDS - (time.monotonic() - started)))
    with lock:
        state["status"]["polling"] = False


def preload_history() -> None:
    """载入近两天的点：图表要画一整天，30 分钟窗口跨零点时也要有前一日的尾巴。"""
    start = (datetime.now() - timedelta(days=1)).timestamp()
    rows = fetch_rows(start)
    with lock:
        for row in rows:
            state["series"].append(row)
        if rows:
            state["latest"] = rows[-1]
        for alert in fetch_recent_alerts(20):
            state["alerts"].append(alert)
    print(f"[info] 从 gold.db 载入 {len(rows)} 条行情 / {len(state['alerts'])} 条历史报警", flush=True)


# ── 当日曲线降采样 ──────────────────────────────────────────────────────

def downsample(points: list[dict], max_points: int) -> list[dict]:
    """按桶保留每段的最小值和最大值，采样点再多也保住折线形状与极值。

    每个桶输出 2 个点（低点+高点），所以桶数取 max_points 的一半，
    保证输出点数不会超过 max_points。
    """
    n = len(points)
    if n <= max_points:
        return points
    buckets = max(1, max_points // 2)
    bucket = max(1, -(-n // buckets))
    out: list[dict] = []
    for i in range(0, n, bucket):
        chunk = points[i:i + bucket]
        if len(chunk) == 1:
            out.append(chunk[0])
            continue
        lo = min(chunk, key=lambda p: p["cny_gram"])
        hi = max(chunk, key=lambda p: p["cny_gram"])
        out.extend([lo, hi] if lo["ts"] <= hi["ts"] else [hi, lo])
    return out


# ── HTTP ────────────────────────────────────────────────────────────────

def public_tick(tick: dict | None) -> dict | None:
    """给页面的版本：补上从 source 推出的展示字段，不下发内部键。"""
    if not tick:
        return None
    out = {k: tick.get(k) for k in TICK_COLUMNS}
    src = tick.get("source") or ""
    out["au0_stale"] = "折算" in src or "滞后" in src
    out["au0_close_iso"] = tick.get("_au0_close_iso")
    return out


def snapshot() -> dict:
    with lock:
        raw = list(state["series"])
        cfg = dict(state["config"])
        alerts = list(state["alerts"])[-20:]
        status = dict(state["status"])
        latest = state["latest"]
        stats = window_stats()

    today = datetime.now().strftime("%Y-%m-%d")
    day_points = [p for p in raw if p.get("cny_gram") and p["iso"][:10] == today]
    shown = downsample(day_points, CHART_POINTS)
    db_size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    return {
        "latest": public_tick(latest),
        "series": [public_tick(p) for p in shown],
        "series_stats": {"raw": len(day_points), "shown": len(shown),
                         "downsampled": len(day_points) > CHART_POINTS},
        "window": stats,
        "alerts": alerts,
        "config": cfg,
        "status": status,
        "paths": {"data_dir": str(DATA), "database": str(DB_PATH)},
        "db": {"size_bytes": db_size, "today_rows": len(day_points)},
        "now": time.time(),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "GoldWatch/1.2"

    def log_message(self, fmt: str, *args) -> None:  # 静音：每 3 秒一条太吵
        pass

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            self._json(snapshot())
            return
        if parsed.path == "/api/history":
            self._history()
            return
        self._static(parsed.path)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if parsed.path == "/api/config":
            with lock:
                if "threshold_abs" in body:
                    state["config"]["threshold_abs"] = float(body["threshold_abs"])
                # 旧版本用百分比阈值，收到就当没看见，避免把两套口径混在一起
                state["config"].pop("threshold_pct", None)
                for key in ("window_seconds", "cooldown_seconds"):
                    if key in body:
                        state["config"][key] = float(body[key])
                for key in ("sound", "notify"):
                    if key in body:
                        state["config"][key] = bool(body[key])
                cfg = dict(state["config"])
            save_config()
            self._json({"ok": True, "config": cfg})
            return
        if parsed.path == "/api/test-alert":
            self._test_alert(body)
            return
        self._json({"error": "unknown endpoint"}, status=404)

    def _test_alert(self, body: dict) -> None:
        stats = window_stats() or {}
        direction = body.get("direction", "up")
        # 默认按配置的绝对阈值造一条刚好达标的报警
        amount = float(body.get("delta_abs") or state["config"]["threshold_abs"])
        low = stats.get("low", 781.2)
        high = stats.get("high", 788.0)
        if direction == "up":
            from_price, to_price = low, round(low + amount, 2)
            from_iso = stats.get("low_iso", "")
        else:
            from_price, to_price = high, round(high - amount, 2)
            from_iso = stats.get("high_iso", "")
        fake = {
            "ts": time.time(),
            "iso": datetime.now().isoformat(timespec="seconds"),
            "direction": direction,
            "basis": "low" if direction == "up" else "high",
            "delta_abs": round(amount if direction == "up" else -amount, 3),
            "delta_pct": round((amount / from_price) * 100 * (1 if direction == "up" else -1), 3),
            "from_price": from_price,
            "to_price": to_price,
            "from_iso": from_iso,
            "window_seconds": int(state["config"]["window_seconds"]),
            "window_high": high,
            "window_low": low,
            "simulated": True,
        }
        with lock:
            state["alerts"].append(fake)
        fire_macos_alert(fake)
        self._json({"ok": True, "alert": fake})

    def _history(self) -> None:
        rows = db().execute(
            "SELECT ts,iso,cny_gram,source,xau_usd,usdcny FROM ticks "
            "ORDER BY ts DESC LIMIT 20000"
        ).fetchall()
        items = [dict(r) for r in reversed(rows)]
        self._json({
            "count": len(items),
            "rows": downsample(items, 4000),
            "db": str(DB_PATH),
            "range": {"from": items[0]["iso"] if items else None,
                      "to": items[-1]["iso"] if items else None},
        })

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (WEB / rel).resolve()
        if not str(target).startswith(str(WEB.resolve())) or not target.is_file():
            self.send_error(404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
        }.get(target.suffix, "application/octet-stream")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj: dict, status: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-poll", action="store_true")
    args = ap.parse_args()

    load_config()
    init_db()
    import_legacy_jsonl()
    if not args.no_poll:
        preload_history()
        stop = threading.Event()
        threading.Thread(target=poll_loop, args=(stop,), daemon=True).start()
    else:
        state["status"]["polling"] = False

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"金价观测台 http://{args.host}:{args.port}  （数据库 {DB_PATH}）", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n退出")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()