try:
    from dotenv import load_dotenv

    load_dotenv()  # .env 파일이 있으면 환경변수로 읽어요
except ImportError:
    pass
from flask import Flask
from threading import Thread
import os

app = Flask(__name__)
import webapp  # 주식 추천 웹사이트 (SITE_PASSWORD 가 있을 때만 켜져요)
import bike  # 픽시 자전거 부품·그림·속도 계산
import bike_discord

webapp.register(app)


@app.route("/")
def home():
    # UptimeRobot/Render 헬스 체크용. 웹 서버가 살아 있어도 디스코드 연결은 별개예요.
    b = globals().get("bot")
    if b is not None and hasattr(b, "is_ready") and b.is_ready():
        latency_ms = round(b.latency * 1000)
        guilds = len(b.guilds)
        return f"OK: Discord bot online as {b.user} (guilds={guilds}, latency={latency_ms}ms)", 200
    return (
        "WARN: web server is up, but Discord bot is NOT connected. "
        "Check Render logs, DISCORD_TOKEN, and Privileged Gateway Intents "
        "(MESSAGE CONTENT, SERVER MEMBERS) in Discord Developer Portal.",
        200,
    )


@app.route("/health")
def health():
    return home()


def run_web():
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))


Thread(target=run_web, daemon=True).start()
import asyncio
import io
import json
import os
import platform
import random
import re
import signal
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import db

# 환경변수에서 봇 토큰을 읽어요. 붙여넣을 때 섞여 들어간 줄바꿈/공백/따옴표 같은 눈에 안 보이는 글자는 지워요.
_raw_token = os.getenv("DISCORD_TOKEN") or ""
TOKEN = re.sub(r"[^\x21-\x7e]", "", _raw_token).strip("\"'")
if not TOKEN:
    raise SystemExit('토큰이 없어요. 먼저 PowerShell에서 $env:DISCORD_TOKEN="토큰" 을 입력하세요.')

intents = discord.Intents.default()
intents.message_content = True  # 개발자 포털에서 Message Content Intent도 켜야 함
intents.members = True  # 개발자 포털에서 Server Members Intent도 켜야 함

class StoreBot(commands.Bot):
    async def close(self):
        # 종료할 때 DB에 아직 못 보낸 변경분을 먼저 저장해요
        try:
            await store.shutdown()
        except Exception as e:
            print(f"종료 저장 중 오류: {e}")
        await super().close()


bot = StoreBot(command_prefix="!", intents=intents, max_messages=10000)

# ===== 역할 설정 =====
# 버튼으로 받을 수 있는 역할 이름들 (서버에 같은 이름의 역할이 있어야 함)
SELF_ROLES = ["게이머", "공부", "음악"]
# 새 멤버에게 자동으로 줄 역할 (없으면 None)
AUTO_ROLE = "멤버"


class RoleButton(discord.ui.Button):
    def __init__(self, role_name: str):
        super().__init__(
            label=role_name,
            style=discord.ButtonStyle.primary,
            custom_id=f"role:{role_name}",
        )
        self.role_name = role_name

    async def callback(self, interaction: discord.Interaction):
        role = discord.utils.get(interaction.guild.roles, name=self.role_name)
        if role is None:
            await interaction.response.send_message(
                f"'{self.role_name}' 역할이 서버에 없어요.", ephemeral=True
            )
            return
        member = interaction.user
        try:
            if role in member.roles:
                await member.remove_roles(role)
                msg = f"'{role.name}' 역할을 뺐어요."
            else:
                await member.add_roles(role)
                msg = f"'{role.name}' 역할을 받았어요!"
        except discord.Forbidden:
            msg = "권한이 없어요. 봇 역할을 이 역할보다 위로 올려주세요."
        await interaction.response.send_message(msg, ephemeral=True)


class RoleView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)  # 봇을 껐다 켜도 버튼 유지
        for name in SELF_ROLES:
            self.add_item(RoleButton(name))


@bot.event
async def setup_hook():
    await store.start()  # DB(또는 로컬 json)에서 데이터를 불러와요
    try:  # Render 등에서 보내는 종료 신호(SIGTERM)를 받으면 저장하고 끄기
        asyncio.get_running_loop().add_signal_handler(
            signal.SIGTERM, lambda: asyncio.ensure_future(bot.close())
        )
    except (NotImplementedError, RuntimeError, ValueError, AttributeError):
        pass  # Windows 등 지원 안 하는 환경
    bot.add_view(RoleView())  # 재시작 후에도 버튼 동작
    if not stock_tick.is_running():
        stock_tick.start()  # 주가를 정해진 주기마다 자동으로 바꿈


# 역할 선택 패널 (관리자 전용): /역할패널
@bot.tree.command(name="역할패널", description="역할 선택 버튼 패널을 만듭니다")
@app_commands.default_permissions(administrator=True)
async def role_panel(interaction: discord.Interaction):
    await interaction.response.send_message(
        "원하는 역할 버튼을 눌러 받거나 빼세요!", view=RoleView()
    )


# 특정 멤버에게 역할 주기 (관리자 전용): /역할주기 @멤버 @역할
@bot.tree.command(name="역할주기", description="멤버에게 역할을 줍니다")
@app_commands.default_permissions(manage_roles=True)
async def give_role(
    interaction: discord.Interaction, member: discord.Member, role: discord.Role
):
    try:
        await member.add_roles(role)
        await interaction.response.send_message(
            f"{member.mention}님에게 '{role.name}' 역할을 줬어요."
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "권한이 없어요. 봇 역할을 그 역할보다 위로 올려주세요.", ephemeral=True
        )


# 특정 멤버의 역할 빼기 (관리자 전용): /역할빼기 @멤버 @역할
@bot.tree.command(name="역할빼기", description="멤버의 역할을 뺍니다")
@app_commands.default_permissions(manage_roles=True)
async def remove_role(
    interaction: discord.Interaction, member: discord.Member, role: discord.Role
):
    if role not in member.roles:
        await interaction.response.send_message(
            f"{member.mention}님은 '{role.name}' 역할이 없어요.", ephemeral=True
        )
        return
    try:
        await member.remove_roles(role)
        await interaction.response.send_message(
            f"{member.mention}님의 '{role.name}' 역할을 뺐어요."
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "권한이 없어요. 봇 역할을 그 역할보다 위로 올려주세요.", ephemeral=True
        )


# ===== 확률 설정 룰렛 =====
# 설정한 확률은 bot.py 옆의 prob_roulette.json 파일에 저장돼서,
# 봇을 껐다 켜도 유지되고 /확률설정을 다시 치면 전에 설정한 값이 채워져 있어요.
PROB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prob_roulette.json")
PROB_EXAMPLE = "치킨: 50\n피자: 30\n족발: 20"


def load_prob_data() -> dict:
    return store.get_prob()


def save_prob_data(data: dict) -> None:
    store.save_prob(data)


def prob_key(interaction: discord.Interaction) -> str:
    # 서버별 + 사용자별로 따로 저장
    return f"{interaction.guild_id}:{interaction.user.id}"


def format_prob_config(items: list) -> str:
    return "\n".join(f"{name}: {weight:g}" for name, weight in items)


def parse_prob_config(text: str) -> list:
    """'항목: 확률' 줄들을 [[이름, 값], ...]로 바꿔요. 잘못되면 ValueError."""
    items = []
    names = set()
    for raw in text.splitlines():
        line = raw.strip().replace("：", ":")
        if not line:
            continue
        if ":" in line:
            name, value = line.rsplit(":", 1)
        else:
            parts = line.rsplit(None, 1)
            if len(parts) < 2:
                raise ValueError(f"'{line}' 줄은 `항목: 확률` 형태로 써주세요.")
            name, value = parts
        name = name.strip()
        value = value.strip().rstrip("%").strip()
        if not name:
            raise ValueError(f"'{line}' 줄에 항목 이름이 없어요.")
        if len(name) > 50:
            raise ValueError(f"'{name[:20]}...' 항목 이름이 너무 길어요. (50자 이하)")
        try:
            weight = float(value)
        except ValueError:
            raise ValueError(f"'{line}' 줄의 확률이 숫자가 아니에요.")
        if not (weight > 0) or weight == float("inf"):
            raise ValueError(f"'{name}'의 확률은 0보다 큰 숫자여야 해요.")
        if name in names:
            raise ValueError(f"'{name}' 항목이 두 번 들어 있어요.")
        names.add(name)
        items.append([name, weight])
    if len(items) < 2:
        raise ValueError("항목을 2개 이상 입력해주세요.")
    if len(items) > 20:
        raise ValueError("항목은 최대 20개까지 가능해요.")
    return items


def describe_prob(items: list) -> str:
    total = sum(w for _, w in items)
    lines = [f"- {name}: {w / total * 100:.4g}%" for name, w in items]
    text = "\n".join(lines)
    if abs(total - 100) > 1e-9:
        text += f"\n(입력한 합계가 {total:g}이라 비율로 환산했어요)"
    return text


async def spin_prob_roulette(interaction: discord.Interaction, items: list):
    await interaction.response.send_message("확률 룰렛 돌리는 중...")
    await asyncio.sleep(2)
    names = [n for n, _ in items]
    weights = [w for _, w in items]
    pick = random.choices(names, weights=weights, k=1)[0]
    total = sum(weights)
    pick_pct = weights[names.index(pick)] / total * 100
    await interaction.edit_original_response(
        content=f"{interaction.user.mention}님의 결과: **{pick}** 당첨! (확률 {pick_pct:.4g}%)"
    )


class SpinNowView(discord.ui.View):
    def __init__(self, items: list):
        super().__init__(timeout=600)
        self.items = items

    @discord.ui.button(label="바로 돌리기", style=discord.ButtonStyle.primary)
    async def spin_now(self, interaction: discord.Interaction, button: discord.ui.Button):
        await spin_prob_roulette(interaction, self.items)


class ProbModal(discord.ui.Modal, title="확률 설정"):
    config = discord.ui.TextInput(
        label="항목: 확률 (한 줄에 하나씩)",
        style=discord.TextStyle.paragraph,
        placeholder=PROB_EXAMPLE,
        max_length=1500,
    )

    def __init__(self, default: str):
        super().__init__()
        self.config.default = default

    async def on_submit(self, interaction: discord.Interaction):
        try:
            items = parse_prob_config(str(self.config.value))
        except ValueError as e:
            await interaction.response.send_message(
                f"설정에 실패했어요: {e}\n`/확률설정`을 다시 쳐서 고쳐주세요. "
                "(입력한 내용은 저장되지 않았어요)",
                ephemeral=True,
            )
            return
        data = load_prob_data()
        data[prob_key(interaction)] = items
        save_prob_data(data)
        await interaction.response.send_message(
            "확률을 저장했어요. 다음 `/확률룰렛`부터 이 확률로 돌아가요.\n"
            + describe_prob(items),
            view=SpinNowView(items),
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "저장 중 오류가 났어요. 잠시 후 다시 시도해주세요.", ephemeral=True
            )


# 확률 설정: /확률설정  (전에 설정한 값이 채워진 창이 떠요)
@bot.tree.command(name="확률설정", description="확률 룰렛의 항목과 확률을 설정/수정합니다")
async def set_prob(interaction: discord.Interaction):
    items = load_prob_data().get(prob_key(interaction))
    default = format_prob_config(items) if items else PROB_EXAMPLE
    await interaction.response.send_modal(ProbModal(default))


# 확률 룰렛: /확률룰렛  (저장된 확률로 돌려요)
@bot.tree.command(name="확률룰렛", description="설정해 둔 확률로 룰렛을 돌립니다")
async def prob_roulette(interaction: discord.Interaction):
    items = load_prob_data().get(prob_key(interaction))
    if not items:
        await interaction.response.send_message(
            "아직 설정한 확률이 없어요. `/확률설정`으로 먼저 설정해주세요.",
            ephemeral=True,
        )
        return
    await spin_prob_roulette(interaction, items)


# 룰렛: /룰렛 치킨, 피자, 족발
@bot.tree.command(name="룰렛", description="쉼표(,)로 나눈 항목 중 하나를 뽑습니다")
@app_commands.describe(options="항목들을 쉼표(,)로 구분해서 입력 (예: 치킨, 피자, 족발)")
async def roulette(interaction: discord.Interaction, options: str):
    items = [o.strip() for o in options.split(",") if o.strip()]
    if len(items) < 2:
        await interaction.response.send_message(
            "항목을 2개 이상 쉼표(,)로 나눠서 입력해주세요. 예: `치킨, 피자, 족발`",
            ephemeral=True,
        )
        return
    if len(items) > 20:
        await interaction.response.send_message(
            "항목은 최대 20개까지 가능해요.", ephemeral=True
        )
        return
    await interaction.response.send_message("룰렛 돌리는 중...")
    await asyncio.sleep(2)
    pick = random.choice(items)
    await interaction.edit_original_response(
        content=f"**{pick}** 당첨!\n(후보: {', '.join(items)})"
    )


# 위험룰렛(벌칙): /위험룰렛
PENALTIES = [
    "애교하기",
    "윗챗 친 사람에게 고백하기",
    "3행시하기",
    "난 잘생겼다 3번 외치기",
    "성별 바꾸기",
]


@bot.tree.command(name="위험룰렛", description="벌칙 룰렛을 돌립니다. 뭐가 나올지 몰라요!")
async def danger_roulette(interaction: discord.Interaction):
    await interaction.response.send_message("위험 룰렛 돌리는 중...")
    await asyncio.sleep(2)
    pick = random.choice(PENALTIES)
    await interaction.edit_original_response(
        content=(
            f"{interaction.user.mention}님의 벌칙은...\n"
            f"## {pick}!\n"
            f"(후보: {', '.join(PENALTIES)})"
        )
    )


# 운세 룰렛: /운세
# (이름, 풀이, 확률 분모)  분모가 None이면 나머지 확률 전부
FORTUNES = [
    ("중길", "무난하고 평온한 하루예요. 차분하게 할 일을 해나가면 좋아요.", 2),
    ("소길", "작은 행운이 있어요. 사소한 것에서 기쁨을 찾아보세요.", 8),
    ("길", "좋은 일이 생길 조짐이 보여요. 주변 사람에게 먼저 말을 걸어보세요.", 25),
    ("대길", "오늘은 뭘 해도 잘 풀리는 날이에요. 미뤄둔 일에 도전해보세요.", 100),
    ("초대박", "백 년에 한 번 올까 말까 한 천운이에요. 오늘 뭐든 질러보세요!", 99999),
    ("흉", "", None),  # 풀이는 아래 BAD_LUCK 중에서 무작위로 나와요
]
BAD_LUCK = [
    "오늘 라면 먹다 국물 튀김",
    "키보드에 라면 국물 쏟음",
    "오늘 컵 깸",
    "흰옷에 김치 흘림",
]
LUCKY_COLORS = ["빨강", "주황", "노랑", "초록", "파랑", "보라", "분홍", "하양", "검정"]


@bot.tree.command(name="운세", description="오늘의 운세를 뽑습니다")
async def fortune(interaction: discord.Interaction):
    await interaction.response.send_message("운세 룰렛 돌리는 중...")
    await asyncio.sleep(2)
    fixed = sum(1 / d for _, _, d in FORTUNES if d)
    weights = [(1 / d if d else 1 - fixed) for _, _, d in FORTUNES]
    title, desc, denom = random.choices(FORTUNES, weights=weights, k=1)[0]
    if title == "흉":
        desc = random.choice(BAD_LUCK)
    number = random.randint(1, 45)
    color = random.choice(LUCKY_COLORS)
    await interaction.edit_original_response(
        content=(
            f"{interaction.user.mention}님의 오늘의 운세\n"
            f"## {title}\n"
            f"{desc}\n"
            + (f"(확률 1/{denom})\n" if denom else "")
            + f"행운의 숫자: **{number}** / 행운의 색: **{color}**"
        )
    )


# 주사위: /주사위 [면수] [개수]
@bot.tree.command(name="주사위", description="주사위를 굴립니다")
@app_commands.describe(sides="주사위 면 수 (기본 6)", count="굴릴 개수 (기본 1)")
async def dice(
    interaction: discord.Interaction,
    sides: app_commands.Range[int, 2, 1000] = 6,
    count: app_commands.Range[int, 1, 10] = 1,
):
    rolls = [random.randint(1, sides) for _ in range(count)]
    if count == 1:
        msg = f"{rolls[0]} (1~{sides})"
    else:
        msg = f"{' + '.join(map(str, rolls))} = **{sum(rolls)}** (1~{sides} x {count}개)"
    await interaction.response.send_message(msg)


# 번역: /번역 <내용> <언어>
LANGS = {
    "영어": "en",
    "한국어": "ko",
    "일본어": "ja",
    "중국어(간체)": "zh-CN",
    "중국어(번체)": "zh-TW",
    "스페인어": "es",
    "프랑스어": "fr",
    "독일어": "de",
    "러시아어": "ru",
    "이탈리아어": "it",
    "포르투갈어": "pt",
    "네덜란드어": "nl",
    "폴란드어": "pl",
    "터키어": "tr",
    "아랍어": "ar",
    "힌디어": "hi",
    "베트남어": "vi",
    "태국어": "th",
    "인도네시아어": "id",
    "말레이어": "ms",
    "필리핀어": "tl",
    "우크라이나어": "uk",
    "그리스어": "el",
    "스웨덴어": "sv",
    "히브리어": "iw",
}


@bot.tree.command(name="번역", description="입력한 글을 원하는 언어로 번역합니다")
@app_commands.describe(text="번역할 내용", language="번역할 언어")
@app_commands.choices(
    language=[app_commands.Choice(name=n, value=c) for n, c in LANGS.items()]
)
async def translate(
    interaction: discord.Interaction, text: str, language: app_commands.Choice[str]
):
    await interaction.response.defer()  # 번역에 시간이 걸릴 수 있어서 먼저 응답
    url = "https://translate.googleapis.com/translate_a/single"
    params = {"client": "gtx", "sl": "auto", "tl": language.value, "dt": "t", "q": text}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url, params=params, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                data = await resp.json(content_type=None)
        result = "".join(part[0] for part in data[0] if part[0])
        await interaction.followup.send(
            f"**원문**: {text}\n**{language.name}**: {result}"
        )
    except Exception:
        await interaction.followup.send("번역에 실패했어요. 잠시 후 다시 시도해주세요.")
_synced = False


@bot.event
async def on_connect():
    print("Discord gateway에 연결됐어요.")


@bot.event
async def on_disconnect():
    print("Discord 연결이 끊어졌어요. (자동 재연결 시도 중)")


@bot.event
async def on_resumed():
    print("Discord 연결이 복구됐어요.")


@bot.event
async def on_ready():
    global _synced

    if not _synced:
        try:
            await asyncio.wait_for(bot.tree.sync(), timeout=60)
            print("슬래시 명령어 동기화 완료.")
        except Exception as e:
            print(f"슬래시 명령어 동기화 실패(봇은 계속 동작해요): {e}")
        _synced = True

    print(f"로그인 완료: {bot.user} (ID: {bot.user.id})")


# ===== 하루봇 경고 알림 =====
# 하루봇이 WATCH_CHANNEL_NAME 채널에 "경고를 지급했어요" 임베드를 올리면,
# /경고알림설정 으로 정한 채널에 알림을 보내요.
WATCH_CHANNEL_NAME = None  # 특정 채널만 감시하려면 채널 이름(예: "처벌-로그"), None이면 봇이 볼 수 있는 모든 채널
HARU_BOT_ID = None  # 하루봇의 사용자 ID를 알면 숫자로 넣으세요 (None이면 모든 봇의 경고 임베드를 감지)
ALERT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert_config.json")
HANDLED_WARNINGS: list = []  # 같은 경고를 두 번 알리지 않으려고 처리한 메시지 ID를 기억


def load_alert_data() -> dict:
    return store.get_alert()


def save_alert_data(data: dict) -> None:
    store.save_alert(data)


def parse_warning(title, fields):
    """하루봇의 경고 임베드면 {대상, 현재 경고, 사유}를 돌려주고, 아니면 None."""
    if not title or "경고를 지급" not in title:
        return None
    info = {str(name).strip(): str(value) for name, value in fields}
    return {
        "target": info.get("대상", "알 수 없음"),
        "count": info.get("현재 경고", "알 수 없음"),
        "reason": info.get("사유", "없음"),
    }


def build_alert_content(parsed: dict, role_id=None):
    """알림 본문(경고받은 사람 멘션 포함)과 멘션할 사용자 ID 목록을 만들어요."""
    user_ids = [int(i) for i in re.findall(r"<@!?(\d+)>", parsed["target"])]
    lines = []
    if role_id:
        lines.append(f"<@&{role_id}>")
    if user_ids:
        who = " ".join(f"<@{i}>" for i in user_ids)
        lines.append(f"{who}님이 경고를 받았습니다.")
    else:
        lines.append(f"{parsed['target'][:100]}님이 경고를 받았습니다.")
    return "\n".join(lines), user_ids


def build_alert_embed(parsed: dict, moderator, jump_url) -> discord.Embed:
    embed = discord.Embed(title="경고 알림", color=discord.Color.orange())
    embed.add_field(name="대상", value=parsed["target"][:1024], inline=True)
    embed.add_field(name="현재 경고", value=parsed["count"][:1024], inline=True)
    embed.add_field(name="사유", value=parsed["reason"][:1024], inline=False)
    if moderator:
        embed.add_field(name="지급자", value=moderator.mention, inline=True)
    if jump_url:
        embed.add_field(name="원본 메시지", value=f"[바로가기]({jump_url})", inline=True)
    return embed


async def send_alert(guild: discord.Guild, parsed: dict, moderator=None, jump_url=None):
    config = load_alert_data().get(str(guild.id))
    if not config:
        print("경고 알림 채널이 설정되지 않았어요. /경고알림설정 으로 정해주세요.")
        return False
    channel = guild.get_channel(config["channel"])
    if channel is None:
        print("설정된 알림 채널을 찾을 수 없어요. /경고알림설정 으로 다시 정해주세요.")
        return False
    content, user_ids = build_alert_content(parsed, config.get("role"))
    try:
        await channel.send(
            content=content,
            embed=build_alert_embed(parsed, moderator, jump_url),
            # 경고받은 사람과 (설정했다면) 지정한 역할만 실제로 알림이 가요
            allowed_mentions=discord.AllowedMentions(
                roles=True,
                users=[discord.Object(id=i) for i in user_ids],
                everyone=False,
            ),
        )
        return True
    except (discord.Forbidden, discord.HTTPException) as e:
        print(f"경고 알림 전송 실패: {e}")
        return False


RECENT_ALERTS: dict = {}  # 같은 경고가 여러 채널에 올라와도 알림은 한 번만


async def handle_warning_message(message: discord.Message):
    if message.guild is None or message.author.id == bot.user.id:
        return
    if HARU_BOT_ID and message.author.id != HARU_BOT_ID:
        return
    if message.id in HANDLED_WARNINGS:
        return
    for embed in message.embeds:
        fields = [(f.name, f.value) for f in embed.fields]
        # 제목이 임베드의 title이 아니라 author(아이콘이 붙은 머리글)나 설명에 있을 수도 있어서 모두 확인
        header = " ".join(
            t for t in (
                embed.title,
                embed.author.name if embed.author else None,
                embed.description,
            ) if t
        )
        parsed = parse_warning(header, fields)
        if not parsed:
            if "경고" in header:
                print(
                    f"경고 관련 임베드를 봤지만 형식이 달라서 무시했어요: 작성자={message.author}, "
                    f"제목={embed.title!r}, 머리글={embed.author.name if embed.author else None!r}, "
                    f"필드={[n for n, _ in fields]}"
                )
            continue
        channel_name = getattr(message.channel, "name", None)
        print(f"경고 메시지 감지: 채널={channel_name}, 대상={parsed['target']}, 경고={parsed['count']}")
        if WATCH_CHANNEL_NAME and channel_name != WATCH_CHANNEL_NAME:
            print(f"  -> 감시 채널({WATCH_CHANNEL_NAME})이 아니라서 무시했어요.")
            return
        HANDLED_WARNINGS.append(message.id)
        del HANDLED_WARNINGS[:-200]  # 최근 200개만 기억
        key = (message.guild.id, parsed["target"], parsed["count"], parsed["reason"])
        now = time.monotonic()
        if now - RECENT_ALERTS.get(key, -999) < 30:
            print("  -> 방금 같은 경고를 알려서 중복이라 건너뛰었어요.")
            return
        RECENT_ALERTS[key] = now
        for k in [k for k, t in RECENT_ALERTS.items() if now - t > 60]:
            del RECENT_ALERTS[k]
        # /경고 를 쓴 사람(지급자)
        meta = getattr(message, "interaction_metadata", None)
        moderator = getattr(meta, "user", None)
        if moderator is None:
            moderator = getattr(getattr(message, "interaction", None), "user", None)
        ok = await send_alert(message.guild, parsed, moderator, message.jump_url)
        print("  -> 알림을 보냈어요." if ok else "  -> 알림을 보내지 못했어요.")
        return


# 하루봇이 메시지를 올린 뒤 임베드를 나중에 채우는 경우도 감지
@bot.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent):
    data = payload.data
    if not data.get("embeds") or not data.get("author", {}).get("bot"):
        return
    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        return
    try:
        message = await channel.fetch_message(payload.message_id)
    except discord.HTTPException:
        return
    await handle_warning_message(message)


# 알림 채널 설정: /경고알림설정 #채널 [@역할]
@bot.tree.command(name="경고알림설정", description="하루봇 경고 알림을 받을 채널을 정합니다")
@app_commands.describe(channel="알림을 보낼 채널", role="알림 때 멘션할 역할 (선택)")
@app_commands.default_permissions(manage_guild=True)
async def set_alert(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    role: discord.Role = None,
):
    data = load_alert_data()
    data[str(interaction.guild_id)] = {
        "channel": channel.id,
        "role": role.id if role else None,
    }
    save_alert_data(data)
    extra = f" ({role.mention} 멘션)" if role else ""
    await interaction.response.send_message(
        f"경고 알림을 {channel.mention} 채널로 보낼게요.{extra}",
        allowed_mentions=discord.AllowedMentions.none(),
    )


# 알림 끄기: /경고알림해제
@bot.tree.command(name="경고알림해제", description="하루봇 경고 알림을 끕니다")
@app_commands.default_permissions(manage_guild=True)
async def unset_alert(interaction: discord.Interaction):
    data = load_alert_data()
    if data.pop(str(interaction.guild_id), None) is None:
        await interaction.response.send_message("설정된 알림이 없어요.", ephemeral=True)
        return
    save_alert_data(data)
    await interaction.response.send_message("경고 알림을 껐어요.")


# 알림 테스트: /경고알림테스트  (가짜 경고로 알림이 잘 가는지 확인)
@bot.tree.command(name="경고알림테스트", description="가짜 경고로 알림이 잘 오는지 확인합니다")
@app_commands.default_permissions(manage_guild=True)
async def test_alert(interaction: discord.Interaction):
    parsed = {"target": interaction.user.mention, "count": "1 / 5 (+ 1)", "reason": "TEST"}
    ok = await send_alert(interaction.guild, parsed, interaction.user)
    await interaction.response.send_message(
        "테스트 알림을 보냈어요." if ok else
        "알림을 못 보냈어요. /경고알림설정 으로 채널을 정했는지, 봇이 그 채널에 메시지를 보낼 수 있는지 확인해주세요.",
        ephemeral=True,
    )


# ===== 삭제 로그 =====
# 메시지가 지워지면 /삭제로그설정 으로 정한 채널에 "누가 쓴 어떤 글이 지워졌는지" 남겨요.
# 이미지는 지워지면 디스코드에서 못 가져오기 때문에, 올라오는 순간 미리 받아 두었다가
# 삭제되면 로그 채널에 다시 올려줘요. (봇을 껐다 켜면 미리 받아 둔 이미지는 사라져요)
DELETE_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "delete_log_config.json")
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 이미지 1장 최대 8MB
MAX_CACHE_BYTES = 100 * 1024 * 1024  # 미리 받아 두는 이미지 총량 100MB (넘으면 오래된 것부터 버림)
MAX_IMAGES_PER_MESSAGE = 4
MEDIA_CACHE: "OrderedDict[int, dict]" = OrderedDict()
MEDIA_CACHE_SIZE = [0]
PENDING_MEDIA: dict = {}


def load_delete_log_data() -> dict:
    return store.get_dlog()


def save_delete_log_data(data: dict) -> None:
    store.save_dlog(data)


def store_media(message_id: int, record: dict) -> None:
    size = sum(len(d) for _, d in record["files"])
    MEDIA_CACHE[message_id] = record
    MEDIA_CACHE_SIZE[0] += size
    while MEDIA_CACHE_SIZE[0] > MAX_CACHE_BYTES and MEDIA_CACHE:
        _, old = MEDIA_CACHE.popitem(last=False)
        MEDIA_CACHE_SIZE[0] -= sum(len(d) for _, d in old["files"])


def pop_media(message_id: int):
    record = MEDIA_CACHE.pop(message_id, None)
    if record:
        MEDIA_CACHE_SIZE[0] -= sum(len(d) for _, d in record["files"])
    return record


async def cache_message_images(message: discord.Message):
    """올라온 이미지를 미리 받아 둬요 (나중에 지워져도 로그에 보여주려고)."""
    try:
        files = []
        for att in message.attachments[:MAX_IMAGES_PER_MESSAGE]:
            if not (att.content_type or "").startswith("image/"):
                continue
            if att.size > MAX_IMAGE_BYTES:
                continue
            try:
                files.append((att.filename, await att.read()))
            except discord.HTTPException:
                continue
        if files:
            store_media(message.id, {
                "author": message.author,
                "channel_id": message.channel.id,
                "content": message.content,
                "created_at": message.created_at,
                "files": files,
            })
    finally:
        PENDING_MEDIA.pop(message.id, None)


def safe_filename(index: int, original: str) -> str:
    ext = original.rsplit(".", 1)[-1].lower() if "." in original else "png"
    if not re.fullmatch(r"[a-z0-9]{1,5}", ext):
        ext = "png"
    return f"deleted{index}.{ext}"


WEBHOOK_CACHE: dict = {}


async def get_log_webhook(channel: discord.TextChannel):
    """로그 채널의 '삭제로그' 웹훅을 찾거나 새로 만들어요. 권한이 없으면 None."""
    webhook = WEBHOOK_CACHE.get(channel.id)
    if webhook:
        return webhook
    try:
        for w in await channel.webhooks():
            if w.name == "삭제로그" and w.token:  # 이 봇이 만든 웹훅만 토큰이 있어요
                WEBHOOK_CACHE[channel.id] = w
                return w
        webhook = await channel.create_webhook(name="삭제로그")
        WEBHOOK_CACHE[channel.id] = webhook
        return webhook
    except (discord.Forbidden, discord.HTTPException):
        return None


async def find_deleter(guild: discord.Guild, channel_id: int, author):
    """감사 로그에서 삭제한 사람을 찾아요. 못 찾으면(본인이 지운 경우 등) None."""
    if author is None:
        return None
    await asyncio.sleep(1)  # 감사 로그에 기록되기까지 잠깐 기다림
    try:
        async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.message_delete):
            target_id = getattr(entry.target, "id", None)
            ch = getattr(entry.extra, "channel", None)
            age = (discord.utils.utcnow() - entry.created_at).total_seconds()
            if target_id == author.id and getattr(ch, "id", None) == channel_id and age < 15:
                return entry.user
    except (discord.Forbidden, discord.HTTPException):
        pass  # 감사 로그 보기 권한이 없으면 삭제자를 알 수 없어 생략
    return None


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    if payload.guild_id is None:
        return
    log_id = load_delete_log_data().get(str(payload.guild_id))
    log_channel = bot.get_channel(log_id) if log_id else None
    if log_channel is None or payload.channel_id == log_channel.id:
        return  # 설정 안 했거나, 로그 채널 안에서 지운 건 기록하지 않음

    # 이미지를 아직 받는 중이면 잠깐 기다림 (올리고 바로 지운 경우)
    pending = PENDING_MEDIA.get(payload.message_id)
    if pending:
        try:
            await asyncio.wait_for(asyncio.shield(pending), 5)
        except Exception:
            pass
    record = pop_media(payload.message_id)
    msg = payload.cached_message

    author = msg.author if msg else (record["author"] if record else None)
    if author is not None and author.id == bot.user.id:
        return
    content = msg.content if msg else (record["content"] if record else None)
    created = msg.created_at if msg else (record["created_at"] if record else None)

    # 삭제자 찾기: 관리자가 지웠다면 감사 로그에서, 아니면 작성자 본인이 지운 것으로 표시
    guild = log_channel.guild
    deleter = await find_deleter(guild, payload.channel_id, author)

    embed = discord.Embed(color=discord.Color.red())
    text = content[:3500] if content else ("(이미지)" if record else "(텍스트 없음)")
    footer = f"메시지 삭제 · <#{payload.channel_id}>"
    if deleter is not None:  # 다른 사람이 지웠을 때만 삭제자 표시
        footer += f" · 삭제자: {deleter.mention}"
    embed.description = f"{text}\n\n{footer}"

    def make_files():
        out = []
        if record:
            for i, (orig, data) in enumerate(record["files"], 1):
                out.append(discord.File(io.BytesIO(data), filename=safe_filename(i, orig)))
        return out

    files = make_files()
    if files:
        embed.set_image(url=f"attachment://{files[0].filename}")
    elif msg and msg.attachments:
        names = ", ".join(a.filename for a in msg.attachments)[:1000]
        embed.add_field(name="첨부파일 (이미지가 아니거나 너무 커서 저장하지 못했어요)", value=names, inline=False)

    # 1순위: 웹훅으로 보내서 글쓴이의 이름과 프로필 사진으로 올라오게 함
    if author is not None:
        webhook = await get_log_webhook(log_channel)
        if webhook:
            try:
                await webhook.send(
                    embed=embed,
                    files=files,
                    username=author.display_name[:80],
                    avatar_url=author.display_avatar.url,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            except discord.HTTPException as e:
                # 이름에 discord/clyde 가 들어가는 등 웹훅이 거절하면 일반 봇 메시지로 보냄
                print(f"웹훅 전송 실패, 일반 메시지로 대신 보내요: {e}")
                WEBHOOK_CACHE.pop(log_channel.id, None)
                files = make_files()
        if embed.author is None:
            embed.set_author(name=str(author), icon_url=author.display_avatar.url)

    # 2순위: 웹훅을 못 쓰면(권한 없음 등) 봇이 직접 올림
    try:
        await log_channel.send(embed=embed, files=files,
                               allowed_mentions=discord.AllowedMentions.none())
    except (discord.Forbidden, discord.HTTPException) as e:
        print(f"삭제 로그 전송 실패: {e}")


@bot.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent):
    if payload.guild_id is None:
        return
    log_id = load_delete_log_data().get(str(payload.guild_id))
    log_channel = bot.get_channel(log_id) if log_id else None
    if log_channel is None:
        return
    try:
        await log_channel.send(
            f"<#{payload.channel_id}>에서 메시지 {len(payload.message_ids)}개가 한꺼번에 삭제됐어요.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except (discord.Forbidden, discord.HTTPException):
        pass


# 삭제 로그 채널 설정: /삭제로그설정 #채널
@bot.tree.command(name="삭제로그설정", description="삭제된 메시지(이미지 포함)를 기록할 채널을 정합니다")
@app_commands.describe(channel="삭제 기록을 남길 채널")
@app_commands.default_permissions(manage_guild=True)
async def set_delete_log(interaction: discord.Interaction, channel: discord.TextChannel):
    data = load_delete_log_data()
    data[str(interaction.guild_id)] = channel.id
    save_delete_log_data(data)
    await interaction.response.send_message(f"삭제된 메시지를 {channel.mention} 채널에 기록할게요.")


# 삭제 로그 끄기: /삭제로그해제
@bot.tree.command(name="삭제로그해제", description="삭제 메시지 기록을 끕니다")
@app_commands.default_permissions(manage_guild=True)
async def unset_delete_log(interaction: discord.Interaction):
    data = load_delete_log_data()
    if data.pop(str(interaction.guild_id), None) is None:
        await interaction.response.send_message("설정된 삭제 로그가 없어요.", ephemeral=True)
        return
    save_delete_log_data(data)
    await interaction.response.send_message("삭제 메시지 기록을 껐어요.")


# ===== 가상 주식 게임 =====
# 서버 안에서만 쓰는 가짜 돈으로 우리 서버 전용 종목을 사고파는 게임이에요.
# 가격은 STOCK_TICK_MINUTES 분마다 랜덤하게 바뀌고, stock_data.json 파일에 저장돼서
# 봇을 껐다 켜도 내 돈과 주식이 유지돼요. (봇이 꺼져 있는 동안은 가격이 안 바뀌어요)
STOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stock_data.json")
START_CASH = 1_000_000  # 처음 받는 돈
DAILY_BONUS = 10_000  # /주식지원금 으로 하루에 한 번 받는 돈
MIN_PRICE = 100  # 주가가 이 밑으로는 안 내려가요
STOCK_TICK_MINUTES = 5  # 주가가 바뀌는 주기(분)
HISTORY_LEN = 30  # 기억하는 최근 가격 개수
MAX_STOCKS = 20
# (이름, 시작 가격, 변동폭) - 변동폭이 클수록 가격이 크게 출렁여요
DEFAULT_STOCKS = [
    ("현코전자", 50000, 0.02),
    ("붕어빵물산", 12000, 0.025),
    ("하루바이오", 30000, 0.03),
    ("라면식품", 8000, 0.015),
    ("컵깨짐산업", 3000, 0.04),
]

# DB(Supabase) 저장소. SUPABASE_URL/SUPABASE_KEY 환경변수가 없으면 위의 json 파일로 동작해요.
store = db.Store(
    start_cash=START_CASH,
    files={"stock": STOCK_FILE, "prob": PROB_FILE, "alert": ALERT_FILE, "dlog": DELETE_LOG_FILE},
)


def load_stock_data() -> dict:
    return store.get_stock()


def save_stock_data(data: dict) -> None:
    store.save_stock(data)


def new_stock(price: int, vol: float) -> dict:
    return {"price": price, "prev": price, "base": price, "vol": vol, "history": [price]}


def ensure_guild(data: dict, guild_id) -> dict:
    guilds = data.setdefault("guilds", {})
    g = guilds.get(str(guild_id))
    if g is None:
        g = {"stocks": {}, "players": {}, "last_event": ""}
        for name, price, vol in DEFAULT_STOCKS:
            g["stocks"][name] = new_stock(price, vol)
        guilds[str(guild_id)] = g
    return g


def ensure_player(g: dict, user_id) -> dict:
    p = g["players"].get(str(user_id))
    if p is None:
        p = {"cash": START_CASH, "holdings": {}, "last_bonus": 0}
        g["players"][str(user_id)] = p
    return p


def fmt_won(n) -> str:
    return f"{int(round(n)):,}원"


def total_assets(g: dict, p: dict) -> int:
    total = p["cash"]
    for name, h in p["holdings"].items():
        if name in g["stocks"]:
            total += h["qty"] * g["stocks"][name]["price"]
    return total


def sparkline(values) -> str:
    bars = "▁▂▃▄▅▆▇█"
    lo, hi = min(values), max(values)
    if hi == lo:
        return bars[3] * len(values)
    return "".join(bars[int((v - lo) / (hi - lo) * 7)] for v in values)


def change_text(st: dict) -> str:
    prev, price = st["prev"], st["price"]
    diff = price - prev
    pct = diff / prev * 100 if prev else 0
    arrow = "▲" if diff > 0 else "▼" if diff < 0 else "-"
    return f"{arrow} {abs(diff):,} ({abs(pct):.2f}%)"


# ----- 주가 변동 / 소식 -----
# 종목 이름에 이 글자가 들어 있으면 그 업종으로 봐요. (같은 업종끼리 같이 움직이고 업종 소식도 나와요)
SECTOR_KEYWORDS = [
    ("항공", ("항공", "에어")),
    ("자동차", ("자동차", "모터")),
    ("전자", ("전자", "테크", "반도체", "컴퓨터")),
    ("바이오", ("바이오", "제약", "약품")),
    ("식품", ("식품", "물산", "푸드", "빵", "라면")),
    ("금융", ("은행", "금융", "증권", "보험")),
    ("건설", ("개발", "건설", "건축")),
]
NO_SECTOR = "기타"  # 업종을 못 정한 종목은 업종 연동 없이 혼자 움직여요

SECTOR_SHOCK_STD = 0.008  # 업종 전체가 매 변동마다 같이 흔들리는 정도
SECTOR_BETA = 0.5  # 종목이 업종 흐름을 따라가는 비율
MOMENTUM_KEEP = 0.5  # 직전 변동이 다음 변동에 남는 비율 (0이면 관성 없음)
MOMENTUM_WEIGHT = 0.25  # 관성이 가격에 주는 영향
REGIME_START_P = 0.008  # 가만히 있다가 상승세/하락세가 시작될 확률(종목·변동당)
REGIME_DRIFT = 0.35  # 상승세/하락세일 때 변동폭의 몇 배만큼 한쪽으로 기울지
SECTOR_EVENT_P = 0.03  # 업종 전체 호재/악재가 터질 확률(변동당)
PEER_SPILLOVER = 0.2  # 한 종목의 급변동이 같은 업종 다른 종목에 번지는 비율
NEWS_KEEP = 30  # 저장해 두는 소식 개수

# 업종별 소식 문구. {n}=종목 이름. 앞에 '큰/소폭' 같은 크기 표현이 붙어서 나가요.
STOCK_NEWS = {
    "전자": (["신형 반도체 대량 수주 소식에", "차세대 제품 공개 이후 주문이 몰리며", "해외 대형 고객사와 공급 계약을 맺으며"],
             ["주력 제품 발열 논란이 퍼지며", "핵심 부품 공급이 끊겼다는 소식에", "신제품 출시가 연기되며"]),
    "식품": (["신제품이 입소문을 타며", "해외 수출 물량이 크게 늘며", "원재료 가격이 안정돼 이익이 늘 거라는 전망에"],
             ["위생 점검에서 문제가 지적되며", "원재료 값이 오르며 수익성 우려에", "불매 움직임이 퍼지며"]),
    "바이오": (["신약 임상 2상 통과 소식에", "기술 수출 계약이 성사되며", "주요 학회에서 연구 결과가 호평받으며"],
             ["임상 시험에서 부작용이 보고되며", "허가 심사가 미뤄진다는 소식에", "핵심 연구진이 이탈한다는 소식에"]),
    "항공": (["여객 수요가 폭발하며", "노선 확대와 항공권 가격 인상 소식에", "국제 유가가 내려 비용 부담이 줄 거라는 전망에"],
             ["기체 결함 점검으로 운항이 줄줄이 취소되며", "유가가 치솟아 비용 부담이 커지며", "파업 예고 소식에"]),
    "자동차": (["신형 모델 사전 계약이 몰리며", "해외 공장 증설 소식에", "전기차 판매가 급증하며"],
             ["대규모 리콜 소식에", "부품 수급 차질로 생산이 멈추며", "신차 판매가 기대에 못 미치며"]),
    "금융": (["기준금리 인상으로 이자 수익이 늘 거란 기대에", "분기 순이익이 시장 예상을 웃돌며", "배당 확대 발표에"],
             ["부실 대출이 늘었다는 소식에", "금융 당국의 제재 소식에", "분기 실적이 시장 예상을 밑돌며"]),
    "건설": (["대형 개발 사업을 따내며", "신도시 개발 호재 소식에", "분양이 완판되며"],
             ["공사 현장 사고로 영업이 정지되며", "자재값이 폭등해 원가 부담이 커지며", "분양이 미달되며"]),
    NO_SECTOR: (["대규모 수주 소식에", "실적 개선 기대감에", "새 사업 진출 소식에"],
                ["실적 부진 우려에", "경영진 관련 악재가 불거지며", "사업 차질 소식에"]),
}
SECTOR_NEWS = {  # 업종 전체 소식 문구
    True: ["정부 지원책 발표에", "업황 회복 기대가 퍼지며", "관련 수요가 크게 늘며"],
    False: ["규제 강화 소식에", "업황 둔화 우려가 퍼지며", "수요가 위축되며"],
}
TREND_NEWS = {
    True: ["투자자들의 관심이 모이며 상승세에 올라탔어요", "매수세가 이어지며 오름세로 돌아섰어요"],
    False: ["매도세가 이어지며 내림세로 돌아섰어요", "투자 심리가 식으며 하락세로 접어들었어요"],
}


# 웹사이트에서 한 줄로 보여줄 짧은 이유. (디스코드는 위의 긴 문구를 그대로 써요)
SHORT_REASON = {
    "신형 반도체 대량 수주 소식에": "반도체 대량 수주", "차세대 제품 공개 이후 주문이 몰리며": "신제품 주문 폭주",
    "해외 대형 고객사와 공급 계약을 맺으며": "해외 공급 계약", "주력 제품 발열 논란이 퍼지며": "제품 발열 논란",
    "핵심 부품 공급이 끊겼다는 소식에": "부품 공급 중단", "신제품 출시가 연기되며": "신제품 출시 연기",
    "신제품이 입소문을 타며": "신제품 입소문", "해외 수출 물량이 크게 늘며": "수출 물량 증가",
    "원재료 가격이 안정돼 이익이 늘 거라는 전망에": "원가 안정·이익 개선", "위생 점검에서 문제가 지적되며": "위생 점검 지적",
    "원재료 값이 오르며 수익성 우려에": "원재료값 상승", "불매 움직임이 퍼지며": "불매 확산",
    "신약 임상 2상 통과 소식에": "임상 2상 통과", "기술 수출 계약이 성사되며": "기술 수출 계약",
    "주요 학회에서 연구 결과가 호평받으며": "학회 연구 호평", "임상 시험에서 부작용이 보고되며": "임상 부작용 보고",
    "허가 심사가 미뤄진다는 소식에": "허가 심사 지연", "핵심 연구진이 이탈한다는 소식에": "핵심 연구진 이탈",
    "여객 수요가 폭발하며": "여객 수요 폭발", "노선 확대와 항공권 가격 인상 소식에": "노선 확대·운임 인상",
    "국제 유가가 내려 비용 부담이 줄 거라는 전망에": "유가 하락", "기체 결함 점검으로 운항이 줄줄이 취소되며": "기체 결함·운항 취소",
    "유가가 치솟아 비용 부담이 커지며": "유가 급등", "파업 예고 소식에": "파업 예고",
    "신형 모델 사전 계약이 몰리며": "신차 사전계약 몰림", "해외 공장 증설 소식에": "해외 공장 증설",
    "전기차 판매가 급증하며": "전기차 판매 급증", "대규모 리콜 소식에": "대규모 리콜",
    "부품 수급 차질로 생산이 멈추며": "부품 차질·생산 중단", "신차 판매가 기대에 못 미치며": "신차 판매 부진",
    "기준금리 인상으로 이자 수익이 늘 거란 기대에": "금리 인상 수혜", "분기 순이익이 시장 예상을 웃돌며": "실적 예상 상회",
    "배당 확대 발표에": "배당 확대", "부실 대출이 늘었다는 소식에": "부실 대출 증가", "금융 당국의 제재 소식에": "당국 제재",
    "분기 실적이 시장 예상을 밑돌며": "실적 예상 하회",
    "대형 개발 사업을 따내며": "대형 사업 수주", "신도시 개발 호재 소식에": "신도시 개발", "분양이 완판되며": "분양 완판",
    "공사 현장 사고로 영업이 정지되며": "현장 사고·영업정지", "자재값이 폭등해 원가 부담이 커지며": "자재값 폭등", "분양이 미달되며": "분양 미달",
    "대규모 수주 소식에": "대규모 수주", "실적 개선 기대감에": "실적 개선 기대", "새 사업 진출 소식에": "신사업 진출",
    "실적 부진 우려에": "실적 부진 우려", "경영진 관련 악재가 불거지며": "경영진 악재", "사업 차질 소식에": "사업 차질",
    "정부 지원책 발표에": "정부 지원책", "업황 회복 기대가 퍼지며": "업황 회복 기대", "관련 수요가 크게 늘며": "수요 증가",
    "규제 강화 소식에": "규제 강화", "업황 둔화 우려가 퍼지며": "업황 둔화 우려", "수요가 위축되며": "수요 위축",
}


def _short(phrase: str) -> str:
    return SHORT_REASON.get(phrase) or re.sub(r"(소식에|전망에|에|며)$", "", phrase).strip()


def stock_sector(name: str, st: dict) -> str:
    """종목의 업종. 처음 정해지면 종목 정보에 저장해 둬요(관리자가 바꾼 값도 존중)."""
    sec = st.get("sector")
    if not sec:
        sec = NO_SECTOR
        for label, keys in SECTOR_KEYWORDS:
            if any(k in name for k in keys):
                sec = label
                break
        st["sector"] = sec
    return sec


def _size_word(pct: float) -> str:
    a = abs(pct)
    return "소폭" if a < 6 else "크게" if a < 12 else "급격히" if a < 20 else "폭발적으로"


def add_news(g: dict, kind: str, subject: str, text: str, pct: float = None, short: str = "", sector: str = "") -> str:
    """소식을 기록해요. text 는 디스코드용 긴 문장, short/sector 는 웹사이트용 한 줄 요약이에요."""
    line = text if pct is None else f"{text} ({pct:+.1f}%)"
    g["news"] = (list(g.get("news") or []) + [
        {"ts": int(time.time()), "kind": kind, "subject": subject, "text": line, "pct": pct,
         "short": short, "sector": sector}
    ])[-NEWS_KEEP:]
    return line


def tick_guild(g: dict) -> str:
    """한 번 가격을 바꿔요. 급등락·추세 전환·업종 소식이 있으면 소식으로 기록하고 마지막 한 줄을 돌려줘요.

    가격 변동 = 개별 랜덤 + 업종 흐름 + 직전 변동의 관성 + (상승세/하락세 중이면) 한쪽으로 기울기
                + (호재/악재가 터지면) 급변동 + 평균으로 되돌아오는 힘
    """
    stocks = g["stocks"]
    secs = {n: stock_sector(n, st) for n, st in stocks.items()}
    members = {}
    for n, sec in secs.items():
        if sec != NO_SECTOR:
            members.setdefault(sec, []).append(n)

    sector_move = {sec: random.gauss(0, SECTOR_SHOCK_STD) for sec in members}  # 업종 공통 흐름
    pending = []  # (kind, subject, 문구, 가격 변동을 붙일 종목 또는 None)

    # 업종 전체 호재/악재: 같은 업종 종목이 2개 이상일 때만
    wide = [sec for sec, ns in members.items() if len(ns) >= 2]
    if wide and random.random() < SECTOR_EVENT_P:
        sec = random.choice(wide)
        up = random.random() < 0.5
        sector_move[sec] += random.uniform(0.03, 0.07) * (1 if up else -1)
        sphrase = random.choice(SECTOR_NEWS[up])
        pending.append(("업종호재" if up else "업종악재", sec,
                        f"{sec} 업종 전체가 {sphrase} {'들썩여요' if up else '움츠러들어요'}", None, _short(sphrase), sec))

    # 개별 호재/악재 (변동폭이 큰 종목일수록 소식이 잦아요)
    jumps = {}
    for n, st in stocks.items():
        if random.random() < min(0.06, 0.008 + st["vol"] * 0.5):
            up = random.random() < 0.5
            jumps[n] = random.uniform(0.08, 0.22) * (1 if up else -1)
    spill = {n: 0.0 for n in stocks}
    for n, j in jumps.items():
        for peer in members.get(secs[n], []):
            if peer != n:
                spill[peer] += j * PEER_SPILLOVER

    for name, st in stocks.items():
        vol = st["vol"]
        mom = float(st.get("mom") or 0.0)
        regime = int(st.get("regime") or 0)
        left = int(st.get("regime_left") or 0)

        change = random.gauss(0, vol)
        change += 0.5 * vol ** 2  # 출렁이다 보면 평균이 슬금슬금 내려가는 현상을 보정
        change += 0.02 * (st["base"] - st["price"]) / st["base"]  # 너무 멀리 가면 살짝 되돌아와요
        change += SECTOR_BETA * sector_move.get(secs[name], 0.0) + spill[name]
        change += MOMENTUM_WEIGHT * mom

        if left > 0 and regime:  # 상승세/하락세 진행 중
            change += regime * REGIME_DRIFT * vol
            left -= 1
            if left == 0:
                regime = 0
        elif name not in jumps and random.random() < REGIME_START_P:  # 조용히 추세가 시작돼요
            up = random.random() < 0.5
            regime, left = (1 if up else -1), random.randint(4, 10)
            pending.append(("상승세" if up else "하락세", name, f"{name}, {random.choice(TREND_NEWS[up])}", None,
                            "상승세 전환" if up else "하락세 전환", secs[name]))

        if name in jumps:
            change += jumps[name]
            regime, left = (1 if jumps[name] > 0 else -1), random.randint(3, 6)  # 소식 뒤에도 한동안 그 방향으로 기울어요
            pending.append(("호재" if jumps[name] > 0 else "악재", name, name, name, "", secs[name]))

        change = max(-0.30, min(0.30, change))
        st["prev"] = st["price"]
        st["price"] = max(MIN_PRICE, int(round(st["price"] * (1 + change))))
        real = (st["price"] - st["prev"]) / st["prev"] if st["prev"] else 0.0
        st["mom"] = round(MOMENTUM_KEEP * mom + (1 - MOMENTUM_KEEP) * real, 6)
        st["regime"], st["regime_left"] = regime, left
        st["history"] = (st["history"] + [st["price"]])[-HISTORY_LEN:]

    event_text = ""
    for kind, subject, text, who, short, sec_label in pending:
        if who is not None:  # 개별 호재/악재: 실제로 얼마나 움직였는지를 붙여요
            st = stocks[who]
            pct = (st["price"] - st["prev"]) / st["prev"] * 100 if st["prev"] else 0.0
            up = kind == "호재"
            phrase = random.choice(STOCK_NEWS.get(secs[who], STOCK_NEWS[NO_SECTOR])[0 if up else 1])
            short = _short(phrase)
            text = f"{who}, {phrase} 주가가 {_size_word(pct)} {'오르고' if up else '내리고'} 있어요"
            if any(p != who for p in members.get(secs[who], [])):
                text += f" (같은 {secs[who]} 업종도 영향)"
            event_text = add_news(g, kind, subject, text, pct, short, sec_label)
        else:
            event_text = add_news(g, kind, subject, text, None, short, sec_label)
    now = time.time()  # 마지막 변동 시각과 가격 기록 시각(그래프의 가로축용)
    g["last_tick"] = now
    g["tick_times"] = (list(g.get("tick_times") or []) + [now])[-HISTORY_LEN:]
    if event_text:
        g["last_event"] = event_text
    return event_text


def do_buy(g: dict, user_id, name: str, qty=None):
    st = g["stocks"].get(name)
    if st is None:
        return False, f"'{name}' 종목이 없어요. `/주식목록`으로 확인해주세요."
    p = ensure_player(g, user_id)
    price = st["price"]
    if qty is None:  # 수량을 안 적으면 살 수 있는 만큼 전부
        qty = p["cash"] // price
    if qty < 1:
        return False, f"돈이 부족해요. (보유 {fmt_won(p['cash'])}, {name} 1주 {fmt_won(price)})"
    cost = qty * price
    if cost > p["cash"]:
        return False, f"돈이 부족해요. (필요 {fmt_won(cost)}, 보유 {fmt_won(p['cash'])})"
    p["cash"] -= cost
    h = p["holdings"].setdefault(name, {"qty": 0, "avg": 0.0})
    h["avg"] = (h["avg"] * h["qty"] + cost) / (h["qty"] + qty)
    h["qty"] += qty
    db.add_event(g, user_id, "buy", stock_name=name, qty=qty, price=price,
                 amount=-cost, cash_after=p["cash"])
    return True, (
        f"**{name}** {qty:,}주를 주당 {fmt_won(price)}에 샀어요. (총 {fmt_won(cost)})\n"
        f"남은 돈: {fmt_won(p['cash'])}"
    )


def do_sell(g: dict, user_id, name: str, qty=None):
    st = g["stocks"].get(name)
    if st is None:
        return False, f"'{name}' 종목이 없어요. `/주식목록`으로 확인해주세요."
    p = ensure_player(g, user_id)
    h = p["holdings"].get(name)
    if not h or h["qty"] < 1:
        return False, f"{name} 주식을 갖고 있지 않아요."
    if qty is None:  # 수량을 안 적으면 전부
        qty = h["qty"]
    if qty > h["qty"]:
        return False, f"가진 수량보다 많아요. (보유 {h['qty']:,}주)"
    price = st["price"]
    revenue = qty * price
    profit = revenue - h["avg"] * qty
    pct = profit / (h["avg"] * qty) * 100 if h["avg"] else 0
    p["cash"] += revenue
    h["qty"] -= qty
    if h["qty"] == 0:
        del p["holdings"][name]
    db.add_event(g, user_id, "sell", stock_name=name, qty=qty, price=price,
                 amount=revenue, cash_after=p["cash"], profit=profit)
    sign = "+" if profit >= 0 else "-"
    return True, (
        f"**{name}** {qty:,}주를 주당 {fmt_won(price)}에 팔았어요. (총 {fmt_won(revenue)})\n"
        f"손익: {sign}{fmt_won(abs(profit))} ({sign}{abs(pct):.2f}%)\n"
        f"보유 현금: {fmt_won(p['cash'])}"
    )


def do_bonus(g: dict, user_id):
    p = ensure_player(g, user_id)
    now = time.time()
    left = p["last_bonus"] + 24 * 3600 - now
    if left > 0:
        h, m = int(left // 3600), int(left % 3600 // 60)
        return False, f"아직 받을 수 없어요. {h}시간 {m}분 뒤에 다시 받을 수 있어요."
    p["cash"] += DAILY_BONUS
    p["last_bonus"] = now
    db.add_event(g, user_id, "bonus", amount=DAILY_BONUS, cash_after=p["cash"])
    return True, f"지원금 {fmt_won(DAILY_BONUS)}을 받았어요. 보유 현금: {fmt_won(p['cash'])}"


def do_give_money(g: dict, user_id, amount: int, by=None) -> int:
    """관리자가 돈을 줘요. 처음 쓰는 사람이면 시작 자금과 함께 계정이 만들어져요."""
    p = ensure_player(g, user_id)
    p["cash"] += amount
    db.add_event(g, user_id, "admin_give", amount=amount, cash_after=p["cash"], counterparty_id=by)
    return p["cash"]


def do_take_money(g: dict, user_id, amount: int, by=None):
    """관리자가 돈을 빼요. 가진 돈보다 많으면 있는 만큼만 빼요.
    (실제로 뺀 금액, 뺀 뒤 현금)을 돌려줘요."""
    p = ensure_player(g, user_id)
    taken = min(amount, p["cash"])
    p["cash"] -= taken
    db.add_event(g, user_id, "admin_take", amount=-taken, cash_after=p["cash"], counterparty_id=by)
    return taken, p["cash"]


def do_transfer(g: dict, from_id, to_id, amount: int):
    """유저끼리 송금해요. 성공하면 (보낸 사람 현금, 받은 사람 현금)을 돌려줘요."""
    sender = ensure_player(g, from_id)
    if amount > sender["cash"]:
        return False, (
            f"돈이 부족해요. (보내려는 금액 {fmt_won(amount)}, 보유 {fmt_won(sender['cash'])})"
        )
    receiver = g["players"].get(str(to_id))
    if receiver is None:
        return False, "받는 사람이 아직 주식 게임에 참여하지 않았어요. `/내주식`으로 먼저 시작하게 해주세요."
    sender["cash"] -= amount
    receiver["cash"] += amount
    db.add_event(g, from_id, "transfer_out", amount=-amount, cash_after=sender["cash"], counterparty_id=to_id)
    db.add_event(g, to_id, "transfer_in", amount=amount, cash_after=receiver["cash"], counterparty_id=from_id)
    return True, (sender["cash"], receiver["cash"])


@tasks.loop(minutes=STOCK_TICK_MINUTES)
async def stock_tick():
    try:
        if not store.loaded:
            return  # DB를 아직 못 불러왔으면 기본값으로 덮어쓰지 않게 건너뜀
        data = load_stock_data()
        for g in data.get("guilds", {}).values():
            tick_guild(g)
        save_stock_data(data)
    except Exception as e:  # 한 번 실패해도 반복이 멈추지 않게
        print(f"주가 갱신 중 오류: {e}")


def stock_next_change_text() -> str:
    nxt = stock_tick.next_iteration
    if nxt is None:
        return f"가격은 {STOCK_TICK_MINUTES}분마다 바뀌어요."
    remaining = (nxt - discord.utils.utcnow()).total_seconds()
    if remaining < 0:
        remaining = 0
    total = int(remaining)
    m, s = divmod(total, 60)
    if m > 0:
        return f"가격은 {STOCK_TICK_MINUTES}분마다 바뀌어요. (다음 변동까지 {m}분 {s}초)"
    return f"가격은 {STOCK_TICK_MINUTES}분마다 바뀌어요. (다음 변동까지 {s}초)"


async def stock_autocomplete(interaction: discord.Interaction, current: str):
    g = ensure_guild(load_stock_data(), interaction.guild_id)
    names = [n for n in g["stocks"] if current in n][:25]
    return [app_commands.Choice(name=n, value=n) for n in names]


# ----- 주식목록 / 주식그래프 화면 -----
KST = timezone(timedelta(hours=9))
FONT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "NanumGothic.ttf")
STOCK_EMBED_COLOR = discord.Color.from_rgb(128, 132, 142)  # 회색


def last_change_ts(g: dict) -> int:
    """마지막으로 주가가 바뀐 시각(초). 아직 기록이 없으면 다음 변동 시각에서 거꾸로 계산해요."""
    ts = g.get("last_tick")
    if ts:
        return int(ts)
    nxt = stock_tick.next_iteration
    if nxt is not None:
        return int(nxt.timestamp() - STOCK_TICK_MINUTES * 60)
    return int(time.time())


def next_change_short() -> str:
    nxt = stock_tick.next_iteration
    if nxt is None:
        return f"{STOCK_TICK_MINUTES}분마다 변동"
    total = max(0, int((nxt - discord.utils.utcnow()).total_seconds()))
    m, s = divmod(total, 60)
    return f"다음 변동: {m}분 {s}초 후" if m else f"다음 변동: {s}초 후"


def _web_guild_name(gid) -> str:
    g = bot.get_guild(int(gid)) if str(gid).isdigit() else None
    return g.name if g else f"서버 {str(gid)[-4:]}"


def _web_member_name(gid, uid) -> str:
    g = bot.get_guild(int(gid)) if str(gid).isdigit() else None
    m = g.get_member(int(uid)) if g and str(uid).isdigit() else None
    return m.display_name if m else f"유저 {str(uid)[-4:]}"


def _web_next_tick():
    nxt = stock_tick.next_iteration
    return nxt.timestamp() if nxt is not None else None


async def _web_trade_async(gid, uid, stock, side, qty, expect):
    """웹에서 온 거래를 봇의 메인 흐름에서 처리해요. (불러오기~저장 사이에 await 가 없어서 명령어와 겹치지 않아요)"""
    if not store.loaded:
        return 503, {"error": "데이터를 아직 불러오는 중이에요. 잠시 뒤에 다시 해주세요."}
    data = load_stock_data()
    g = data.get("guilds", {}).get(str(gid))
    st = g["stocks"].get(stock) if g else None
    if st is None:
        return 404, {"error": f"'{stock}' 종목이 없어요."}
    if str(uid) not in g["players"]:
        return 404, {"error": "아직 주식 게임에 참여하지 않았어요. 디스코드에서 `/내주식`을 먼저 써보세요."}
    if st["price"] != expect:
        return 409, {"error": f"그 사이 가격이 바뀌었어요. 새 가격 {st['price']:,}원으로 다시 확인해주세요.",
                     "price": st["price"]}
    ok, msg = (do_buy if side == "buy" else do_sell)(g, int(uid), stock, qty)
    if not ok:
        return 400, {"error": msg.replace("**", "").replace("`", "")}
    save_stock_data(data)
    return 200, {"message": msg.replace("**", "").replace("`", "")}


async def _web_trade_batch_async(gid, uid, orders):
    """여러 거래를 한 번에 처리해요. 매도를 먼저, 그다음 매수. 각 주문은 따로 성공/실패하고, 저장은 한 번만 해요."""
    if not store.loaded:
        return 503, {"error": "데이터를 아직 불러오는 중이에요. 잠시 뒤에 다시 해주세요."}
    data = load_stock_data()
    g = data.get("guilds", {}).get(str(gid))
    if g is None:
        return 404, {"error": "서버를 찾을 수 없어요."}
    if str(uid) not in g["players"]:
        return 404, {"error": "아직 주식 게임에 참여하지 않았어요. 디스코드에서 `/내주식`을 먼저 써보세요."}
    results, done = [], 0
    for o in sorted(orders, key=lambda x: x["side"] != "sell"):  # sell 먼저
        st = g["stocks"].get(o["stock"])
        r = {"stock": o["stock"], "side": o["side"]}
        if st is None:
            r.update(ok=False, error="종목이 없어요.")
        elif st["price"] != o["price"]:
            r.update(ok=False, error=f"가격이 바뀌었어요 (새 가격 {st['price']:,}원). 건너뛰었어요.")
        else:
            ok, msg = (do_buy if o["side"] == "buy" else do_sell)(g, int(uid), o["stock"], o["qty"])
            msg = msg.replace("**", "").replace("`", "")
            if ok:
                done += 1
                r.update(ok=True, message=msg.split("\n")[0])
            else:
                r.update(ok=False, error=msg)
        results.append(r)
    if done:
        save_stock_data(data)
    return 200, {"results": results, "done": done, "total": len(results)}


def _web_trade_batch(gid, uid, orders):
    fut = asyncio.run_coroutine_threadsafe(_web_trade_batch_async(gid, uid, orders), bot.loop)
    return fut.result(timeout=20)


def _web_trade(gid, uid, stock, side, qty, expect):
    fut = asyncio.run_coroutine_threadsafe(_web_trade_async(gid, uid, stock, side, qty, expect), bot.loop)
    return fut.result(timeout=15)


def _web_is_member(gid, uid) -> bool:
    g = bot.get_guild(int(gid)) if str(gid).isdigit() else None
    return bool(g and str(uid).isdigit() and g.get_member(int(uid)) is not None)


webapp.set_context(
    short_reason=_short, trade=_web_trade, trade_batch=_web_trade_batch, is_member=_web_is_member, client_id=lambda: bot.user.id if bot.user else None,
    get_stock=load_stock_data, guild_name=_web_guild_name, member_name=_web_member_name,
    next_tick_ts=_web_next_tick, sector_of=lambda name, st: stock_sector(name, st),
    tick_minutes=STOCK_TICK_MINUTES,
)


def history_times(g: dict, n: int) -> list:
    """가격 기록 n개에 해당하는 시각(초) 목록. 기록이 모자라면 변동 주기 간격으로 거꾸로 채워요."""
    times = list(g.get("tick_times") or [])[-n:]
    step = STOCK_TICK_MINUTES * 60
    while len(times) < n:
        times.insert(0, (times[0] if times else last_change_ts(g) + step) - step)
    return times


# 주식 시세 한눈에 보기: /주식목록
@bot.tree.command(name="주식목록", description="모든 종목의 현재 주가를 봅니다")
async def stock_list(interaction: discord.Interaction):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    save_stock_data(data)
    ts = last_change_ts(g)
    embed = discord.Embed(
        description=f"주식 정보는 <t:{ts}:R> 변동됐어요. <t:{ts}:F>",
        color=STOCK_EMBED_COLOR,
    )
    for i, (name, st) in enumerate(g["stocks"].items(), 1):
        diff = st["price"] - st["prev"]
        sign = "+" if diff > 0 else "-" if diff < 0 else " "
        arrow = "▲" if diff > 0 else "▼" if diff < 0 else "-"
        pct = abs(diff) / st["prev"] * 100 if st["prev"] else 0.0
        dot = "🟢" if diff > 0 else "🔴" if diff < 0 else "⚪"  # 모바일은 diff 색이 안 나와서 이모지로 색을 알려줘요
        embed.add_field(
            name=f"{dot} `{i}` {name}",
            value=(f"```diff\n{sign}  {st['price']:,}\n{sign} {arrow} {abs(diff):,}\n"
                   f"{sign}  {pct:.2f}%\n```"),
            inline=True,
        )
    footer = next_change_short()
    if g.get("last_event"):
        footer += f" · 최근 소식: {g['last_event']}"
    embed.set_footer(text=footer)
    await interaction.response.send_message(embed=embed)


# 최근 소식 보기: /주식소식
NEWS_ICON = {"호재": "📈", "악재": "📉", "업종호재": "🌐", "업종악재": "🌐", "상승세": "↗️", "하락세": "↘️"}


@bot.tree.command(name="주식소식", description="최근 주식 소식(호재/악재/업종/추세)을 봅니다")
@app_commands.describe(count="보고 싶은 소식 개수 (기본 8)")
async def stock_news(interaction: discord.Interaction, count: app_commands.Range[int, 1, 15] = 8):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    news = list(g.get("news") or [])[-count:][::-1]
    if not news:
        await interaction.response.send_message("아직 소식이 없어요. 주가가 몇 번 바뀌고 나면 소식이 올라와요.")
        return
    lines = [f"{NEWS_ICON.get(n.get('kind'), '📰')} <t:{int(n.get('ts', 0))}:R> {n.get('text', '')}" for n in news]
    embed = discord.Embed(title="📰 최근 주식 소식", description="\n".join(lines), color=STOCK_EMBED_COLOR)
    embed.set_footer(text=next_change_short())
    await interaction.response.send_message(embed=embed)


def build_stock_graph_png(stocks: dict, g: dict) -> bytes:
    """모든 종목의 최근 가격 흐름을 어두운 배경의 선 그래프(PNG)로 그려요."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import dates as mdates
    from matplotlib import font_manager
    from matplotlib.ticker import FuncFormatter

    font_prop = None
    if os.path.exists(FONT_FILE):  # 서버에 한글 폰트가 없어도 글자가 깨지지 않게 폰트를 같이 올려 둬요
        font_manager.fontManager.addfont(FONT_FILE)
        font_prop = font_manager.FontProperties(fname=FONT_FILE)
        plt.rcParams["font.family"] = font_prop.get_name()
    plt.rcParams["axes.unicode_minus"] = False

    bg, fg, grid = "#1e1e1e", "#9a9a9a", "#3a3a3a"
    palette = ["#e06c75", "#f0a05c", "#f2cd5d", "#c8957a", "#7fc8a9", "#5fa8d3", "#8fa3a3",
               "#a6d189", "#c79bd8", "#e78fb3", "#74c7ec", "#b4befe", "#fab387", "#94e2d5",
               "#f38ba8", "#cba6f7", "#89dceb", "#f9e2af", "#a6e3a1", "#eba0ac"]
    fig, ax = plt.subplots(figsize=(8.6, 5.2), dpi=110)
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(bg)
    all_prices = []
    for i, (name, st) in enumerate(stocks.items()):
        hist = st["history"]
        times = [datetime.fromtimestamp(t, KST).replace(tzinfo=None) for t in history_times(g, len(hist))]
        ax.plot(times, hist, color=palette[i % len(palette)], linewidth=1.8, label=name,
                marker="o" if len(hist) < 3 else None, markersize=4)
        all_prices.extend(hist)
    if all_prices and max(all_prices) / max(1, min(all_prices)) > 8:
        ax.set_yscale("log")  # 가격 차이가 너무 크면 싼 종목이 일직선이 되니 로그 눈금을 써요
        ax.yaxis.set_minor_formatter(FuncFormatter(
            lambda v, _: f"{v:,.0f}" if f"{int(round(v))}"[:1] in ("2", "5") else ""))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}"))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=4, maxticks=8))
    ax.grid(True, color=grid, linestyle=":", linewidth=0.8)
    ax.tick_params(which="both", colors=fg, labelsize=8, length=0)
    for spine in ax.spines.values():
        spine.set_visible(False)
    legend = ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.1), ncol=min(5, max(1, len(stocks))),
                       frameon=False, fontsize=8, handlelength=1.0)
    for text in legend.get_texts():
        text.set_color(fg)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=bg)
    plt.close(fig)
    return buf.getvalue()


# 주식 그래프: /주식그래프
@bot.tree.command(name="주식그래프", description="모든 종목의 최근 가격 흐름을 그래프로 봅니다")
async def stock_graph(interaction: discord.Interaction):
    g = ensure_guild(load_stock_data(), interaction.guild_id)
    if not g["stocks"]:
        await interaction.response.send_message("종목이 없어요.", ephemeral=True)
        return
    await interaction.response.defer()  # 그래프를 그리는 데 시간이 걸릴 수 있어서 먼저 응답
    try:
        png = await asyncio.to_thread(build_stock_graph_png, g["stocks"], g)
    except Exception as e:
        print(f"주식 그래프 생성 실패: {type(e).__name__}: {e}")
        await interaction.followup.send("그래프를 만들지 못했어요. 잠시 후 다시 시도해주세요.")
        return
    await interaction.followup.send(
        f"<t:{int(time.time())}:F> 기준 주식 그래프에요.",
        file=discord.File(io.BytesIO(png), filename="stock_graph.png"),
    )


# 한 종목 자세히: /주가 종목
@bot.tree.command(name="주가", description="한 종목의 가격 흐름을 자세히 봅니다")
@app_commands.describe(stock="종목 이름")
@app_commands.autocomplete(stock=stock_autocomplete)
async def stock_detail(interaction: discord.Interaction, stock: str):
    g = ensure_guild(load_stock_data(), interaction.guild_id)
    st = g["stocks"].get(stock)
    if st is None:
        await interaction.response.send_message(f"'{stock}' 종목이 없어요.", ephemeral=True)
        return
    hist = st["history"]
    embed = discord.Embed(title=stock, color=discord.Color.blue())
    embed.add_field(name="현재가", value=fmt_won(st["price"]), inline=True)
    embed.add_field(name="직전 대비", value=change_text(st), inline=True)
    embed.add_field(name="최근 최고/최저", value=f"{fmt_won(max(hist))} / {fmt_won(min(hist))}", inline=False)
    embed.add_field(name=f"최근 {len(hist)}번 흐름", value=sparkline(hist), inline=False)
    await interaction.response.send_message(embed=embed)


# 사기: /매수 종목 [수량]
@bot.tree.command(name="매수", description="주식을 삽니다 (수량을 비우면 살 수 있는 만큼 전부)")
@app_commands.describe(stock="종목 이름", quantity="살 수량 (비우면 최대)")
@app_commands.autocomplete(stock=stock_autocomplete)
async def stock_buy(
    interaction: discord.Interaction,
    stock: str,
    quantity: app_commands.Range[int, 1, 10_000_000] = None,
):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    ok, msg = do_buy(g, interaction.user.id, stock, quantity)
    if ok:
        save_stock_data(data)
    await interaction.response.send_message(msg, ephemeral=not ok)


# 팔기: /매도 종목 [수량]
@bot.tree.command(name="매도", description="주식을 팝니다 (수량을 비우면 전부)")
@app_commands.describe(stock="종목 이름", quantity="팔 수량 (비우면 전부)")
@app_commands.autocomplete(stock=stock_autocomplete)
async def stock_sell(
    interaction: discord.Interaction,
    stock: str,
    quantity: app_commands.Range[int, 1, 10_000_000] = None,
):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    ok, msg = do_sell(g, interaction.user.id, stock, quantity)
    if ok:
        save_stock_data(data)
    await interaction.response.send_message(msg, ephemeral=not ok)


def asset_summary(g: dict, user_id) -> dict:
    """한 사람의 자산(현금, 주식 평가액, 총 자산, 수익률, 순위, 보유 종목)을 계산해요."""
    p = g["players"][str(user_id)]
    total = total_assets(g, p)
    ranking = sorted((total_assets(g, q) for q in g["players"].values()), reverse=True)
    holdings = []
    for name, h in p["holdings"].items():
        st = g["stocks"].get(name)
        if st is None:
            continue
        value = h["qty"] * st["price"]
        holdings.append({
            "name": name, "qty": h["qty"], "avg": h["avg"], "price": st["price"],
            "value": value,
            "pct": (st["price"] - h["avg"]) / h["avg"] * 100 if h["avg"] else 0,
            "share": value / total * 100 if total else 0,  # 총 자산에서 차지하는 비중
        })
    profit = total - START_CASH
    return {
        "cash": p["cash"], "stock_value": total - p["cash"], "total": total,
        "profit": profit, "pct": profit / START_CASH * 100,
        "rank": ranking.index(total) + 1, "count": len(ranking), "holdings": holdings,
    }


async def send_assets(interaction: discord.Interaction, member: discord.abc.User):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    if member.id == interaction.user.id:
        ensure_player(g, member.id)  # 처음이면 시작 자금과 함께 계정을 만들어요
        save_stock_data(data)
    elif str(member.id) not in g["players"]:
        await interaction.response.send_message(
            f"{member.display_name}님은 아직 주식 게임에 참여하지 않았어요.", ephemeral=True
        )
        return
    a = asset_summary(g, member.id)
    sign = "+" if a["profit"] >= 0 else "-"
    embed = discord.Embed(title=f"{member.display_name}님의 자산", color=discord.Color.green())
    embed.add_field(name="총 자산", value=fmt_won(a["total"]), inline=True)
    embed.add_field(name="현금", value=fmt_won(a["cash"]), inline=True)
    embed.add_field(name="주식 평가액", value=fmt_won(a["stock_value"]), inline=True)
    embed.add_field(
        name="처음 대비",
        value=f"{sign}{fmt_won(abs(a['profit']))} ({sign}{abs(a['pct']):.2f}%)",
        inline=True,
    )
    embed.add_field(name="순위", value=f"{a['rank']}위 / {a['count']}명", inline=True)
    if a["holdings"]:
        for h in a["holdings"]:
            psign = "+" if h["pct"] >= 0 else "-"
            embed.add_field(
                name=h["name"],
                value=(
                    f"{h['qty']:,}주 (자산의 {h['share']:.1f}%)\n평균 {fmt_won(h['avg'])}\n"
                    f"현재 {fmt_won(h['price'])} ({psign}{abs(h['pct']):.2f}%)"
                ),
                inline=True,
            )
    else:
        embed.description = "아직 가진 주식이 없어요. `/매수`로 시작해보세요."
    await interaction.response.send_message(embed=embed)


# 내 자산: /내주식  또는  /자산  (다른 사람을 고르면 그 사람의 자산을 봐요)
@bot.tree.command(name="내주식", description="내 현금과 보유 주식, 수익률, 순위를 봅니다")
@app_commands.describe(member="볼 사람 (비우면 나)")
async def my_stocks(interaction: discord.Interaction, member: discord.Member = None):
    await send_assets(interaction, member or interaction.user)


@bot.tree.command(name="자산", description="내 현금과 보유 주식, 수익률, 순위를 봅니다")
@app_commands.describe(member="볼 사람 (비우면 나)")
async def my_assets(interaction: discord.Interaction, member: discord.Member = None):
    await send_assets(interaction, member or interaction.user)


# 순위: /주식순위
@bot.tree.command(name="주식순위", description="총 자산 순위를 봅니다")
async def stock_rank(interaction: discord.Interaction):
    g = ensure_guild(load_stock_data(), interaction.guild_id)
    ranking = sorted(
        ((uid, total_assets(g, p)) for uid, p in g["players"].items()),
        key=lambda x: x[1],
        reverse=True,
    )[:10]
    if not ranking:
        await interaction.response.send_message("아직 참여한 사람이 없어요. `/내주식`으로 시작해보세요.")
        return
    lines = [f"{i}위 <@{uid}> {fmt_won(total)}" for i, (uid, total) in enumerate(ranking, 1)]
    embed = discord.Embed(title="주식 순위 (총 자산)", description="\n".join(lines), color=discord.Color.gold())
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


# 하루 한 번 지원금: /주식지원금
@bot.tree.command(name="주식지원금", description="하루에 한 번 지원금을 받습니다")
async def stock_bonus(interaction: discord.Interaction):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    ok, msg = do_bonus(g, interaction.user.id)
    if ok:
        save_stock_data(data)
    await interaction.response.send_message(msg, ephemeral=not ok)


# 관리자: 돈 주기 /돈주기 @멤버 금액
@bot.tree.command(name="돈주기", description="멤버에게 돈을 줍니다 (관리자)")
@app_commands.describe(member="돈을 줄 멤버", amount="줄 금액")
@app_commands.default_permissions(administrator=True)
async def give_money(
    interaction: discord.Interaction,
    member: discord.Member,
    amount: int,
):
    if member.bot:
        await interaction.response.send_message("봇에게는 줄 수 없어요.", ephemeral=True)
        return
    if amount < 1:
        await interaction.response.send_message("금액은 1원 이상이어야 해요.", ephemeral=True)
        return
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    cash = do_give_money(g, member.id, amount, by=interaction.user.id)
    save_stock_data(data)
    await interaction.response.send_message(
        f"{member.mention}님에게 {fmt_won(amount)}을 줬어요. 보유 현금: {fmt_won(cash)}"
    )


# 관리자: 돈 빼기 /돈빼기 @멤버 금액  (가진 돈보다 많으면 있는 만큼만 빼요)
@bot.tree.command(name="돈빼기", description="멤버의 돈을 뺍니다 (관리자)")
@app_commands.describe(member="돈을 뺄 멤버", amount="뺄 금액")
@app_commands.default_permissions(administrator=True)
async def take_money(
    interaction: discord.Interaction,
    member: discord.Member,
    amount: int,
):
    if member.bot:
        await interaction.response.send_message("봇에게는 돈이 없어요.", ephemeral=True)
        return
    if amount < 1:
        await interaction.response.send_message("금액은 1원 이상이어야 해요.", ephemeral=True)
        return
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    taken, cash = do_take_money(g, member.id, amount, by=interaction.user.id)
    save_stock_data(data)
    if taken < amount:
        msg = f"{member.mention}님의 돈이 {fmt_won(amount)}밖에 없어서 {fmt_won(taken)}만 뺐어요."
    else:
        msg = f"{member.mention}님의 돈을 {fmt_won(taken)} 빼앗어요."
    await interaction.response.send_message(f"{msg} 남은 현금: {fmt_won(cash)}")


# 관리자: 돈 바꾸기(정확히 설정) /돈설정 @멤버 금액
@bot.tree.command(name="돈설정", description="멤버의 현금을 정확한 금액으로 바꿉니다 (관리자)")
@app_commands.describe(member="설정할 멤버", amount="바꿀 현금 금액")
@app_commands.default_permissions(administrator=True)
async def set_money(
    interaction: discord.Interaction,
    member: discord.Member,
    amount: int,
):
    if member.bot:
        await interaction.response.send_message("봇에게는 돈이 없어요.", ephemeral=True)
        return
    if amount < 0:
        await interaction.response.send_message("금액은 0원 이상이어야 해요.", ephemeral=True)
        return
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    p = ensure_player(g, member.id)
    old_cash = p["cash"]
    p["cash"] = amount
    db.add_event(g, member.id, "admin_set", amount=amount - old_cash, cash_after=amount,
                 counterparty_id=interaction.user.id)
    save_stock_data(data)
    await interaction.response.send_message(
        f"{member.mention}님의 현금을 {fmt_won(amount)}으로 바꿨어요."
    )


# 유저끼리 송금: /송금 @멤버 금액
@bot.tree.command(name="송금", description="다른 사람에게 내 현금을 보냅니다")
@app_commands.describe(member="보낼 멤버", amount="보낼 금액")
async def transfer(
    interaction: discord.Interaction,
    member: discord.Member,
    amount: int,
):
    if member.bot:
        await interaction.response.send_message("봇에게는 보낼 수 없어요.", ephemeral=True)
        return
    if amount < 1:
        await interaction.response.send_message("금액은 1원 이상이어야 해요.", ephemeral=True)
        return
    if member.id == interaction.user.id:
        await interaction.response.send_message("자기 자신에게는 보낼 수 없어요.", ephemeral=True)
        return
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    ok, result = do_transfer(g, interaction.user.id, member.id, amount)
    if not ok:
        await interaction.response.send_message(result, ephemeral=True)
        return
    sender_cash, receiver_cash = result
    save_stock_data(data)
    await interaction.response.send_message(
        f"{interaction.user.mention}님 -> {member.mention}님께 {fmt_won(amount)}을 보냈어요.\n"
        f"보낸 사람 현금: {fmt_won(sender_cash)} / 받은 사람 현금: {fmt_won(receiver_cash)}"
    )


# 관리자: 종목 추가 /종목추가 이름 가격 [변동폭]
@bot.tree.command(name="종목추가", description="새 종목을 만듭니다 (관리자)")
@app_commands.describe(name="종목 이름", price="시작 가격", volatility="변동폭 % (클수록 크게 출렁임, 기본 2)")
@app_commands.default_permissions(administrator=True)
async def stock_add(
    interaction: discord.Interaction,
    name: app_commands.Range[str, 1, 20],
    price: app_commands.Range[int, 100, 10_000_000],
    volatility: app_commands.Range[float, 0.5, 10.0] = 2.0,
):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    name = name.strip()
    if name in g["stocks"]:
        await interaction.response.send_message("이미 있는 종목이에요.", ephemeral=True)
        return
    if len(g["stocks"]) >= MAX_STOCKS:
        await interaction.response.send_message(f"종목은 최대 {MAX_STOCKS}개까지 만들 수 있어요.", ephemeral=True)
        return
    g["stocks"][name] = new_stock(price, volatility / 100)
    save_stock_data(data)
    await interaction.response.send_message(f"**{name}** 종목을 {fmt_won(price)}에 상장했어요. (변동폭 {volatility:g}%)")


# 관리자: 종목 삭제 /종목삭제 이름  (가진 사람은 현재가로 자동 정산)
@bot.tree.command(name="종목삭제", description="종목을 상장폐지합니다. 가진 사람은 현재가로 정산돼요 (관리자)")
@app_commands.describe(stock="삭제할 종목")
@app_commands.autocomplete(stock=stock_autocomplete)
@app_commands.default_permissions(administrator=True)
async def stock_remove(interaction: discord.Interaction, stock: str):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    st = g["stocks"].get(stock)
    if st is None:
        await interaction.response.send_message(f"'{stock}' 종목이 없어요.", ephemeral=True)
        return
    holders = 0
    for uid, p in g["players"].items():
        h = p["holdings"].pop(stock, None)
        if h:
            p["cash"] += h["qty"] * st["price"]
            holders += 1
            db.add_event(g, uid, "delist_settle", stock_name=stock, qty=h["qty"], price=st["price"],
                         amount=h["qty"] * st["price"], cash_after=p["cash"],
                         counterparty_id=interaction.user.id)
    del g["stocks"][stock]
    save_stock_data(data)
    await interaction.response.send_message(f"**{stock}** 종목을 상장폐지했어요. 보유자 {holders}명은 현재가로 정산했어요.")


# 관리자: 업종 지정 /업종설정 종목 업종  (같은 업종끼리 같이 움직이고 업종 소식도 같이 받아요)
AUTO_SECTOR = "자동"


async def sector_autocomplete(interaction: discord.Interaction, current: str):
    names = [AUTO_SECTOR] + [label for label, _ in SECTOR_KEYWORDS] + [NO_SECTOR]
    return [app_commands.Choice(name=n, value=n) for n in names if current in n][:25]


@bot.tree.command(name="업종설정", description="종목의 업종을 직접 정합니다 (관리자)")
@app_commands.describe(stock="업종을 정할 종목", sector="업종 이름 (목록에서 고르거나 직접 입력 / 자동 = 이름으로 다시 판단 / 기타 = 업종 연동 없음)")
@app_commands.autocomplete(stock=stock_autocomplete, sector=sector_autocomplete)
@app_commands.default_permissions(administrator=True)
async def stock_set_sector(interaction: discord.Interaction, stock: str, sector: app_commands.Range[str, 1, 12]):
    data = load_stock_data()
    g = ensure_guild(data, interaction.guild_id)
    st = g["stocks"].get(stock)
    if st is None:
        await interaction.response.send_message(f"'{stock}' 종목이 없어요.", ephemeral=True)
        return
    sector = sector.strip()
    if not sector:
        await interaction.response.send_message("업종 이름을 입력해주세요.", ephemeral=True)
        return
    if sector == AUTO_SECTOR:
        st.pop("sector", None)  # 이름 글자로 다시 판단
    else:
        st["sector"] = sector
    now_sector = stock_sector(stock, st)
    save_stock_data(data)
    same = [n for n, x in g["stocks"].items() if n != stock and stock_sector(n, x) == now_sector] \
        if now_sector != NO_SECTOR else []
    note = (f"같은 업종: {', '.join(same)}" if same else
            "같은 업종 종목이 없어서 업종 소식은 아직 안 나와요." if now_sector != NO_SECTOR
            else "업종 연동 없이 혼자 움직여요.")
    await interaction.response.send_message(f"**{stock}** 의 업종을 **{now_sector}** (으)로 정했어요. {note}")


# 관리자: 전부 초기화 /주식초기화 확인:초기화
@bot.tree.command(name="주식초기화", description="이 서버의 주식 게임을 처음 상태로 되돌립니다 (관리자)")
@app_commands.describe(confirm="정말 초기화하려면 '초기화'라고 입력")
@app_commands.default_permissions(administrator=True)
async def stock_reset(interaction: discord.Interaction, confirm: str):
    if confirm.strip() != "초기화":
        await interaction.response.send_message("확인 칸에 `초기화`라고 입력해야 해요. 아무것도 바뀌지 않았어요.", ephemeral=True)
        return
    data = load_stock_data()
    data.setdefault("guilds", {}).pop(str(interaction.guild_id), None)
    g = ensure_guild(data, interaction.guild_id)
    db.add_event(g, interaction.user.id, "reset", note="주식 게임 초기화")
    save_stock_data(data)
    await interaction.response.send_message("주식 게임을 처음 상태로 되돌렸어요. 모두의 돈과 주식이 초기화됐어요.")


# 관리자: 데이터 백업 /백업  (이 서버의 주식 게임/설정을 JSON 파일로 받아요)
@bot.tree.command(name="백업", description="이 서버의 데이터를 JSON 파일로 백업합니다 (관리자)")
@app_commands.default_permissions(administrator=True)
async def backup_cmd(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("서버 안에서만 쓸 수 있어요.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("관리자만 쓸 수 있어요.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        await store.flush()  # 아직 DB에 못 보낸 변경분이 있으면 먼저 저장해요
    except Exception as e:
        print(f"백업 전 저장 중 오류: {type(e).__name__}: {e}")
    bundle = store.export_guild(interaction.guild_id)
    g = bundle["stock_data"]["guilds"].get(str(interaction.guild_id), {})
    raw = json.dumps(bundle, ensure_ascii=False, indent=1).encode("utf-8")
    name = f"backup_{interaction.guild_id}_{datetime.now(KST):%Y%m%d_%H%M%S}.json"
    if store.local:
        db_state = "로컬 파일 모드(Supabase 미연결)"
    else:
        db_state = "저장 완료" if store.is_synced() else "일부 저장 대기 중(자동으로 다시 시도해요)"
    try:
        await interaction.followup.send(
            f"백업 파일이에요. 종목 {len(g.get('stocks', {}))}개, 유저 {len(g.get('players', {}))}명.\n"
            f"DB 상태: {db_state}\n거래 기록(trade_log)은 DB에 따로 쌓여 있어서 이 파일에는 들어 있지 않아요.",
            file=discord.File(io.BytesIO(raw), filename=name),
            ephemeral=True,
        )
    except discord.HTTPException as e:
        print(f"백업 파일 전송 실패: {e}")
        await interaction.followup.send("백업 파일을 보내지 못했어요. (파일이 너무 클 수 있어요)", ephemeral=True)


# 없는 !명령어(예: !ㅈㅅ)를 쳐도 오류 로그가 뜨지 않게 무시
@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    raise error


# 일반 메시지 반응
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        await handle_warning_message(message)  # 하루봇의 경고 로그를 감지
        return
    if message.guild and message.attachments and message.id not in PENDING_MEDIA:
        PENDING_MEDIA[message.id] = asyncio.create_task(cache_message_images(message))
    if message.content == "안녕":
        await message.channel.send(f"안녕하세요, {message.author.mention}님!")
    await bot.process_commands(message)


# 접두사 명령어: !핑
@bot.command(name="핑")
async def ping_prefix(ctx: commands.Context):
    await ctx.send(f"핑 : {round(bot.latency * 1000)}ms")


# 슬래시 명령어: /핑
@bot.tree.command(name="핑", description="봇의 응답 속도를 확인합니다")
async def ping_slash(interaction: discord.Interaction):
    await interaction.response.send_message(f"핑 : {round(bot.latency * 1000)}ms")


# 슬래시 명령어: /따라해 <내용>
@bot.tree.command(name="따라해", description="입력한 말을 따라합니다")
@app_commands.describe(text="따라할 내용")
async def echo(interaction: discord.Interaction, text: str):
    await interaction.response.send_message(text)


# 새 멤버 환영
@bot.event
async def on_member_join(member: discord.Member):
    if AUTO_ROLE:
        role = discord.utils.get(member.guild.roles, name=AUTO_ROLE)
        if role:
            try:
                await member.add_roles(role)
            except discord.Forbidden:
                pass
    channel = member.guild.system_channel
    if channel:
        await channel.send(f"{member.mention}님, 서버에 오신 것을 환영합니다!")


# ===== 개발자 모드 =====
# Render 환경변수 DEV_PASSWORD 에 비밀번호를 설정하세요.
# /개발자로그인 으로 비밀번호를 맞추면 개발자 패널(숨겨진 기능)이 열립니다.
DEV_PASSWORD = os.getenv("DEV_PASSWORD", "")
DEV_USERS: set[int] = set()  # 로그인한 개발자(user id). 봇 재시작 시 초기화.
BOT_STARTED_AT = time.time()


def is_dev(user_id: int) -> bool:
    return user_id in DEV_USERS


def dev_required_message() -> str:
    return "🔒 개발자 모드가 필요해요. `/개발자로그인`으로 비밀번호를 입력하세요."


def format_uptime(seconds: float) -> str:
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = []
    if d:
        parts.append(f"{d}일")
    if h:
        parts.append(f"{h}시간")
    if m:
        parts.append(f"{m}분")
    parts.append(f"{s}초")
    return " ".join(parts)


def build_dev_panel_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🛠️ 개발자 패널",
        description="숨겨진 개발자 기능입니다. 아래 버튼으로 실행하세요.",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="📊 봇 상태", value="서버 수, 지연시간, 업타임 확인", inline=False)
    embed.add_field(name="📋 서버 목록", value="봇이 들어가 있는 서버 목록 확인", inline=False)
    embed.add_field(name="🔄 명령어 동기화", value="슬래시 명령어를 다시 동기화", inline=False)
    embed.add_field(name="📢 채널 메시지 보내기", value="지정한 채널에 봇으로 메시지 전송", inline=False)
    embed.add_field(name="💰 현금 설정", value="특정 유저의 현금을 설정 (서버/유저 ID 필요)", inline=False)
    embed.add_field(name="🚲 부품 시세", value="자전거 부품 가격 수정 (이 서버)", inline=False)
    embed.add_field(name="🚪 로그아웃", value="개발자 모드 해제", inline=False)
    embed.set_footer(text="이 패널은 본인에게만 보입니다. 비밀번호를 아는 사람은 누구나 로그인할 수 있어요.")
    return embed


class DevSendMessageModal(discord.ui.Modal, title="채널 메시지 보내기"):
    channel_id = discord.ui.TextInput(
        label="채널 ID",
        placeholder="메시지를 보낼 채널 ID",
        required=True,
        max_length=30,
    )
    content = discord.ui.TextInput(
        label="메시지 내용",
        style=discord.TextStyle.paragraph,
        placeholder="보낼 메시지",
        required=True,
        max_length=2000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not is_dev(interaction.user.id):
            await interaction.response.send_message(dev_required_message(), ephemeral=True)
            return
        raw = str(self.channel_id.value).strip()
        if not raw.isdigit():
            await interaction.response.send_message("채널 ID는 숫자여야 해요.", ephemeral=True)
            return
        channel = bot.get_channel(int(raw))
        if channel is None:
            try:
                channel = await bot.fetch_channel(int(raw))
            except Exception:
                channel = None
        if channel is None or not hasattr(channel, "send"):
            await interaction.response.send_message("채널을 찾을 수 없거나 메시지를 보낼 수 없는 채널이에요.", ephemeral=True)
            return
        try:
            await channel.send(str(self.content.value))
        except discord.Forbidden:
            await interaction.response.send_message("권한이 없어서 메시지를 못 보냈어요.", ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.response.send_message(f"메시지 전송 실패: {e}", ephemeral=True)
            return
        await interaction.response.send_message(f"✅ <#{channel.id}> 채널에 메시지를 보냈어요.", ephemeral=True)


class DevSetCashModal(discord.ui.Modal, title="현금 설정 (개발자)"):
    guild_id = discord.ui.TextInput(
        label="서버 ID",
        placeholder="대상 서버 ID",
        required=True,
        max_length=30,
    )
    user_id = discord.ui.TextInput(
        label="유저 ID",
        placeholder="대상 유저 ID",
        required=True,
        max_length=30,
    )
    amount = discord.ui.TextInput(
        label="설정할 현금 금액",
        placeholder="예: 1000000",
        required=True,
        max_length=20,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not is_dev(interaction.user.id):
            await interaction.response.send_message(dev_required_message(), ephemeral=True)
            return
        gid_raw = str(self.guild_id.value).strip()
        uid_raw = str(self.user_id.value).strip()
        amount_raw = str(self.amount.value).strip().replace(",", "")
        if not gid_raw.isdigit() or not uid_raw.isdigit():
            await interaction.response.send_message("서버 ID와 유저 ID는 숫자여야 해요.", ephemeral=True)
            return
        try:
            amount_val = int(amount_raw)
        except ValueError:
            await interaction.response.send_message("금액은 정수여야 해요.", ephemeral=True)
            return
        if amount_val < 0:
            await interaction.response.send_message("금액은 0 이상이어야 해요.", ephemeral=True)
            return
        data = load_stock_data()
        g = ensure_guild(data, int(gid_raw))
        p = ensure_player(g, int(uid_raw))
        old_cash = p["cash"]
        p["cash"] = amount_val
        db.add_event(g, int(uid_raw), "dev_set_cash", amount=amount_val - old_cash,
                     cash_after=amount_val, counterparty_id=interaction.user.id)
        save_stock_data(data)
        await interaction.response.send_message(
            f"✅ 서버 `{gid_raw}` / 유저 <@{uid_raw}> (`{uid_raw}`)의 현금을 {fmt_won(amount_val)}으로 설정했어요.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class DevLoginModal(discord.ui.Modal, title="개발자 로그인"):
    password = discord.ui.TextInput(
        label="비밀번호",
        placeholder="개발자 비밀번호를 입력하세요",
        required=True,
        max_length=100,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not DEV_PASSWORD:
            await interaction.response.send_message(
                "❌ 개발자 비밀번호가 설정되지 않았어요. Render 환경변수 `DEV_PASSWORD`를 설정한 뒤 다시 시도하세요.",
                ephemeral=True,
            )
            return
        if str(self.password.value).strip() != DEV_PASSWORD:
            await interaction.response.send_message("❌ 비밀번호가 틀렸어요.", ephemeral=True)
            return
        DEV_USERS.add(interaction.user.id)
        await interaction.response.send_message(
            "✅ 개발자 모드가 활성화됐어요. 아래 패널에서 숨겨진 기능을 사용할 수 있어요.",
            embed=build_dev_panel_embed(),
            view=DevPanelView(),
            ephemeral=True,
        )


class DevPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=600)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not is_dev(interaction.user.id):
            await interaction.response.send_message(dev_required_message(), ephemeral=True)
            return False
        return True

    @discord.ui.button(label="봇 상태", style=discord.ButtonStyle.secondary, emoji="📊")
    async def status_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        uptime = format_uptime(time.time() - BOT_STARTED_AT)
        latency = round(bot.latency * 1000)
        guilds = len(bot.guilds)
        users = sum((g.member_count or 0) for g in bot.guilds)
        embed = discord.Embed(title="📊 봇 상태", color=discord.Color.green())
        embed.add_field(name="상태", value="온라인" if bot.is_ready() else "연결 중", inline=True)
        embed.add_field(name="지연시간", value=f"{latency}ms", inline=True)
        embed.add_field(name="업타임", value=uptime, inline=True)
        embed.add_field(name="서버 수", value=str(guilds), inline=True)
        embed.add_field(name="서버 멤버 합계", value=str(users), inline=True)
        embed.add_field(name="개발자 로그인 수", value=str(len(DEV_USERS)), inline=True)
        embed.add_field(name="Python", value=platform.python_version(), inline=True)
        embed.add_field(name="discord.py", value=discord.__version__, inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="서버 목록", style=discord.ButtonStyle.secondary, emoji="📋")
    async def guilds_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not bot.guilds:
            await interaction.response.send_message("참여 중인 서버가 없어요.", ephemeral=True)
            return
        lines = []
        for g in bot.guilds[:30]:
            lines.append(f"- {g.name} (`{g.id}`) / 멤버 {g.member_count or '?'}명")
        text = "\n".join(lines)
        if len(bot.guilds) > 30:
            text += f"\n... 외 {len(bot.guilds) - 30}개"
        embed = discord.Embed(title="📋 서버 목록", description=text[:3900], color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="명령어 동기화", style=discord.ButtonStyle.primary, emoji="🔄")
    async def sync_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            synced = await asyncio.wait_for(bot.tree.sync(), timeout=60)
            await interaction.followup.send(f"✅ 슬래시 명령어 {len(synced)}개 동기화 완료.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ 동기화 실패: {e}", ephemeral=True)

    @discord.ui.button(label="채널 메시지 보내기", style=discord.ButtonStyle.secondary, emoji="📢")
    async def send_msg_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(DevSendMessageModal())

    @discord.ui.button(label="현금 설정", style=discord.ButtonStyle.secondary, emoji="💰")
    async def set_cash_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(DevSetCashModal())

    @discord.ui.button(label="부품 시세", style=discord.ButtonStyle.secondary, emoji="🚲")
    async def bike_price_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await bike_discord.open_price_panel(interaction)

    @discord.ui.button(label="로그아웃", style=discord.ButtonStyle.danger, emoji="🚪")
    async def logout_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        DEV_USERS.discard(interaction.user.id)
        await interaction.response.send_message("✅ 개발자 모드를 로그아웃했어요.", ephemeral=True)


@bot.tree.command(name="개발자로그인", description="개발자 비밀번호를 입력해 개발자 모드를 엽니다")
async def dev_login(interaction: discord.Interaction):
    if not DEV_PASSWORD:
        await interaction.response.send_message(
            "❌ 개발자 비밀번호가 설정되지 않았어요. Render 환경변수 `DEV_PASSWORD`를 설정한 뒤 다시 시도하세요.",
            ephemeral=True,
        )
        return
    await interaction.response.send_modal(DevLoginModal())


@bot.tree.command(name="개발자패널", description="개발자 패널을 엽니다 (로그인 필요)")
async def dev_panel(interaction: discord.Interaction):
    if not is_dev(interaction.user.id):
        await interaction.response.send_message(dev_required_message(), ephemeral=True)
        return
    await interaction.response.send_message(
        embed=build_dev_panel_embed(),
        view=DevPanelView(),
        ephemeral=True,
    )


@bot.tree.command(name="개발자로그아웃", description="개발자 모드를 해제합니다")
async def dev_logout(interaction: discord.Interaction):
    if not is_dev(interaction.user.id):
        await interaction.response.send_message("개발자 모드로 로그인되어 있지 않아요.", ephemeral=True)
        return
    DEV_USERS.discard(interaction.user.id)
    await interaction.response.send_message("✅ 개발자 모드를 로그아웃했어요.", ephemeral=True)


# ===== 픽시 자전거 =====
bike_discord.setup(bot, load_stock_data, save_stock_data, ensure_guild, ensure_player, is_dev)


if __name__ == "__main__":
    Thread(target=bike.prefetch, daemon=True).start()  # 부품 사진을 미리 받아 둬요
    try:
        try:
            bot.run(TOKEN)
        finally:
            store.flush_sync()  # 어떤 이유로 끝나든 남은 변경분을 마지막으로 저장
    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            "오류: Discord Developer Portal에서 Privileged Gateway Intents를 켜야 해요.\n"
            "https://discord.com/developers/applications -> 봇 선택 -> Bot -> Privileged Gateway Intents\n"
            "필요한 항목: MESSAGE CONTENT INTENT, SERVER MEMBERS INTENT"
        )
    except discord.LoginFailure:
        raise SystemExit(
            "오류: DISCORD_TOKEN이 잘못됐어요. Render 환경변수의 토큰이 맞는지, "
            "Discord Developer Portal에서 토큰을 재발급했다면 새 토큰으로 바꿨는지 확인하세요."
        )
    except discord.HTTPException as e:
        if e.status != 429:
            raise
        # Discord(Cloudflare)가 이 서버 IP 를 잠시 막은 상태예요. 바로 종료하면 Render 가 곧바로
        # 다시 켜서 차단이 길어지므로, 한참 기다렸다가 종료해요. (웹 서버는 그동안 계속 응답해요)
        wait = random.randint(900, 1500)
        print(f"Discord 429 (요청 과다): {wait // 60}분 기다린 뒤 다시 시작해요.", flush=True)
        time.sleep(wait)
        raise SystemExit(1)
