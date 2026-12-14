"""주식 추천 계산 (웹사이트용). 봇의 종목 데이터만 읽고 아무것도 바꾸지 않아요.

점수는 -100(강한 매도) ~ +100(강한 매수). 이 게임의 가격이 완전 랜덤이 아니라
추세·관성·업종 동조·시작 가격으로 되돌아오는 힘을 가진다는 점을 읽어서 계산해요.
참고용이에요. 호재/악재는 터지기 전에는 알 수 없고, 수익을 보장하지 않아요.
"""
import time

# (신호 이름, 가중치) - 합이 100이에요
WEIGHTS = {"trend": 30, "momentum": 20, "slope": 10, "reversion": 10, "sector": 10, "news": 20}
NEWS_WINDOW = 30 * 60  # 이 시간 안의 소식만 점수에 넣어요(초). 오래될수록 약해져요


def _clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def verdict_of(score: float) -> str:
    if score >= 40:
        return "강한 매수"
    if score >= 15:
        return "매수"
    if score > -15:
        return "관망"
    if score > -40:
        return "매도"
    return "강한 매도"


def _ago(sec: float) -> str:
    m = int(sec // 60)
    return "방금" if m < 1 else f"{m}분 전"


def analyze_stock(name: str, st: dict, sector: str, peers: list, news: list, now: float = None) -> dict:
    """종목 하나의 점수·판정·이유. peers=같은 업종의 다른 종목(dict)들, news=최근 소식 목록."""
    now = time.time() if now is None else now
    price = st["price"]
    vol = max(float(st.get("vol") or 0.02), 0.005)
    hist = list(st.get("history") or [price])
    parts = []  # (신호 점수 -1~1, 가중치, 이유 문장)

    # 1) 추세: 상승세/하락세가 아직 남아 있으면 그 방향으로 이어질 가능성이 커요
    regime, left = int(st.get("regime") or 0), int(st.get("regime_left") or 0)
    if regime and left > 0:
        s = regime * min(1.0, 0.5 + left / 10)
        parts.append((s, WEIGHTS["trend"],
                      f"{'상승세' if regime > 0 else '하락세'} 진행 중 (앞으로 약 {left}번 더 이어질 수 있어요)"))
    else:
        parts.append((0.0, WEIGHTS["trend"], ""))

    # 2) 관성: 직전 변동 방향이 조금 이어져요
    mom = float(st.get("mom") or 0.0)
    s = _clamp(mom / (2 * vol))
    parts.append((s, WEIGHTS["momentum"],
                  f"최근 변동이 {'위' if s > 0 else '아래'}쪽으로 이어지는 중" if abs(s) >= 0.2 else ""))

    # 3) 최근 기울기
    k = min(6, len(hist))
    if k >= 3 and hist[-k] > 0:
        chg = hist[-1] / hist[-k] - 1
        s = _clamp(chg / (2.5 * vol))
        parts.append((s, WEIGHTS["slope"],
                      f"최근 {k - 1}번 변동 동안 {chg * 100:+.1f}%" if abs(s) >= 0.2 else ""))
    else:
        parts.append((0.0, WEIGHTS["slope"], ""))

    # 4) 되돌림: 시작 가격에서 많이 벗어나면 조금씩 돌아와요 (힘은 약해요)
    base = st.get("base") or price
    dev = (base - price) / base if base else 0.0
    s = _clamp(dev / 0.4)
    parts.append((s, WEIGHTS["reversion"],
                  (f"시작가보다 {abs(dev) * 100:.0f}% {'낮아서 되돌림 기대' if dev > 0 else '높아서 되돌림 부담'}")
                  if abs(s) >= 0.25 else ""))

    # 5) 업종: 같은 업종 종목들이 함께 움직여요
    if peers:
        avg = sum(float(p.get("mom") or 0.0) / max(float(p.get("vol") or 0.02), 0.005) for p in peers) / len(peers)
        s = _clamp(avg / 2)
        parts.append((s, WEIGHTS["sector"],
                      f"같은 {sector} 업종 종목들이 {'오르는' if s > 0 else '내리는'} 분위기" if abs(s) >= 0.2 else ""))
    else:
        parts.append((0.0, WEIGHTS["sector"], ""))

    # 6) 소식: 최근 호재/악재는 뒤따르는 추세와 함께 읽어요
    ns, note, best_age = 0.0, "", None
    for n in news:
        age = now - float(n.get("ts") or 0)
        if age < 0 or age > NEWS_WINDOW:
            continue
        fade = 1 - age / NEWS_WINDOW
        kind, subject = n.get("kind"), n.get("subject")
        val = 0.0
        if subject == name and kind in ("호재", "악재"):
            val = 1.0 if kind == "호재" else -1.0
        elif subject == sector and kind in ("업종호재", "업종악재"):
            val = 0.6 if kind == "업종호재" else -0.6
        if val:
            ns += val * fade
            if best_age is None or age < best_age:
                best_age, note = age, f"{'호재' if val > 0 else '악재'} 소식 ({_ago(age)})"
                if subject != name:
                    note = f"{sector} 업종 {'호재' if val > 0 else '악재'} ({_ago(age)})"
    parts.append((_clamp(ns), WEIGHTS["news"], note))

    score = sum(s * w for s, w, _ in parts)
    reasons = [(abs(s * w), text, s) for s, w, text in parts if text]
    reasons.sort(reverse=True)
    return {
        "score": round(score),
        "verdict": verdict_of(score),
        "reasons": [{"text": t, "dir": 1 if s > 0 else -1} for _, t, s in reasons[:4]],
    }


def holding_advice(h: dict, price: int, score: float, weight_pct: float) -> str:
    """내가 가진 종목에 대한 한 줄 조언."""
    avg = h.get("avg") or 0
    pnl = (price / avg - 1) * 100 if avg else 0.0
    if score <= -15:
        tip = "수익 실현을 고려해 보세요" if pnl > 0 else "손실이 더 커질 수 있어 정리를 고려해 보세요"
        head = "매도 고려"
    elif score >= 15:
        head, tip = "보유 / 추가 매수", "흐름이 좋아 보유하거나 더 사도 괜찮아 보여요"
    else:
        head, tip = "보유", "뚜렷한 방향이 없어 지켜보는 구간이에요"
    if weight_pct >= 60:
        tip += f" · 이 종목 비중이 {weight_pct:.0f}%로 커서 분산도 생각해 보세요"
    return f"{head}: {tip}"
