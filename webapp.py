"""주식 추천 웹사이트.

- 로그인 방법 두 가지: 디스코드 로그인(DISCORD_CLIENT_SECRET) / 접속 코드(SITE_PASSWORD).
  둘 다 없으면 사이트는 꺼져 있어요(주소로 들어가도 404).
- 디스코드로 로그인하면 그 서버 멤버만 들어오고, 본인 자산만 볼 수 있어요.
  디스코드 로그인을 켜 두면 접속 코드는 "구경만"(시세·추천·소식) 하는 손님용이 돼요.
- 봇과 같은 서버에서 돌아가서 DB 키는 브라우저로 나가지 않아요. 화면에는 가공된 값만 보내요.
- 읽기 전용이에요. 사이트에서 주식을 사고팔거나 데이터를 바꿀 수는 없어요.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta

from flask import Blueprint, jsonify, redirect, request, session, abort, send_file

import advisor

bp = Blueprint("dash", __name__, url_prefix="/dash")
CTX: dict = {}  # bot.py 가 준비되면 채워 줘요 (get_stock, guild_name, member_name, next_tick_ts, sector_of, tick_minutes)
_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")

# 로그인 실패 제한: 같은 접속자 8번 / 전체 60번 틀리면 10분 동안 막아요
_fails: dict = {}
_global_fails: list = []
WINDOW = 600
PER_IP = 8
GLOBAL_MAX = 60


def _password() -> str:
    return os.environ.get("SITE_PASSWORD", "")


def _oauth_on() -> bool:
    return bool(os.environ.get("DISCORD_CLIENT_SECRET"))


def _base_url() -> str:
    """사이트 주소. Render 에서는 항상 https:// 로 맞춰요 (http 로 적어도, 스킴을 빼도 https 로 보정)."""
    u = (os.environ.get("SITE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if not u:
        return ""
    if "://" not in u:
        u = "https://" + u
    local = re.match(r"^http://(localhost|127\.0\.0\.1)(:|/|$)", u)
    if u.startswith("http://") and not local:
        u = "https://" + u[len("http://"):]
    return u


def _redirect_uri() -> str:
    return _base_url() + "/dash/callback"


def _client_id() -> str:
    cid = os.environ.get("DISCORD_CLIENT_ID")
    if cid:
        return cid
    fn = CTX.get("client_id")
    return str(fn() or "") if fn else ""


def register(app) -> None:
    pw = _password()
    if not pw and not _oauth_on():
        print("웹사이트: SITE_PASSWORD / DISCORD_CLIENT_SECRET 가 없어서 꺼져 있어요.")
        return
    secret = os.environ.get("SITE_SECRET") or hashlib.sha256(
        ("site:" + pw + ":" + os.environ.get("DISCORD_CLIENT_SECRET", "") + ":" + os.environ.get("DISCORD_TOKEN", "")).encode()
    ).hexdigest()
    # Render 같은 리버스 프록시 뒤에서는 X-Forwarded-Proto/Host 를 믿어야 https 주소가 유지돼요
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config["PREFERRED_URL_SCHEME"] = "https"
    app.secret_key = secret  # 비밀번호/시크릿이 바뀌면 이전 로그인은 모두 풀려요
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SITE_INSECURE_COOKIE") != "1",
        SESSION_COOKIE_NAME="dash_session",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )
    app.register_blueprint(bp)
    if _oauth_on() and not _base_url():
        print("웹사이트: 디스코드 로그인에 SITE_URL(예: https://내서비스.onrender.com)이 필요해요.")
    print(f"웹사이트: /dash 로 열려 있어요. (디스코드 로그인 {'켜짐' if _oauth_on() else '꺼짐'}, 접속 코드 {'켜짐' if pw else '꺼짐'})")


def set_context(**kw) -> None:
    CTX.update(kw)


def _client_key() -> str:
    xff = request.headers.get("X-Forwarded-For", "")
    return (xff.split(",")[-1].strip() if xff else request.remote_addr) or "?"


def _blocked(key: str) -> bool:
    now = time.time()
    _global_fails[:] = [t for t in _global_fails if now - t < WINDOW]
    mine = [t for t in _fails.get(key, []) if now - t < WINDOW]
    _fails[key] = mine
    if len(_fails) > 2000:  # 메모리가 무한히 늘지 않게
        _fails.clear()
    return len(mine) >= PER_IP or len(_global_fails) >= GLOBAL_MAX


def _uid() -> str:
    return session.get("uid") or ""


def _authed() -> bool:
    return bool(session.get("uid")) or (session.get("ok") == 1 and bool(_password()))


@bp.after_request
def _headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "upgrade-insecure-requests"  # 혹시 http 주소가 섞여도 https 로 올려요
    return resp


LOGIN_CSS = """body{margin:0;min-height:100vh;display:grid;place-items:center;background:#1e1f22;color:#dcddde;font-family:system-ui,'Apple SD Gothic Neo','Malgun Gothic',sans-serif}
.box{background:#2b2d31;padding:28px;border-radius:12px;width:min(320px,86vw);display:grid;gap:12px}
h1{margin:0 0 4px;font-size:18px}input,button,.btn{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid #3f4147;background:#1e1f22;color:inherit}
button,.btn{background:#5865f2;border:0;cursor:pointer;text-align:center;text-decoration:none;color:#fff}.e{color:#f38ba8;font-size:13px;min-height:16px}
.sep{color:#949ba4;font-size:12px;text-align:center}"""


def _login_page(msg: str = "") -> str:
    from html import escape

    parts = []
    if _oauth_on():
        parts.append('<a class="btn" href="/dash/oauth/start">Discord로 로그인</a>')
    if _oauth_on() and _password():
        parts.append('<div class="sep">또는 접속 코드로 구경만 하기</div>')
    if _password():
        parts.append('<form method="post" action="/dash/login" style="display:grid;gap:10px">'
                     '<input type="password" name="pw" placeholder="접속 코드" autocomplete="current-password" required>'
                     '<button type="submit">들어가기</button></form>')
    return ('<!doctype html><html lang="ko"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow"><title>접속</title>'
            f"<style>{LOGIN_CSS}</style></head><body><div class=\"box\"><h1>📈 주식 도우미</h1>"
            + "".join(parts) + f'<div class="e">{escape(msg)}</div></div></body></html>')


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return _login_page(request.args.get("msg", "")[:80])
    if not _password():
        abort(404)
    key = _client_key()
    if _blocked(key):
        return _login_page("시도가 너무 많아요. 잠시 뒤에 다시 해주세요."), 429
    given = (request.form.get("pw") or "").encode("utf-8")
    if hmac.compare_digest(given, _password().encode("utf-8")):
        session.clear()
        session["ok"] = 1
        session.permanent = True
        return redirect("/dash/")
    _fails.setdefault(key, []).append(time.time())
    _global_fails.append(time.time())
    time.sleep(1)  # 무차별 대입을 늦춰요
    return _login_page("코드가 달라요."), 401


# ----- 디스코드 로그인 (OAuth2, identify 권한만 써요. 받은 토큰은 저장하지 않아요) -----
DISCORD_API = "https://discord.com/api/v10"
_UA = "DiscordBot (stock-dashboard, 1.0)"


def _http(req: urllib.request.Request) -> dict:
    req.add_header("User-Agent", _UA)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def _exchange_code(code: str) -> dict:
    body = urllib.parse.urlencode({
        "client_id": _client_id(), "client_secret": os.environ.get("DISCORD_CLIENT_SECRET", ""),
        "grant_type": "authorization_code", "code": code, "redirect_uri": _redirect_uri(),
    }).encode()
    req = urllib.request.Request(DISCORD_API + "/oauth2/token", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    return _http(req)


def _fetch_me(token: str) -> dict:
    return _http(urllib.request.Request(DISCORD_API + "/users/@me", headers={"Authorization": f"Bearer {token}"}))


@bp.route("/oauth/start")
def oauth_start():
    if not _oauth_on():
        abort(404)
    if not _base_url() or not _client_id():
        return redirect("/dash/login?msg=" + urllib.parse.quote("디스코드 로그인 설정이 덜 됐어요."))
    state = secrets.token_urlsafe(24)
    session.clear()
    session["state"] = state
    q = urllib.parse.urlencode({
        "client_id": _client_id(), "redirect_uri": _redirect_uri(), "response_type": "code",
        "scope": "identify", "state": state, "prompt": "none",
    })
    return redirect("https://discord.com/oauth2/authorize?" + q)


@bp.route("/callback")
def oauth_callback():
    if not _oauth_on():
        abort(404)
    want = session.pop("state", "")
    got = request.args.get("state", "")
    code = request.args.get("code", "")
    if not want or not got or not hmac.compare_digest(want.encode(), got.encode()) or not code:
        return redirect("/dash/login?msg=" + urllib.parse.quote("로그인이 취소됐거나 만료됐어요. 다시 해주세요."))
    try:
        tok = _exchange_code(code)
        me = _fetch_me(tok["access_token"])
        uid = str(int(me["id"]))
    except Exception as e:  # 토큰/시크릿이 로그에 남지 않게 종류만 적어요
        print(f"디스코드 로그인 실패: {type(e).__name__}")
        return redirect("/dash/login?msg=" + urllib.parse.quote("디스코드 로그인에 실패했어요. 잠시 뒤에 다시 해주세요."))
    session.clear()
    session["uid"] = uid
    session["csrf"] = secrets.token_urlsafe(24)  # 거래 요청 위조 방지용
    session["dname"] = str(me.get("global_name") or me.get("username") or "")[:40]
    session.permanent = True
    return redirect("/dash/")


@bp.route("/logout")
def logout():
    session.clear()
    return redirect("/dash/login")


@bp.route("/")
def index():
    if not _authed():
        return redirect("/dash/login")
    return send_file(_HTML, mimetype="text/html")


def _fmt(n) -> str:
    return f"{int(round(n)):,}"


def _visible_guilds(data: dict) -> list:
    """보여줄 서버 id 목록. 디스코드로 로그인했으면 본인이 멤버인 서버만 보여요."""
    ids = list(data.get("guilds", {}))
    uid = _uid()
    if uid:
        ids = [gid for gid in ids if CTX["is_member"](gid, uid)]
    return ids


def _guild_list(ids: list) -> list:
    return [{"id": gid, "name": CTX["guild_name"](gid)} for gid in ids]


def _pick_guild(data: dict, ids: list):
    gid = request.args.get("guild") or ""
    if gid not in ids:
        gid = ids[0] if ids else ""
    return gid, data.get("guilds", {}).get(gid)


def _total(g: dict, p: dict) -> int:
    return p["cash"] + sum(h["qty"] * g["stocks"][n]["price"] for n, h in p["holdings"].items() if n in g["stocks"])


def _stock_rows(g: dict) -> list:
    sector_of = CTX["sector_of"]
    secs = {n: sector_of(n, st) for n, st in g["stocks"].items()}
    news = g.get("news") or []
    rows = []
    for name, st in g["stocks"].items():
        sec = secs[name]
        peers = [g["stocks"][n] for n, s in secs.items() if s == sec and n != name] if sec != "기타" else []
        a = advisor.analyze_stock(name, st, sec, peers, news)
        prev = st.get("prev") or st["price"]
        rows.append({
            "name": name, "sector": sec, "price": st["price"], "price_s": _fmt(st["price"]),
            "diff": st["price"] - prev, "pct": round((st["price"] - prev) / prev * 100, 2) if prev else 0.0,
            "vol": round(float(st.get("vol") or 0) * 100, 1), "history": st.get("history") or [st["price"]],
            **a,
        })
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows


def _auth_info() -> dict:
    uid = _uid()
    if uid and not session.get("csrf"):
        session["csrf"] = secrets.token_urlsafe(24)  # 이전에 로그인한 사람도 거래 토큰을 받게
    return {
        "kind": "discord" if uid else "guest" if _oauth_on() else "password",
        "name": session.get("dname", "") if uid else "",
        "pick": bool(not uid and not _oauth_on()),  # 접속 코드만 쓰는 예전 방식에서만 유저를 골라 봐요
        "oauth": _oauth_on(),
        "csrf": (session.get("csrf") or "") if uid else "",
        "trade": bool(uid and CTX.get("trade")),
    }


def _short_of(n: dict) -> str:
    """웹에 보여줄 한 줄 이유. 예전에 저장된 소식은 긴 문장에서 뽑아내요."""
    if n.get("short"):
        return n["short"]
    t, kind = str(n.get("text") or ""), n.get("kind")
    fallback = lambda r: re.sub(r"(소식에|전망에|에|며)$", "", r).strip()
    strip = CTX.get("short_reason") or fallback  # 봇이 가진 '짧은 이유' 사전으로 먼저 찾아요
    if kind in ("호재", "악재"):
        m = re.match(r"^.+?, (.+?) 주가가", t)
        return strip(m.group(1)) if m else t
    if kind in ("업종호재", "업종악재"):
        m = re.search(r"업종 전체가 (.+?) (?:들썩여요|움츠러들어요)", t)
        return strip(m.group(1)) if m else t
    return {"상승세": "상승세 전환", "하락세": "하락세 전환"}.get(kind, t)


def _news_rows(g: dict, secs: dict) -> list:
    rows = []
    for n in reversed((g.get("news") or [])[-30:]):
        kind, subj = n.get("kind"), n.get("subject") or ""
        sector = n.get("sector") or (subj if str(kind).startswith("업종") else secs.get(subj, "기타"))
        rows.append({"ts": n.get("ts"), "kind": kind, "name": subj + (" 업종" if str(kind).startswith("업종") else ""),
                     "sector": sector, "pct": n.get("pct"), "short": _short_of(n)})
    return rows


@bp.route("/api/data")
def api_data():
    if not _authed():
        abort(401)
    if not CTX:
        return jsonify(error="준비 중이에요. 잠시 뒤에 다시 열어주세요."), 503
    data = CTX["get_stock"]()
    ids = _visible_guilds(data)
    auth = _auth_info()
    if not ids:
        msg = ("이 봇이 있는 서버의 멤버만 볼 수 있어요." if auth["kind"] == "discord" else "아직 주식 데이터가 없어요.")
        return jsonify(error=msg, auth=auth, guilds=[], stocks=[], news=[], players=[]), 403 if auth["kind"] == "discord" else 200
    gid, g = _pick_guild(data, ids)
    players, me = [], None
    ranked = sorted(((_total(g, p), uid) for uid, p in g.get("players", {}).items()), reverse=True)
    if auth["pick"]:
        players = [{"id": uid, "name": CTX["member_name"](gid, uid), "assets": _fmt(t)} for t, uid in ranked]
    if auth["kind"] == "discord":
        mine = g.get("players", {}).get(_uid())
        nm = CTX["member_name"](gid, _uid())
        me = {"name": session.get("dname") if nm.startswith("유저 ") and session.get("dname") else nm,
              "in_game": mine is not None}
        if mine is not None:
            me["assets"] = _fmt(_total(g, mine))
            me["rank"] = next(i for i, (_, u) in enumerate(ranked, 1) if u == _uid())
            me["of"] = len(ranked)
    return jsonify(
        auth=auth, me=me, guilds=_guild_list(ids), guild=gid, guild_name=CTX["guild_name"](gid),
        last_tick=g.get("last_tick"), next_tick=CTX["next_tick_ts"](), tick_minutes=CTX["tick_minutes"],
        stocks=_stock_rows(g),
        news=_news_rows(g, {n: CTX["sector_of"](n, st) for n, st in g["stocks"].items()}),
        players=players,
    )


@bp.route("/api/portfolio")
def api_portfolio():
    if not _authed():
        abort(401)
    if not CTX:
        return jsonify(error="준비 중이에요."), 503
    data = CTX["get_stock"]()
    ids = _visible_guilds(data)
    gid, g = _pick_guild(data, ids)
    if _uid():
        uid = _uid()  # 디스코드 로그인: 항상 내 것만 (요청에 다른 유저를 적어도 무시해요)
    elif not _oauth_on():
        uid = request.args.get("user") or ""
    else:
        return jsonify(error="디스코드로 로그인하면 내 자산을 볼 수 있어요."), 403
    p = (g or {}).get("players", {}).get(uid)
    if g is None:
        return jsonify(error="서버를 찾을 수 없어요."), 404
    if p is None:
        return jsonify(error="아직 주식 게임에 참여하지 않았어요. 디스코드에서 `/내주식`을 먼저 써보세요."), 404
    scores = {r["name"]: r["score"] for r in _stock_rows(g)}
    # 큰 숫자(자바스크립트가 정확히 못 다루는 값)는 서버에서 글자로 만들어 보내요
    values = {n: h["qty"] * g["stocks"][n]["price"] for n, h in p["holdings"].items() if n in g["stocks"]}
    total = p["cash"] + sum(values.values())
    rows = []
    for n, h in p["holdings"].items():
        if n not in g["stocks"]:
            continue
        price = g["stocks"][n]["price"]
        pnl = (price / h["avg"] - 1) * 100 if h.get("avg") else 0.0
        weight = values[n] / total * 100 if total else 0.0
        rows.append({
            "name": n, "qty": _fmt(h["qty"]), "qty_raw": str(int(h["qty"])), "avg": _fmt(h["avg"]), "price": _fmt(price),
            "value": _fmt(values[n]), "pnl": round(pnl, 2), "weight": round(weight, 1),
            "score": scores.get(n, 0), "verdict": advisor.verdict_of(scores.get(n, 0)),
            "advice": advisor.holding_advice(h, price, scores.get(n, 0), weight),
        })
    rows.sort(key=lambda r: -r["weight"])
    return jsonify(name=CTX["member_name"](gid, uid), cash=_fmt(p["cash"]), cash_raw=str(int(p["cash"])),
                   total=_fmt(total), holdings=rows)


# ----- 매수/매도 (디스코드로 로그인한 본인만, 본인 계정으로만) -----
_trade_hist: dict = {}
TRADE_PER_MIN = 20
TRADE_GAP = 1.0  # 연달아 누르기 방지(초)


def _trade_limited(uid: str) -> bool:
    now = time.time()
    hist = [t for t in _trade_hist.get(uid, []) if now - t < 60]
    if len(_trade_hist) > 5000:
        _trade_hist.clear()
    limited = len(hist) >= TRADE_PER_MIN or bool(hist and now - hist[-1] < TRADE_GAP)
    if not limited:
        hist.append(now)
    _trade_hist[uid] = hist
    return bool(limited)


@bp.route("/api/trade", methods=["POST"])
def api_trade():
    if not _authed():
        abort(401)
    uid = _uid()
    if not uid or not CTX.get("trade"):
        return jsonify(error="디스코드로 로그인해야 거래할 수 있어요."), 403
    token = request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token.encode(), (session.get("csrf") or "").encode()):
        return jsonify(error="요청이 올바르지 않아요. 페이지를 새로고침 해주세요."), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="요청이 올바르지 않아요."), 400
    side, stock, gid = body.get("side"), body.get("stock"), str(body.get("guild") or "")
    qty_s, price = str(body.get("qty") or ""), body.get("price")
    if side not in ("buy", "sell") or not isinstance(stock, str) or not 0 < len(stock) <= 60:
        return jsonify(error="요청이 올바르지 않아요."), 400
    if not qty_s.isdigit() or not 0 < len(qty_s) <= 20 or int(qty_s) < 1:
        return jsonify(error="수량은 1 이상의 숫자로 입력해주세요."), 400
    if isinstance(price, bool) or not isinstance(price, int) or price < 1:
        return jsonify(error="요청이 올바르지 않아요."), 400
    data = CTX["get_stock"]()
    if gid not in _visible_guilds(data):
        return jsonify(error="이 서버에서는 거래할 수 없어요."), 403
    if _trade_limited(uid):
        return jsonify(error="너무 빨리 누르고 있어요. 잠시 뒤에 다시 해주세요."), 429
    try:
        status, payload = CTX["trade"](gid, uid, stock, side, int(qty_s), price)
    except Exception as e:  # 원인은 로그에만 종류로 남겨요
        print(f"웹 거래 실패: {type(e).__name__}")
        return jsonify(error="지금은 거래할 수 없어요. 잠시 뒤에 다시 해주세요."), 503
    return jsonify(payload), status


def _check_order(o) -> str:
    """주문 하나의 모양을 확인해요. 문제가 있으면 안내 문장, 괜찮으면 빈 글자."""
    if not isinstance(o, dict):
        return "요청이 올바르지 않아요."
    stock, side, qty, price = o.get("stock"), o.get("side"), str(o.get("qty") or ""), o.get("price")
    if side not in ("buy", "sell") or not isinstance(stock, str) or not 0 < len(stock) <= 60:
        return "요청이 올바르지 않아요."
    if not qty.isdigit() or not 0 < len(qty) <= 20 or int(qty) < 1:
        return "수량은 1 이상의 숫자로 입력해주세요."
    if isinstance(price, bool) or not isinstance(price, int) or price < 1:
        return "요청이 올바르지 않아요."
    return ""


MAX_BATCH = 20


@bp.route("/api/trade_batch", methods=["POST"])
def api_trade_batch():
    if not _authed():
        abort(401)
    uid = _uid()
    if not uid or not CTX.get("trade_batch"):
        return jsonify(error="디스코드로 로그인해야 거래할 수 있어요."), 403
    token = request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token.encode(), (session.get("csrf") or "").encode()):
        return jsonify(error="요청이 올바르지 않아요. 페이지를 새로고침 해주세요."), 403
    body = request.get_json(silent=True)
    orders, gid = (body or {}).get("orders"), str((body or {}).get("guild") or "")
    if not isinstance(orders, list) or not 1 <= len(orders) <= MAX_BATCH:
        return jsonify(error=f"한 번에 1~{MAX_BATCH}개까지만 거래할 수 있어요."), 400
    for o in orders:
        err = _check_order(o)
        if err:
            return jsonify(error=err), 400
    if len({o["stock"] for o in orders}) != len(orders):
        return jsonify(error="같은 종목은 한 번에 하나만 거래할 수 있어요."), 400
    data = CTX["get_stock"]()
    if gid not in _visible_guilds(data):
        return jsonify(error="이 서버에서는 거래할 수 없어요."), 403
    if _trade_limited(uid):
        return jsonify(error="너무 빨리 누르고 있어요. 잠시 뒤에 다시 해주세요."), 429
    clean = [{"stock": o["stock"], "side": o["side"], "qty": int(str(o["qty"])), "price": o["price"]} for o in orders]
    try:
        status, payload = CTX["trade_batch"](gid, uid, clean)
    except Exception as e:
        print(f"웹 일괄 거래 실패: {type(e).__name__}")
        return jsonify(error="지금은 거래할 수 없어요. 잠시 뒤에 다시 해주세요."), 503
    return jsonify(payload), status
