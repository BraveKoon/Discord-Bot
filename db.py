"""봇 데이터 저장소 (Supabase / 로컬 json 겸용).

동작 방식
- 메모리가 원본이에요. 시작할 때 DB에서 한 번 불러오고, 명령어는 메모리에서만 읽고 써요.
- save_*() 가 불리면 "바뀐 행"만 계산해서(스냅샷과 비교) 모아서 저장해요.
  그래서 삭제(전량 매도, 종목 삭제, 초기화, 설정 해제)도 자동으로 DB에 반영되고,
  같은 행을 여러 번 바꿔도 마지막 상태만 저장돼요.
- 저장은 별도 스레드에서 하고, 실패하면 재시도 + 로그를 남겨요. 실패한 변경은 다음 주기에 다시 시도해요.
- 거래 기록(trade_log)은 "추가만 하는 큐"예요. 실패하면 큐에 남겨 두고 나중에 다시 보내요.
- 시작할 때 DB 불러오기에 실패하면 불러오기에 성공할 때까지 DB 쓰기를 막아요.
  (기본값 데이터가 진짜 데이터를 덮어쓰는 사고 방지)
- SUPABASE_URL / SUPABASE_KEY 가 없을 때만 예전처럼 로컬 json 파일로 동작해요.
"""
import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone

log = logging.getLogger("botdb")
if not log.handlers:  # discord.py 의 로그 설정은 'discord' 로거만 건드려서, 이 로거는 직접 출력 설정
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

DEFAULT_START_CASH = 1_000_000
PAGE = 1000  # PostgREST 한 번에 최대 1000행
BATCH = 500
FLUSH_DELAY = 3.0  # 돈/주식 변동은 이 시간 안에 모아서 저장
PERIODIC = 15.0  # 실패한 저장 재시도용 점검 주기
RETRIES = 3
RETRY_LOAD_SECONDS = 30
TRADE_QUEUE_MAX = 20000

# 테이블 -> 기본키 컬럼 (upsert의 on_conflict 와 schema.sql 의 PK 순서가 똑같아야 해요)
TABLES = {
    "stock_guilds": ("guild_id",),
    "stocks": ("guild_id", "name"),
    "stock_players": ("guild_id", "user_id"),
    "stock_holdings": ("guild_id", "user_id", "stock_name"),
    "prob_roulette": ("guild_id", "user_id"),
    "alert_config": ("guild_id",),
    "delete_log_config": ("guild_id",),
}
TRADE_COLUMNS = (
    "event_id", "guild_id", "user_id", "kind", "stock_name", "qty", "price",
    "amount", "cash_after", "profit", "counterparty_id", "note", "created_at",
)


def _brief(e: Exception) -> str:
    return f"{type(e).__name__}: {str(e)[:200]}"


def _int(v, default=0) -> int:
    if isinstance(v, int) and not isinstance(v, bool):
        return v  # 2**53 이 넘는 큰 정수도 float 을 거치지 않고 그대로 유지
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return default


def _float(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _copy(obj):
    return json.loads(json.dumps(obj))


def add_event(g: dict, user_id, kind: str, stock_name=None, qty=None, price=None,
              amount=None, cash_after=None, profit=None, counterparty_id=None, note=None):
    """거래 기록 한 줄을 서버 데이터(g)에 임시로 붙여 둬요. save_stock() 때 큐로 옮겨져요.
    기록 때문에 명령어가 실패하는 일이 없도록 절대 예외를 던지지 않아요."""
    try:
        g.setdefault("_log", []).append({
            "event_id": str(uuid.uuid4()),
            "user_id": str(user_id),
            "kind": kind,
            "stock_name": stock_name,
            "qty": None if qty is None else int(qty),
            "price": None if price is None else int(price),
            "amount": None if amount is None else int(amount),
            "cash_after": None if cash_after is None else int(cash_after),
            "profit": None if profit is None else float(profit),
            "counterparty_id": None if counterparty_id is None else str(counterparty_id),
            "note": note,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
    except Exception as e:  # pragma: no cover
        log.warning("거래 기록 생성 실패(무시): %s", _brief(e))


class Store:
    def __init__(self, start_cash: int = DEFAULT_START_CASH, files: dict = None):
        self.start_cash = start_cash
        self.files = files or {}  # 로컬 모드용 {"stock":..., "prob":..., "alert":..., "dlog":...}
        url = (os.getenv("SUPABASE_URL") or "").strip()
        key = (os.getenv("SUPABASE_KEY") or "").strip()
        self._url, self._key = url, key
        self.local = not (url and key)
        self._client = None

        self.stock = {"guilds": {}}
        self.prob: dict = {}
        self.alert: dict = {}
        self.dlog: dict = {}

        self.loaded = False
        self.closed = False
        self.snap = {t: {} for t in TABLES}
        self._trades: list = []
        self._local_last: dict = {}
        self._lock = None
        self._timer = None
        self._tasks = set()
        self._warned_unloaded = False

    # ---------- 앱이 쓰는 API ----------
    def get_stock(self) -> dict:
        return _copy(self.stock)

    def save_stock(self, data: dict) -> None:
        events = []
        for gid, g in data.get("guilds", {}).items():
            ev = g.pop("_log", None)
            if ev:
                events.extend(dict(e, guild_id=str(gid)) for e in ev)
        self.stock = data
        if events:
            if self.loaded:
                self._queue_trades(events)
            else:
                log.warning("DB를 아직 못 불러와서 거래 기록 %d건을 버렸어요.", len(events))
        self._touch()

    def get_prob(self) -> dict:
        return _copy(self.prob)

    def save_prob(self, data: dict) -> None:
        self.prob = data
        self._touch(0)

    def get_alert(self) -> dict:
        return _copy(self.alert)

    def save_alert(self, data: dict) -> None:
        self.alert = data
        self._touch(0)

    def get_dlog(self) -> dict:
        return _copy(self.dlog)

    def save_dlog(self, data: dict) -> None:
        self.dlog = data
        self._touch(0)

    # ---------- 시작 / 종료 ----------
    async def start(self) -> None:
        self._lock = asyncio.Lock()
        if self.local:
            log.warning("SUPABASE_URL/SUPABASE_KEY 가 없어서 로컬 json 파일 모드로 동작해요. (재배포하면 데이터가 사라질 수 있어요)")
            self.load_local_files()
            self.loaded = True
        else:
            if not await self._try_load():
                log.error("DB 불러오기에 실패했어요. 성공할 때까지 DB 쓰기를 막고 %d초마다 다시 시도해요.", RETRY_LOAD_SECONDS)
                self._bg(self._load_retry())
        self._bg(self._periodic())

    async def shutdown(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self.loaded:
            log.error("DB를 불러오지 못한 상태라 종료 저장을 건너뛰어요. (기존 DB 데이터 보호)")
            return
        for _ in range(3):
            try:
                if not await self.flush(force=True):
                    break
            except Exception as e:
                log.error("종료 저장 중 오류: %s", _brief(e))
                break
        log.info("종료 저장 완료.")

    def flush_sync(self) -> None:
        """이벤트 루프가 없을 때(프로세스 종료 직전) 남은 변경분을 마지막으로 저장해요."""
        if not self.loaded:
            return
        try:
            plan = self._plan()
            if plan:
                self._apply(self._execute(plan))
        except Exception as e:
            log.error("마지막 저장 중 오류: %s", _brief(e))

    # ---------- 불러오기 ----------
    async def _try_load(self) -> bool:
        tables = await asyncio.to_thread(self._fetch_all)
        if tables is None:
            return False
        self._apply_loaded(tables)
        return True

    async def _load_retry(self):
        while not self.loaded and not self.closed:
            await asyncio.sleep(RETRY_LOAD_SECONDS)
            if await self._try_load():
                log.warning("DB 불러오기에 성공했어요. 그동안 메모리에서만 바뀐 내용은 DB 기준으로 되돌렸어요.")

    def _get_client(self):
        if self._client is None:
            from supabase import create_client
            self._client = create_client(self._url, self._key)
        return self._client

    def _retry(self, what, fn, tries=RETRIES):
        """(성공 여부, 결과). 예외는 밖으로 안 던져요."""
        for i in range(tries):
            try:
                return True, fn()
            except Exception as e:
                log.warning("Supabase %s 실패 (%d/%d): %s", what, i + 1, tries, _brief(e))
                if i < tries - 1:
                    time.sleep(1.5 ** i)
        return False, None

    def _send(self, label, chunk, call):
        """chunk 를 한 번에 보내요. 실패하면 한 줄씩 나눠 보내서, 문제 있는 행 하나가
        나머지를 막지 않게 해요. (연속 3번 실패하면 DB 장애로 보고 멈춰요)
        성공한 항목들을 돌려줘요."""
        ok, _ = self._retry(label, lambda: call(chunk))
        if ok:
            return list(chunk)
        if len(chunk) == 1:
            return []
        done, fails = [], 0
        for item in chunk:
            ok, _ = self._retry(label, lambda item=item: call([item]), tries=1)
            if ok:
                done.append(item)
                fails = 0
            else:
                fails += 1
                if fails >= 3:
                    break
        return done

    def _fetch_all(self):
        out = {}
        for table, keys in TABLES.items():
            rows = []
            start = 0
            while True:
                def page(start=start):
                    q = self._get_client().table(table).select("*")
                    for k in keys:
                        q = q.order(k)
                    return q.range(start, start + PAGE - 1).execute().data or []
                ok, part = self._retry(f"{table} 불러오기", page)
                if not ok:
                    return None
                rows.extend(part)
                if len(part) < PAGE:
                    break
                start += PAGE
            out[table] = rows
        return out

    def _apply_loaded(self, tables: dict) -> None:
        self.stock, self.prob, self.alert, self.dlog = self.rows_to_state(tables)
        self.snap = self.build_rows()
        self.loaded = True
        log.info(
            "DB 불러오기 완료: 서버 %d개, 종목 %d개, 유저 %d명",
            len(tables["stock_guilds"]), len(tables["stocks"]), len(tables["stock_players"]),
        )

    # ---------- 행 <-> 메모리 변환 ----------
    def rows_to_state(self, tables: dict):
        """DB 행들을 메모리 구조로 바꿔요. 없는 값은 기본값, 모르는 컬럼은 extra 로 보존해요."""
        guilds: dict = {}

        def guild(gid):
            return guilds.setdefault(str(gid), {"stocks": {}, "players": {}, "last_event": ""})

        for r in tables.get("stock_guilds", []):
            g = guild(r.get("guild_id"))
            g["last_event"] = r.get("last_event") or ""
            g.update(r.get("extra") or {})
        for r in tables.get("stocks", []):
            price = _int(r.get("price"), 100)
            st = {
                "price": price,
                "prev": _int(r.get("prev"), price),
                "base": _int(r.get("base"), price),
                "vol": _float(r.get("vol"), 0.02),
                "history": [_int(x) for x in (r.get("history") or [price])] or [price],
            }
            st.update(r.get("extra") or {})
            guild(r.get("guild_id"))["stocks"][r.get("name")] = st
        for r in tables.get("stock_players", []):
            p = {
                "cash": _int(r.get("cash"), self.start_cash),
                "holdings": {},
                "last_bonus": _float(r.get("last_bonus"), 0),
            }
            p.update(r.get("extra") or {})
            guild(r.get("guild_id"))["players"][str(r.get("user_id"))] = p
        for r in tables.get("stock_holdings", []):
            p = guild(r.get("guild_id"))["players"].get(str(r.get("user_id")))
            if p is None:
                log.warning("주인 없는 보유 주식 행을 건너뛰었어요: %s", r)
                continue
            p["holdings"][r.get("stock_name")] = {
                "qty": _int(r.get("qty")), "avg": _float(r.get("avg")),
            }
        prob = {
            f"{r.get('guild_id')}:{r.get('user_id')}": r.get("items") or []
            for r in tables.get("prob_roulette", [])
        }
        alert = {
            str(r.get("guild_id")): {"channel": r.get("channel_id"), "role": r.get("role_id")}
            for r in tables.get("alert_config", [])
        }
        dlog = {str(r.get("guild_id")): r.get("channel_id") for r in tables.get("delete_log_config", [])}
        return {"guilds": guilds}, prob, alert, dlog

    def normalize_state(self) -> None:
        """로컬 json 처럼 키가 빠져 있을 수 있는 데이터에 기본값을 채워요."""
        rows = self.build_rows()
        tables = {t: list(v.values()) for t, v in rows.items()}
        self.stock, self.prob, self.alert, self.dlog = self.rows_to_state(tables)

    def build_rows(self) -> dict:
        """메모리 상태 -> {테이블: {키튜플: 행}}. 이벤트 루프에서 새 dict 로 만들어서 스레드가 안전하게 써요."""
        rows = {t: {} for t in TABLES}
        for gid, g in (self.stock.get("guilds") or {}).items():
            gid = str(gid)
            rows["stock_guilds"][(gid,)] = {
                "guild_id": gid,
                "last_event": g.get("last_event") or "",
                "extra": {k: v for k, v in g.items() if k not in ("stocks", "players", "last_event", "_log")},
            }
            for name, st in (g.get("stocks") or {}).items():
                price = _int(st.get("price"), 100)
                rows["stocks"][(gid, name)] = {
                    "guild_id": gid, "name": name,
                    "price": price,
                    "prev": _int(st.get("prev"), price),
                    "base": _int(st.get("base"), price),
                    "vol": _float(st.get("vol"), 0.02),
                    "history": [_int(x) for x in (st.get("history") or [price])],
                    "extra": {k: v for k, v in st.items() if k not in ("price", "prev", "base", "vol", "history")},
                }
            for uid, p in (g.get("players") or {}).items():
                uid = str(uid)
                rows["stock_players"][(gid, uid)] = {
                    "guild_id": gid, "user_id": uid,
                    "cash": _int(p.get("cash"), self.start_cash),
                    "last_bonus": _float(p.get("last_bonus"), 0),
                    "extra": {k: v for k, v in p.items() if k not in ("cash", "holdings", "last_bonus")},
                }
                for name, h in (p.get("holdings") or {}).items():
                    rows["stock_holdings"][(gid, uid, name)] = {
                        "guild_id": gid, "user_id": uid, "stock_name": name,
                        "qty": _int(h.get("qty")), "avg": _float(h.get("avg")),
                    }
        for key, items in self.prob.items():
            if ":" not in key:
                continue
            gid, uid = key.split(":", 1)
            rows["prob_roulette"][(gid, uid)] = {
                "guild_id": gid, "user_id": uid, "items": [list(i) for i in (items or [])],
            }
        for gid, cfg in self.alert.items():
            if not cfg or cfg.get("channel") is None:
                continue
            role = cfg.get("role")
            rows["alert_config"][(str(gid),)] = {
                "guild_id": str(gid), "channel_id": int(cfg["channel"]),
                "role_id": int(role) if role else None,
            }
        for gid, ch in self.dlog.items():
            if ch is None:
                continue
            rows["delete_log_config"][(str(gid),)] = {"guild_id": str(gid), "channel_id": int(ch)}
        return rows

    # ---------- 저장 계획 / 실행 ----------
    def _queue_trades(self, events: list) -> None:
        self._trades.extend(events)
        if len(self._trades) > TRADE_QUEUE_MAX:
            drop = len(self._trades) - TRADE_QUEUE_MAX
            del self._trades[:drop]
            log.error("거래 기록 대기열이 가득 차서 오래된 %d건을 버렸어요. (DB 연결 문제를 확인하세요)", drop)

    def _plan(self):
        """바뀐 것(추가/수정/삭제)과 보낼 거래 기록을 계산해요. 할 일이 없으면 None."""
        trades = [{c: e.get(c) for c in TRADE_COLUMNS} for e in self._trades[: BATCH * 4]]
        if self.local:
            files = {}
            for key, obj, indent in (
                ("stock", self.stock, None), ("prob", self.prob, 2),
                ("alert", self.alert, 2), ("dlog", self.dlog, 2),
            ):
                path = self.files.get(key)
                if not path:
                    continue
                text = json.dumps(obj, ensure_ascii=False, indent=indent)
                if self._local_last.get(path) != text:
                    files[path] = text
            if not files and not trades:
                return None
            return {"local": True, "files": files, "trades": trades}
        cur_all = self.build_rows()
        changes = {}
        for t, keys in TABLES.items():
            cur, old = cur_all[t], self.snap[t]
            ups = [(k, r) for k, r in cur.items() if old.get(k) != r]
            dels = [k for k in old if k not in cur]
            if ups or dels:
                changes[t] = (ups, dels)
        if not changes and not trades:
            return None
        return {"local": False, "changes": changes, "trades": trades}

    def _execute(self, plan: dict) -> dict:
        """스레드에서 실행해요. 성공한 것만 result 에 담아 돌려줘요."""
        if plan["local"]:
            return self._execute_local(plan)
        result = {"upserted": {}, "deleted": {}, "trade_ids": []}
        for t, (ups, dels) in plan["changes"].items():
            keys = TABLES[t]
            # 삭제: 앞쪽 키가 같은 것끼리 묶어서 마지막 컬럼을 in_ 으로 한 번에 지워요
            groups: dict = {}
            for k in dels:
                groups.setdefault(k[:-1], []).append(k)
            for prefix, ks in groups.items():
                for i in range(0, len(ks), BATCH):
                    chunk = ks[i:i + BATCH]

                    def delete(prefix=prefix, chunk=chunk):
                        q = self._get_client().table(t).delete()
                        for col, val in zip(keys[:-1], prefix):
                            q = q.eq(col, val)
                        return q.in_(keys[-1], [k[-1] for k in chunk]).execute()
                    ok, _ = self._retry(f"{t} 삭제", delete)
                    if ok:
                        result["deleted"].setdefault(t, []).extend(chunk)
            for i in range(0, len(ups), BATCH):
                chunk = ups[i:i + BATCH]

                def upsert(part, t=t, keys=keys):
                    return self._get_client().table(t).upsert(
                        [r for _, r in part], on_conflict=",".join(keys)
                    ).execute()
                done = self._send(f"{t} 저장", chunk, upsert)
                if done:
                    result["upserted"].setdefault(t, []).extend(done)
        trades = plan["trades"]
        for i in range(0, len(trades), BATCH):
            chunk = trades[i:i + BATCH]

            def insert(part):
                return self._get_client().table("trade_log").upsert(
                    part, on_conflict="event_id", ignore_duplicates=True
                ).execute()
            done = self._send("trade_log 저장", chunk, insert)
            result["trade_ids"].extend(r["event_id"] for r in done)
        return result

    def _execute_local(self, plan: dict) -> dict:
        result = {"local_written": {}, "trade_ids": []}
        for path, text in plan["files"].items():
            try:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(text)
                os.replace(tmp, path)
                result["local_written"][path] = text
            except OSError as e:
                log.error("로컬 파일 저장 실패 %s: %s", path, _brief(e))
        if plan["trades"]:
            path = (self.files.get("stock") or "stock_data.json").replace("stock_data.json", "trade_log.jsonl")
            try:
                with open(path, "a", encoding="utf-8") as f:
                    for row in plan["trades"]:
                        f.write(json.dumps(row, ensure_ascii=False) + "\n")
                result["trade_ids"] = [r["event_id"] for r in plan["trades"]]
            except OSError as e:
                log.error("로컬 거래 기록 저장 실패: %s", _brief(e))
        return result

    def _apply(self, result: dict) -> None:
        """성공한 항목만 스냅샷/큐에 반영해요. (이벤트 루프에서 호출)"""
        for t, ks in result.get("deleted", {}).items():
            for k in ks:
                self.snap[t].pop(k, None)
        for t, ups in result.get("upserted", {}).items():
            for k, r in ups:
                self.snap[t][k] = r
        sent = set(result.get("trade_ids", ()))
        if sent:
            self._trades = [e for e in self._trades if e.get("event_id") not in sent]
        self._local_last.update(result.get("local_written", {}))

    async def flush(self, force: bool = False) -> bool:
        """바뀐 게 있으면 저장하고 True. 할 일이 없거나 아직 불러오기 전이면 False."""
        if not self.loaded:
            if not self._warned_unloaded:
                log.warning("DB를 아직 불러오지 못해서 저장을 보류해요.")
                self._warned_unloaded = True
            return False
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            plan = self._plan()
            if plan is None:
                return False
            result = await asyncio.to_thread(self._execute, plan)
            self._apply(result)
            return True

    # ---------- 예약 / 백그라운드 ----------
    def _bg(self, coro) -> None:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _touch(self, delay: float = FLUSH_DELAY) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 루프가 없으면(마이그레이션 등) 호출한 쪽이 직접 flush 해요
        if self.closed:
            return
        if delay <= 0:
            self._bg(self._safe_flush())
        elif self._timer is None:
            self._timer = loop.call_later(delay, self._fire)

    def _fire(self) -> None:
        self._timer = None
        self._bg(self._safe_flush())

    async def _safe_flush(self) -> None:
        try:
            await self.flush()
        except Exception as e:
            log.error("저장 중 오류(다음 주기에 다시 시도): %s", _brief(e))

    async def _periodic(self) -> None:
        while not self.closed:
            await asyncio.sleep(PERIODIC)
            await self._safe_flush()

    # ---------- 로컬 json 모드 / 마이그레이션 ----------
    def load_local_files(self) -> None:
        def read(key, default):
            path = self.files.get(key)
            if not path:
                return default
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                return data if isinstance(data, type(default)) else default
            except (FileNotFoundError, json.JSONDecodeError):
                return default

        self.stock = read("stock", {"guilds": {}})
        self.stock.setdefault("guilds", {})
        self.prob = read("prob", {})
        self.alert = read("alert", {})
        self.dlog = read("dlog", {})
        self.normalize_state()
        for key, obj, indent in (
            ("stock", self.stock, None), ("prob", self.prob, 2),
            ("alert", self.alert, 2), ("dlog", self.dlog, 2),
        ):
            if self.files.get(key):
                self._local_last[self.files[key]] = json.dumps(obj, ensure_ascii=False, indent=indent)

    def is_synced(self) -> bool:
        """메모리의 변경분이 전부 저장돼 있으면 True. (불러오기 전이면 False)"""
        return self.loaded and self._plan() is None

    def export_guild(self, guild_id) -> dict:
        """한 서버의 데이터를 백업용 dict 로 만들어요. (migrate_to_supabase.py --backup 으로 복원 가능)"""
        gid = str(guild_id)
        g = (self.stock.get("guilds") or {}).get(gid)
        return {
            "format": 1,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "guild_id": gid,
            "stock_data": {"guilds": {gid: _copy(g)} if g else {}},
            "prob_roulette": {k: _copy(v) for k, v in self.prob.items() if k.startswith(f"{gid}:")},
            "alert_config": {gid: _copy(self.alert[gid])} if gid in self.alert else {},
            "delete_log_config": {gid: self.dlog[gid]} if gid in self.dlog else {},
        }

    def load_bundle(self, bundle: dict) -> None:
        """export_guild() 로 만든 백업 dict 를 메모리로 불러와요."""
        self.stock = bundle.get("stock_data") or {"guilds": {}}
        self.stock.setdefault("guilds", {})
        self.prob = bundle.get("prob_roulette") or {}
        self.alert = bundle.get("alert_config") or {}
        self.dlog = bundle.get("delete_log_config") or {}
        self.normalize_state()

    def count_remote_rows(self) -> dict:
        """마이그레이션 전에 DB에 이미 데이터가 있는지 확인해요. 실패하면 예외."""
        out = {}
        for t in TABLES:
            res = self._get_client().table(t).select("*", count="exact").limit(1).execute()
            out[t] = res.count or 0
        return out

    def push_all(self) -> dict:
        """메모리 전체를 DB에 upsert 해요(삭제 없음). 실패한 테이블 수를 돌려줘요."""
        rows = self.build_rows()
        failed = {}
        for t, keys in TABLES.items():
            items = list(rows[t].values())
            for i in range(0, len(items), BATCH):
                chunk = items[i:i + BATCH]
                ok, _ = self._retry(
                    f"{t} 이전",
                    lambda chunk=chunk, t=t, keys=keys: self._get_client().table(t).upsert(
                        chunk, on_conflict=",".join(keys)
                    ).execute(),
                )
                if not ok:
                    failed[t] = failed.get(t, 0) + len(chunk)
        return failed
