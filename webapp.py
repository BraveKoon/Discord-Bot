"""주식 추천 웹사이트 (비밀번호를 아는 사람만 볼 수 있어요).

- SITE_PASSWORD 환경변수가 없으면 사이트는 꺼져 있어요(주소로 들어가도 404).
- 봇과 같은 서버에서 돌아가서 DB 키는 브라우저로 나가지 않아요. 화면에는 가공된 값만 보내요.
- 읽기 전용이에요. 사이트에서 주식을 사고팔거나 데이터를 바꿀 수는 없어요.
"""
import hashlib
import hmac
import os
import time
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


def register(app) -> None:
    pw = _password()
    if not pw:
        print("웹사이트: SITE_PASSWORD 가 없어서 꺼져 있어요.")
        return
    secret = os.environ.get("SITE_SECRET") or hashlib.sha256(
        ("site:" + pw + ":" + os.environ.get("DISCORD_TOKEN", "")).encode()
    ).hexdigest()
    app.secret_key = secret  # 비밀번호가 바뀌면 이전 로그인은 모두 풀려요
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SITE_INSECURE_COOKIE") != "1",
        SESSION_COOKIE_NAME="dash_session",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )
    app.register_blueprint(bp)
    print("웹사이트: /dash 로 열려 있어요.")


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


def _authed() -> bool:
    return session.get("ok") == 1


@bp.after_request
def _headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


LOGIN_HTML = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>접속</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#1e1f22;color:#dcddde;font-family:system-ui,'Apple SD Gothic Neo','Malgun Gothic',sans-serif}
form{background:#2b2d31;padding:28px;border-radius:12px;width:min(320px,86vw);display:grid;gap:12px}
h1{margin:0 0 4px;font-size:18px}input,button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid #3f4147;background:#1e1f22;color:inherit}
button{background:#5865f2;border:0;cursor:pointer}.e{color:#f38ba8;font-size:13px;min-height:16px}
</style></head><body><form method="post" action="/dash/login"><h1>📈 주식 도우미</h1>
<input type="password" name="pw" placeholder="접속 코드" autofocus autocomplete="current-password" required>
<div class="e">__MSG__</div><button type="submit">들어가기</button></form></body></html>"""


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return LOGIN_HTML.replace("__MSG__", "")
    key = _client_key()
    if _blocked(key):
        return LOGIN_HTML.replace("__MSG__", "시도가 너무 많아요. 잠시 뒤에 다시 해주세요."), 429
    given = (request.form.get("pw") or "").encode("utf-8")
    if hmac.compare_digest(given, _password().encode("utf-8")):
        session.clear()
        session["ok"] = 1
        session.permanent = True
        return redirect("/dash/")
    _fails.setdefault(key, []).append(time.time())
    _global_fails.append(time.time())
    time.sleep(1)  # 무차별 대입을 늦춰요
    return LOGIN_HTML.replace("__MSG__", "코드가 달라요."), 401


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


def _guild_list(data: dict) -> list:
    return [{"id": gid, "name": CTX["guild_name"](gid)} for gid in data.get("guilds", {})]


def _pick_guild(data: dict):
    gid = request.args.get("guild") or ""
    guilds = data.get("guilds", {})
    if gid not in guilds:
        gid = next(iter(guilds), "")
    return gid, guilds.get(gid)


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


@bp.route("/api/data")
def api_data():
    if not _authed():
        abort(401)
    if not CTX:
        return jsonify(error="준비 중이에요. 잠시 뒤에 다시 열어주세요."), 503
    data = CTX["get_stock"]()
    gid, g = _pick_guild(data)
    if g is None:
        return jsonify(guilds=[], stocks=[], news=[], players=[])
    players = []
    for uid, p in g.get("players", {}).items():
        total = p["cash"] + sum(h["qty"] * g["stocks"][n]["price"] for n, h in p["holdings"].items() if n in g["stocks"])
        players.append((total, uid))
    players.sort(reverse=True)
    return jsonify(
        guilds=_guild_list(data), guild=gid, guild_name=CTX["guild_name"](gid),
        last_tick=g.get("last_tick"), next_tick=CTX["next_tick_ts"](), tick_minutes=CTX["tick_minutes"],
        stocks=_stock_rows(g),
        news=list(reversed((g.get("news") or [])[-20:])),
        players=[{"id": uid, "name": CTX["member_name"](gid, uid), "assets": _fmt(t)} for t, uid in players],
    )


@bp.route("/api/portfolio")
def api_portfolio():
    if not _authed():
        abort(401)
    if not CTX:
        return jsonify(error="준비 중이에요."), 503
    data = CTX["get_stock"]()
    gid, g = _pick_guild(data)
    p = (g or {}).get("players", {}).get(request.args.get("user") or "")
    if g is None or p is None:
        return jsonify(error="유저를 찾을 수 없어요."), 404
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
            "name": n, "qty": _fmt(h["qty"]), "avg": _fmt(h["avg"]), "price": _fmt(price),
            "value": _fmt(values[n]), "pnl": round(pnl, 2), "weight": round(weight, 1),
            "score": scores.get(n, 0), "verdict": advisor.verdict_of(scores.get(n, 0)),
            "advice": advisor.holding_advice(h, price, scores.get(n, 0), weight),
        })
    rows.sort(key=lambda r: -r["weight"])
    return jsonify(name=CTX["member_name"](gid, request.args.get("user")), cash=_fmt(p["cash"]),
                   total=_fmt(total), holdings=rows)
