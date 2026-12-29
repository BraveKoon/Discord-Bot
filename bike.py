"""픽시 자전거: 부품 목록, 보유/장착/거래 규칙, 속도 계산, 이미지 합성.

부품 사진은 저장소에 넣지 않고, 봇이 실행 중에 쇼핑몰 주소에서 받아 배경을 지운 뒤
임시 폴더에 캐시해요. 받지 못하면(또는 사진이 없는 부품은) 직접 그린 그림을 써요.
"""
import io
import math
import os
import tempfile
import threading
import urllib.request
import uuid

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

SLOTS = ("frame", "rear", "front", "bar")
SLOT_NAMES = {"frame": "프레임", "rear": "뒷바퀴", "front": "앞바퀴", "bar": "핸들바"}
KINDS = {"frame": "프레임", "wheel": "휠", "bar": "핸들바"}
SLOT_KIND = {"frame": "frame", "rear": "wheel", "front": "wheel", "bar": "bar"}
SELL_RATE = 90  # 판매가 = 구매가의 90%
MAX_ITEMS = 30

_S = "https://cdn.shopify.com/s/files/1/"
_R = _S + "0836/4641/files/"
_T = _S + "1073/4655/9321/files/"
_F = _S + "1000/2474/6311/files/"
_C = _S + "0869/3239/0166/files/"
_P = _S + "0904/2456/"

# ---------- 부품 목록 ----------
# price: 원(실제 판매가를 참고한 어림값, 관리자가 바꿀 수 있어요), kg: 무게, cda: 공기저항 가감(m²)
# 프레임 pts: 사진 폭을 800 으로 맞췄을 때의 좌표
#   r=뒷축 f=앞축 bb=크랭크축 s=안장 자리 h=스템 자리, hb=헤드튜브 아래(포크가 없는 사진)
PARTS = {
    # 프레임
    "f_look": dict(kind="frame", name="룩 T20", price=9_500_000, kg=2.1, cda=-0.015, color=(30, 30, 34),
                   url="https://www.lookcycle.com/cdn/shop/files/look-t20-speed-evo-frame-01.png",
                   pts=dict(r=(75, 588), f=(680, 590), bb=(302, 610), s=(181, 148), h=(597, 298)),
                   erase=[[(588, 255), (750, 255), (750, 378), (628, 378), (620, 305), (588, 298)]],
                   has_post=True, has_crank=True),
    "f_tsunami": dict(kind="frame", name="쓰나미", price=490_000, kg=2.3, cda=-0.004, color=(52, 58, 70),
                      url=_R + "SNM100-Elite-Pure-Black-1.jpg",
                      pts=dict(r=(40, 563), f=(762, 640), bb=(327, 630), s=(270, 228), h=(655, 170))),
    "f_wiawis": dict(kind="frame", name="위아위스 TXT", price=2_300_000, kg=1.8, cda=-0.008, color=(20, 60, 160),
                     url=None, label="WIAWIS TXT"),
    "f_engine11": dict(kind="frame", name="엔진 11 IRD", price=1_300_000, kg=2.0, cda=-0.006, color=(25, 25, 28),
                       url=_P + "files/DSC08307.jpg",
                       pts=dict(r=(62, 395), f=(690, 449), bb=(315, 447), s=(265, 133), h=(568, 88)),
                       strokes=[((265, 130), (316, 447), 20), ((265, 150), (590, 186), 25), ((315, 440), (585, 180), 39),
                                ((578, 165), (608, 240), 36), ((262, 150), (68, 392), 18), ((62, 397), (315, 447), 27),
                                ((600, 225), (680, 450), 34), ((614, 215), (700, 450), 26), ((557, 40), (590, 170), 18),
                                ((315, 447), (315, 447), 46), ((68, 394), (68, 394), 36)]),
    "f_cinelli": dict(kind="frame", name="치넬리", price=1_400_000, kg=2.6, cda=0.0, color=(190, 20, 30),
                      url=_R + "cinelli_vigorelli_steel_red_white.jpg",
                      pts=dict(r=(32, 522), f=(728, 660), bb=(298, 612), s=(238, 195), h=(615, 130))),
    "f_leader": dict(kind="frame", name="리더 큐어", price=420_000, kg=2.4, cda=-0.003, color=(20, 20, 20),
                     url=_T + "frameset-leader-cure-2016-matte-black_2_5.jpg",
                     pts=dict(r=(52, 578), bb=(390, 576), s=(214, 100), h=(690, 62), hb=(735, 172)),
                     erase=[[(595, 390), (730, 390), (730, 500), (595, 500)], [(420, 680), (800, 680), (800, 800), (420, 800)]]),
    "f_dosnoventa": dict(kind="frame", name="도스노벤타", price=1_600_000, kg=2.2, cda=-0.005, color=(235, 110, 30),
                         url=None, label="DOSNOVENTA"),
    "f_unknown": dict(kind="frame", name="언노운", price=430_000, kg=2.4, cda=-0.002, color=(20, 20, 20),
                      url=_T + "unknown_bikes_paradigm_black.jpg",
                      pts=dict(r=(52, 668), f=(872, 690), bb=(327, 716), s=(215, 180), h=(670, 58), hb=(725, 232))),
    "f_constantine": dict(kind="frame", name="콘스탄틴", price=700_000, kg=2.2, cda=-0.005, color=(30, 70, 75),
                          url=_C + "Disparar25_StoneGrey1.jpg",
                          pts=dict(r=(56, 528), f=(750, 605), bb=(340, 590), s=(282, 224), h=(635, 165))),
    # 휠 (한 개 단위. 앞/뒤에 하나씩 필요해요)
    "w_mavic_disc": dict(kind="wheel", name="마빅 디스크휠", price=3_300_000, kg=1.20, cda=-0.010, style="disc",
                         url=_F + "rueda-traera-mavic-comete-track-negro1.jpg"),
    "w_mavic_5": dict(kind="wheel", name="마빅 5스포크 림", price=4_200_000, kg=0.95, cda=-0.007, style="five",
                      url=_F + "rueda-delantera-mavic-io-negro1.jpg"),
    "w_corima_disc": dict(kind="wheel", name="코리마 디스크 휠", price=2_600_000, kg=1.10, cda=-0.010, style="disc",
                          url=_F + "corima_paracular-c_-tras-r0124114003.jpg"),
    "w_jinbike_disc": dict(kind="wheel", name="진바이크 디스크휠", price=450_000, kg=1.55, cda=-0.008, style="disc",
                           url=None, label="JINBIKE"),
    "w_unknown88": dict(kind="wheel", name="언노운 88림", price=300_000, kg=1.05, cda=-0.007, style="deep88",
                        url=_C + "C88-2_1_b7374db3-4266-4817-93ed-cd0c6f305ec9.jpg"),
    "w_unknown60": dict(kind="wheel", name="언노운 60림", price=250_000, kg=0.90, cda=-0.005, style="deep60",
                        url=_C + "C60-2_1_bad78422-402b-48d4-bab0-0bae954da0d3.jpg"),
    "w_zipp_disc": dict(kind="wheel", name="짚 디스크휠", price=4_500_000, kg=1.05, cda=-0.012, style="disc",
                        url="https://racycles.com/cdn/shop/files/zipp-super-9-track-tubeless-disc-wheel-rear-6912774.jpg"),
    # 핸들바. anchor: 배경을 지운 사진에서 스템이 붙는 점(비율), w: 그릴 폭(px)
    "b_bullhorn": dict(kind="bar", name="번치바", price=100_000, kg=0.35, cda_base=0.325,
                       url=_S + "0836/4641/products/cinelli_bullhorn.jpg", anchor=(0.50, 0.22), w=170),
    "b_drop": dict(kind="bar", name="드롭바", price=60_000, kg=0.30, cda_base=0.315,
                   url=_T + "JMO_2266.jpg", anchor=(0.42, 0.14), w=150),
    "b_integrated": dict(kind="bar", name="일체형 드롭바", price=1_900_000, kg=0.33, cda_base=0.295,
                         url=_P + "products/darimo-carbon-stem-handlebar-unit-nexum-carbon-road-ud-matte-decals-black.jpg",
                         anchor=(0.22, 0.09), w=170, own_stem=True),
    "b_riser": dict(kind="bar", name="라이저바", price=80_000, kg=0.45, cda_base=0.400,
                    url=_R + "nitto_b802aa_black_1.jpg", anchor=(0.50, 0.85), w=190),
}
SADDLE_URL = _R + "brooks_swift_black.jpg"


def parts_of(kind):
    return [(pid, p) for pid, p in PARTS.items() if p["kind"] == kind]


def price_of(g: dict, pid: str) -> int:
    v = (g.get("bike_prices") or {}).get(pid)
    return int(v) if v else PARTS[pid]["price"]


def set_price(g: dict, pid: str, price: int) -> None:
    g.setdefault("bike_prices", {})[pid] = int(price)


# ---------- 보유 / 장착 ----------
def garage(p: dict) -> dict:
    b = p.setdefault("bike", {})
    b.setdefault("items", [])
    b.setdefault("eq", {})
    return b


def item_by_uid(b: dict, uid):
    return next((i for i in b["items"] if i["uid"] == uid), None)


def equipped_parts(p: dict) -> dict:
    """{슬롯: 부품 id}. 장착한 것만."""
    b = garage(p)
    out = {}
    for slot, uid in b["eq"].items():
        it = item_by_uid(b, uid)
        if it and it["part"] in PARTS:
            out[slot] = it["part"]
    return out


def is_complete(p: dict) -> bool:
    return len(equipped_parts(p)) == len(SLOTS)


def bike_value(g: dict, p: dict) -> int:
    """장착한 자전거의 현재 시세 합계."""
    return sum(price_of(g, pid) for pid in equipped_parts(p).values())


def buy(g: dict, p: dict, pid: str):
    b = garage(p)
    if len(b["items"]) >= MAX_ITEMS:
        return False, f"부품은 {MAX_ITEMS}개까지만 가질 수 있어요.", None
    price = price_of(g, pid)
    if p["cash"] < price:
        return False, f"돈이 부족해요. (필요 {price:,}원, 보유 {p['cash']:,}원)", None
    p["cash"] -= price
    it = {"uid": uuid.uuid4().hex[:10], "part": pid, "paid": price}
    b["items"].append(it)
    equipped = None
    for slot in SLOTS:  # 비어 있는 칸이 있으면 바로 장착
        if SLOT_KIND[slot] == PARTS[pid]["kind"] and not item_by_uid(b, b["eq"].get(slot)):
            b["eq"][slot] = it["uid"]
            equipped = slot
            break
    return True, price, equipped


def refund_of(item: dict) -> int:
    return int(item["paid"]) * SELL_RATE // 100


def sell(p: dict, uid: str):
    b = garage(p)
    it = item_by_uid(b, uid)
    if it is None:
        return False, "이미 팔았거나 갖고 있지 않은 부품이에요.", None
    money = refund_of(it)
    b["items"].remove(it)
    for slot, u in list(b["eq"].items()):
        if u == uid:
            del b["eq"][slot]
    p["cash"] += money
    return True, money, it


def equip_config(p: dict, config: dict):
    """config {슬롯: 부품 id} 대로 장착해요. 앞뒤에 같은 휠을 쓰려면 2개가 있어야 해요."""
    b = garage(p)
    used, eq, missing = set(), {}, []
    for slot in SLOTS:
        pid = config.get(slot)
        if not pid:
            continue
        current = item_by_uid(b, b["eq"].get(slot))
        cands = [current] if current and current["part"] == pid else []
        cands += [i for i in b["items"] if i["part"] == pid]
        it = next((i for i in cands if i["uid"] not in used), None)
        if it is None:
            missing.append(f"{SLOT_NAMES[slot]}: {PARTS[pid]['name']}")
            continue
        used.add(it["uid"])
        eq[slot] = it["uid"]
    if missing:
        return False, "갖고 있지 않은 부품이 있어요.\n- " + "\n- ".join(missing)
    b["eq"] = eq
    return True, "장착했어요."


def swap_bikes(pa: dict, pb: dict) -> None:
    """장착한 자전거 4개 부품을 통째로 맞바꿔요. (양쪽 모두 완성 상태여야 해요)"""
    ga, gb = garage(pa), garage(pb)
    bike_a = {s: item_by_uid(ga, ga["eq"][s]) for s in SLOTS}
    bike_b = {s: item_by_uid(gb, gb["eq"][s]) for s in SLOTS}
    for it in bike_a.values():
        ga["items"].remove(it)
    for it in bike_b.values():
        gb["items"].remove(it)
    ga["items"].extend(bike_b.values())
    gb["items"].extend(bike_a.values())
    ga["eq"] = {s: i["uid"] for s, i in bike_b.items()}
    gb["eq"] = {s: i["uid"] for s, i in bike_a.items()}


def bike_signature(p: dict):
    """거래 중에 자전거가 바뀌었는지 확인하는 값."""
    return tuple(garage(p)["eq"].get(s) for s in SLOTS)


# ---------- 속도 계산 ----------
RHO, CRR, ETA, G = 1.225, 0.004, 0.97, 9.80665
WHEEL_CIRC = 2.096  # 700x23c 바퀴 둘레(m)


def speed_report(config: dict, watts=250, rider_kg=70.0, chainring=49, cog=16, max_rpm=130, grade=0.0):
    """config 4칸이 모두 있어야 해요. 힘의 균형을 이분법으로 풀어요."""
    frame, rear, front, bar = (PARTS[config[s]] for s in SLOTS)
    cda = bar["cda_base"] + frame["cda"] + rear["cda"] + front["cda"] * 0.8
    mass = rider_kg + frame["kg"] + rear["kg"] + front["kg"] + bar["kg"] + 2.0  # 2kg: 크랭크·체인·안장
    theta = math.atan(grade / 100)

    def need(v):  # 속도 v(m/s)를 유지하는 데 필요한 바퀴 파워
        return (0.5 * RHO * cda * v * v + mass * G * (CRR * math.cos(theta) + math.sin(theta))) * v

    lo, hi = 0.0, 60.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if need(mid) < watts * ETA else (lo, mid)
    by_power = lo * 3.6
    by_gear = max_rpm * (chainring / cog) * WHEEL_CIRC / 60 * 3.6
    speed = min(by_power, by_gear)
    rpm = speed / 3.6 / ((chainring / cog) * WHEEL_CIRC) * 60
    air = 0.5 * RHO * cda * (speed / 3.6) ** 3
    return {"speed": speed, "by_power": by_power, "by_gear": by_gear, "rpm": rpm, "cda": cda,
            "mass": mass, "air_share": air / (watts * ETA) if watts else 0, "limited_by_gear": by_gear < by_power}


# ---------- 사진 받기 / 배경 지우기 ----------
CACHE_DIR = os.path.join(tempfile.gettempdir(), "hyunko_bike_v1")
_mem: dict = {}
_lock = threading.RLock()


def _download(url: str) -> Image.Image:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = r.read(15_000_000)
    return Image.open(io.BytesIO(data)).convert("RGBA")


def remove_white(im: Image.Image, min_area=120) -> Image.Image:
    """흰 배경 누끼: 거의 흰색인 덩어리 중 넓은 것(바깥 + 프레임 삼각형 안쪽)을 투명하게."""
    w, h = im.size
    r, gr, b, a = im.split()
    darkest = ImageChops.darker(ImageChops.darker(r, gr), b)
    mask = bytearray(darkest.point(lambda v: 1 if v >= 247 else 0).tobytes())
    alpha = bytearray(a.tobytes())
    for start in range(w * h):
        if mask[start] != 1:
            continue
        mask[start] = 2
        stack, comp, border = [start], [], False
        while stack:
            i = stack.pop()
            comp.append(i)
            x, y = i % w, i // w
            if x == 0 or y == 0 or x == w - 1 or y == h - 1:
                border = True
            for j, ok in ((i - 1, x > 0), (i + 1, x < w - 1), (i - w, y > 0), (i + w, y < h - 1)):
                if ok and mask[j] == 1:
                    mask[j] = 2
                    stack.append(j)
        if border or len(comp) >= min_area:
            for i in comp:
                alpha[i] = 0
    out = im.copy()
    out.putalpha(Image.frombytes("L", (w, h), bytes(alpha)).filter(ImageFilter.GaussianBlur(0.6)))
    return out


def _cutout(key: str, part: dict):
    """부품 사진을 받아 누끼를 딴 결과. 실패하면 None (그림으로 대신해요)."""
    url = part.get("url")
    if not url:
        return None
    with _lock:
        if key in _mem:
            return _mem[key]
        path = os.path.join(CACHE_DIR, key + ".png")
        try:
            if os.path.exists(path):
                out = Image.open(path).convert("RGBA")
            else:
                im = _download(url)
                if part.get("pts"):  # 프레임: 폭 800 기준 좌표를 쓰므로 먼저 크기를 맞춰요
                    im = im.resize((800, round(im.height * 800 / im.width)), Image.LANCZOS)
                else:
                    im.thumbnail((800, 800), Image.LANCZOS)
                if part.get("strokes"):  # 배경이 흰색이 아닌 사진: 튜브 모양대로 오려요
                    m = Image.new("L", im.size, 0)
                    d = ImageDraw.Draw(m)
                    for a, b, wd in part["strokes"]:
                        d.line([a, b], fill=255, width=wd)
                        for x, y in (a, b):
                            d.ellipse([x - wd / 2, y - wd / 2, x + wd / 2, y + wd / 2], fill=255)
                    # 튜브 영역 안에서도 밝은 벽 부분은 지워요 (흰 글자는 남도록 채도로 구분)
                    r, gr, bl, _ = im.split()
                    lum = im.convert("L")
                    warm = ImageChops.subtract(r, bl)
                    wall = ImageChops.multiply(lum.point(lambda v: 255 if v > 190 else 0),
                                               warm.point(lambda v: 255 if v > 12 else 0))
                    out = im.copy()
                    out.putalpha(ImageChops.subtract(m, wall))
                elif part["kind"] == "wheel":
                    out = _cut_wheel(im)
                else:
                    out = remove_white(im)
                if part.get("erase"):
                    a = out.getchannel("A")
                    d = ImageDraw.Draw(a)
                    for poly in part["erase"]:
                        d.polygon(poly, fill=0)
                    out.putalpha(a)
                if not part.get("pts"):
                    box = out.getchannel("A").point(lambda v: 255 if v > 40 else 0).getbbox()
                    out = out.crop(box) if box else out
                os.makedirs(CACHE_DIR, exist_ok=True)
                out.save(path)
        except Exception as e:
            print(f"자전거 사진 처리 실패({key}): {type(e).__name__}: {e}")
            return None
        _mem[key] = out
        return out


def _cut_wheel(im: Image.Image) -> Image.Image:
    """바퀴: 원 모양으로 자르고, 살 사이의 흰 배경을 지워요."""
    r, gr, b, _ = im.split()
    darkest = ImageChops.darker(ImageChops.darker(r, gr), b)
    box = darkest.point(lambda v: 255 if v < 200 else 0).getbbox()
    d = box[2] - box[0]
    circle = (box[0], box[1], box[0] + d, box[1] + d)
    cut = remove_white(im, min_area=40).crop(circle)
    m = Image.new("L", cut.size, 0)
    ImageDraw.Draw(m).ellipse([0, 0, d - 1, d - 1], fill=255)
    cut.putalpha(ImageChops.multiply(cut.getchannel("A"), m))
    return cut


def prefetch() -> None:
    """봇이 켜질 때 사진을 미리 받아 둬요."""
    for key, part in PARTS.items():
        _cutout(key, part)
    _cutout("saddle", {"kind": "saddle", "url": SADDLE_URL})


# ---------- 합성 ----------
W, H = 1100, 760
PXMM = 0.62
REAR = (250.0, 520.0)
FRONT = (REAR[0] + 980 * PXMM, REAR[1])
BB = (REAR[0] + 385 * PXMM, REAR[1] + 50 * PXMM)
WHEEL_D = int(668 * PXMM)
_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "NanumGothic.ttf")


def _font(size):
    try:
        return ImageFont.truetype(_FONT, size)
    except OSError:
        return ImageFont.load_default()


def _similarity(src_a, src_b, dst_a, dst_b):
    """src 두 점을 dst 두 점에 맞추는 회전+확대+이동. 복소수로 표현해요."""
    a, b, c, d = (complex(*p) for p in (src_a, src_b, dst_a, dst_b))
    k = (d - c) / (b - a)
    return k, c - k * a


def _apply(t, p):
    z = t[0] * complex(*p) + t[1]
    return (z.real, z.imag)


def _warp(im, t):
    inv_k = 1 / t[0]
    inv_m = -t[1] * inv_k
    data = (inv_k.real, -inv_k.imag, inv_m.real, inv_k.imag, inv_k.real, inv_m.imag)
    return im.transform((W, H), Image.AFFINE, data, resample=Image.BICUBIC)


def _tube(d, a, b, color, width):
    d.line([a, b], fill=color, width=width)
    for x, y in (a, b):
        d.ellipse([x - width / 2, y - width / 2, x + width / 2, y + width / 2], fill=color)


def _draw_wheel(part) -> Image.Image:
    s = 3
    n = WHEEL_D * s
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = n / 2
    d.ellipse([0, 0, n - 1, n - 1], fill=(22, 22, 24, 255))
    d.ellipse([22 * s, 22 * s, n - 22 * s, n - 22 * s], fill=(48, 50, 56, 255))
    if part.get("style") != "disc":
        inner = {"deep88": 70, "deep60": 52}.get(part.get("style"), 34) * s
        d.ellipse([inner, inner, n - inner, n - inner], fill=(0, 0, 0, 0))
        spokes = 5 if part.get("style") == "five" else 18
        for i in range(spokes):
            an = math.tau * i / spokes - math.pi / 2
            _tube(d, (c, c), (c + math.cos(an) * (c - inner), c + math.sin(an) * (c - inner)),
                  (40, 40, 44, 255), (18 if spokes == 5 else 2) * s)
    d.ellipse([c - 14 * s, c - 14 * s, c + 14 * s, c + 14 * s], fill=(160, 164, 172, 255))
    if part.get("label"):
        f = _font(34 * s)
        d.text((c, c - 90 * s), part["label"], font=f, fill=(235, 235, 240, 255), anchor="mm")
    return im.resize((WHEEL_D, WHEEL_D), Image.LANCZOS)


def _wheel_image(pid):
    part = PARTS[pid]
    cut = _cutout(pid, part)
    if cut is None:
        return _draw_wheel(part)
    return cut.resize((WHEEL_D, WHEEL_D), Image.LANCZOS)


def _draw_fork(d, top, color):
    _tube(d, top, (FRONT[0] - 12, FRONT[1] - 60), color, 18)
    _tube(d, (FRONT[0] - 12, FRONT[1] - 60), FRONT, color, 11)


def _draw_frame(layer, part):
    """사진이 없는 프레임을 그려요. 주요 좌표를 돌려줘요."""
    d = ImageDraw.Draw(layer)
    col = part.get("color", (40, 40, 40)) + (255,)
    s = (BB[0] - 75, BB[1] - 320)
    ht = (FRONT[0] - 135, s[1] + 5)
    hb = (FRONT[0] - 110, s[1] + 75)
    for a, b, wd in ((REAR, BB, 13), (REAR, s, 11), (BB, s, 19), (s, ht, 18), (BB, hb, 30), (ht, hb, 28)):
        _tube(d, a, b, col, wd)
    _draw_fork(d, hb, col)
    _tube(d, ht, (ht[0] - 8, ht[1] - 28), (60, 60, 64, 255), 12)
    if part.get("label"):
        f = _font(24)
        txt = Image.new("RGBA", (260, 36), (0, 0, 0, 0))
        ImageDraw.Draw(txt).text((130, 18), part["label"], font=f, fill=(255, 255, 255, 255), anchor="mm")
        ang = math.degrees(math.atan2(BB[1] - hb[1], hb[0] - BB[0]))
        txt = txt.rotate(ang, expand=True, resample=Image.BICUBIC)
        mid = ((BB[0] + hb[0]) / 2, (BB[1] + hb[1]) / 2)
        layer.alpha_composite(txt, (int(mid[0] - txt.width / 2), int(mid[1] - txt.height / 2)))
    return {"s": s, "h": (ht[0] - 7, ht[1] - 24), "bb": BB}


def _frame_layer(pid):
    part = PARTS[pid]
    cut = _cutout(pid, part)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    if cut is None:
        return layer, _draw_frame(layer, part)
    pts = part["pts"]
    if "f" in pts:
        t = _similarity(pts["r"], pts["f"], REAR, FRONT)
    else:
        t = _similarity(pts["r"], pts["bb"], REAR, BB)
    layer.alpha_composite(_warp(cut, t))
    out = {k: _apply(t, pts[k]) for k in ("s", "h", "bb")}
    if "hb" in pts:  # 포크가 없는 사진은 포크를 그려 넣어요
        _draw_fork(ImageDraw.Draw(layer), _apply(t, pts["hb"]), part["color"] + (255,))
        d = ImageDraw.Draw(layer)
        h = out["h"]
        _tube(d, (h[0] + 6, h[1] + 8), (h[0], h[1] - 14), (60, 60, 64, 255), 12)
        out["h"] = (h[0], h[1] - 12)
    return layer, out


def _draw_bar(d, pid, h):
    x, y = h
    col = (20, 20, 22, 255)
    paths = {
        "b_riser": [(x + 36, y), (x + 40, y - 30), (x + 10, y - 40)],
        "b_bullhorn": [(x + 36, y), (x + 92, y + 2), (x + 112, y - 18)],
        "b_drop": [(x + 36, y), (x + 85, y), (x + 98, y + 28), (x + 78, y + 58), (x + 50, y + 55)],
    }
    path = paths.get(pid, paths["b_drop"])
    for a, b in zip(path, path[1:]):
        _tube(d, a, b, col, 11)


def render(config: dict) -> bytes:
    """config {슬롯: 부품 id} (비어 있어도 됨) 를 투명 배경 PNG 로 만들어요."""
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    for slot, center in (("rear", REAR), ("front", FRONT)):
        if config.get(slot):
            canvas.alpha_composite(_wheel_image(config[slot]),
                                   (int(center[0] - WHEEL_D / 2), int(center[1] - WHEEL_D / 2)))
    if config.get("frame"):
        layer, pts = _frame_layer(config["frame"])
        part = PARTS[config["frame"]]
        canvas.alpha_composite(layer)
        d = ImageDraw.Draw(canvas)
        bb = pts["bb"]
        steel, dark = (120, 124, 132, 255), (35, 35, 38, 255)
        # 구동계 (브레이크는 없어요)
        ring, cog = 56, 20
        d.line([(REAR[0], REAR[1] - cog), (bb[0], bb[1] - ring)], fill=steel, width=5)
        d.line([(REAR[0], REAR[1] + cog), (bb[0], bb[1] + ring)], fill=steel, width=5)
        d.ellipse([REAR[0] - cog, REAR[1] - cog, REAR[0] + cog, REAR[1] + cog], outline=steel, width=6)
        d.ellipse([bb[0] - ring, bb[1] - ring, bb[0] + ring, bb[1] + ring], outline=dark, width=10)
        for i in range(5):
            an = math.tau * i / 5
            _tube(d, bb, (bb[0] + math.cos(an) * (ring - 6), bb[1] + math.sin(an) * (ring - 6)), dark, 8)
        if not part.get("has_crank"):
            end = (bb[0] + 58, bb[1] + 84)
            _tube(d, bb, end, (50, 52, 58, 255), 15)
            _tube(d, (end[0] - 16, end[1]), (end[0] + 30, end[1]), dark, 11)
        d.ellipse([bb[0] - 11, bb[1] - 11, bb[0] + 11, bb[1] + 11], fill=(170, 174, 182, 255))
        # 안장
        s = pts["s"]
        top = s
        if not part.get("has_post"):
            dx, dy = s[0] - bb[0], s[1] - bb[1]
            n = math.hypot(dx, dy) or 1
            top = (s[0] + dx / n * 52, s[1] + dy / n * 52)
            _tube(d, s, top, (30, 30, 33, 255), 13)
        saddle = _cutout("saddle", {"kind": "saddle", "url": SADDLE_URL})
        if saddle is not None:
            sw = 150
            sd = saddle.resize((sw, round(saddle.height * sw / saddle.width)), Image.LANCZOS)
            sd = sd.rotate(12, expand=True, resample=Image.BICUBIC)  # 사진의 기울기를 수평에 가깝게
            canvas.alpha_composite(sd, (int(top[0] - sd.width * 0.45), int(top[1] - sd.height * 0.62)))
        else:
            d.polygon([(top[0] - 60, top[1] - 16), (top[0] + 70, top[1] - 14), (top[0] + 68, top[1] - 6),
                       (top[0] + 10, top[1] - 2), (top[0] - 58, top[1] + 2)], fill=(20, 20, 22, 255))
        # 핸들바
        pid = config.get("bar")
        if pid:
            bar, h = PARTS[pid], pts["h"]
            cut = _cutout(pid, bar)
            clamp = h if (bar.get("own_stem") and cut is not None) else (h[0] + 36, h[1] - 2)
            if clamp != h:
                _tube(d, h, clamp, (30, 30, 33, 255), 15)
            if cut is None:
                _draw_bar(d, pid, h)
            else:
                bw = bar["w"]
                bi = cut.resize((bw, round(cut.height * bw / cut.width)), Image.LANCZOS)
                ax, ay = bar["anchor"]
                canvas.alpha_composite(bi, (int(clamp[0] - bi.width * ax), int(clamp[1] - bi.height * ay)))
    # 어두운 채팅 화면에서도 보이게 흰 테두리를 둘러요 (배경은 투명)
    alpha = canvas.getchannel("A")
    edge = alpha.point(lambda v: 255 if v > 170 else 0).filter(ImageFilter.MaxFilter(5))
    out = Image.new("RGBA", (W, H), (255, 255, 255, 0))
    out.paste((235, 236, 240, 255), (0, 0), edge)
    out.alpha_composite(canvas)
    box = out.getchannel("A").getbbox()
    if box:
        out = out.crop((max(box[0] - 12, 0), max(box[1] - 12, 0), min(box[2] + 12, W), min(box[3] + 12, H)))
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=False)
    return buf.getvalue()
