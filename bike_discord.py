"""픽시 자전거 디스코드 명령어와 화면(선택창·버튼)."""
import asyncio
import io

import discord
from discord import app_commands
from PIL import Image

import bike
import db

COLOR = discord.Color.from_rgb(128, 132, 142)
_ctx = {}  # load, save, ensure_guild, ensure_player, is_dev (bot.py 가 넣어 줘요)


def _load(guild_id, user_id=None):
    data = _ctx["load"]()
    g = _ctx["ensure_guild"](data, guild_id)
    p = _ctx["ensure_player"](g, user_id) if user_id is not None else None
    return data, g, p


def _won(n) -> str:
    return f"{int(n):,}원"


async def _image(config: dict):
    """부품이 하나라도 있으면 (파일, True)."""
    if not config:
        return None
    png = await asyncio.to_thread(bike.render, dict(config))
    return discord.File(io.BytesIO(png), filename="bike.png")


def _build_lines(g, config: dict, p=None) -> str:
    lines = []
    owned = [i["part"] for i in bike.garage(p)["items"]] if p is not None else []
    for slot in bike.SLOTS:
        pid = config.get(slot)
        if not pid:
            lines.append(f"**{bike.SLOT_NAMES[slot]}**: 없음")
            continue
        mark = "" if p is None or pid in owned else " (미보유)"
        lines.append(f"**{bike.SLOT_NAMES[slot]}**: {bike.PARTS[pid]['name']} · {_won(bike.price_of(g, pid))}{mark}")
    return "\n".join(lines)


class OwnerView(discord.ui.View):
    def __init__(self, owner_id: int, timeout=600):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("본인만 조작할 수 있어요.", ephemeral=True)
            return False
        return True


class PickSelect(discord.ui.Select):
    def __init__(self, key, placeholder, options, row):
        super().__init__(placeholder=placeholder, options=options, row=row)
        self.key = key

    async def callback(self, interaction: discord.Interaction):
        await self.view.picked(interaction, self.key, self.values[0])


def _part_options(g, kind, selected, owned_counts):
    opts = []
    for pid, part in bike.parts_of(kind):
        have = owned_counts.get(pid)
        desc = _won(bike.price_of(g, pid)) + (f" · 보유 {have}개" if have else "")
        opts.append(discord.SelectOption(label=part["name"], value=pid, description=desc, default=pid == selected))
    return opts


def _owned_counts(p):
    counts = {}
    for it in bike.garage(p)["items"]:
        counts[it["part"]] = counts.get(it["part"], 0) + 1
    return counts


class ImageView(OwnerView):
    """화면을 다시 그리는 공통 처리: 그림이 늦게 나와도 3초 제한에 걸리지 않게 먼저 defer."""

    async def redraw(self, interaction: discord.Interaction, note: str = ""):
        if not interaction.response.is_done():
            await interaction.response.defer()
        embed, file = await self.compose(interaction, note)
        await interaction.edit_original_response(embed=embed, view=self, attachments=[file] if file else [])

    async def send(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed, file = await self.compose(interaction, "")
        kwargs = {"file": file} if file else {}
        await interaction.followup.send(embed=embed, view=self, ephemeral=True, **kwargs)


class Workshop(ImageView):
    """/자전거: 프레임·휠·핸들바를 골라 보며 커스터마이즈."""

    def __init__(self, interaction):
        super().__init__(interaction.user.id)
        _, _, p = _load(interaction.guild_id, interaction.user.id)
        self.config = bike.equipped_parts(p)

    async def compose(self, interaction, note):
        _, g, p = _load(interaction.guild_id, interaction.user.id)
        self.clear_items()
        counts = _owned_counts(p)
        for row, slot in enumerate(bike.SLOTS):
            kind = bike.SLOT_KIND[slot]
            self.add_item(PickSelect(slot, f"{bike.SLOT_NAMES[slot]} 고르기",
                                     _part_options(g, kind, self.config.get(slot), counts), row))
        equip = discord.ui.Button(label="이 구성 장착", style=discord.ButtonStyle.success, row=4)
        equip.callback = self.equip
        self.add_item(equip)
        speed = discord.ui.Button(label="속도 계산", style=discord.ButtonStyle.secondary, row=4,
                                  disabled=len(self.config) < 4)
        speed.callback = self.speed
        self.add_item(speed)
        total = sum(bike.price_of(g, pid) for pid in self.config.values())
        desc = _build_lines(g, self.config, p) + f"\n\n구성 시세 합계 **{_won(total)}** · 보유 현금 {_won(p['cash'])}"
        if note:
            desc += f"\n\n{note}"
        embed = discord.Embed(title="🚲 픽시 커스텀", description=desc, color=COLOR)
        file = await _image(self.config)
        if file:
            embed.set_image(url="attachment://bike.png")
        embed.set_footer(text="아래에서 부품을 골라 보세요. 구매는 /프레임매입 /휠매입 /핸들바매입")
        return embed, file

    async def picked(self, interaction, slot, pid):
        self.config[slot] = pid
        await self.redraw(interaction)

    async def equip(self, interaction):
        data, _, p = _load(interaction.guild_id, interaction.user.id)
        ok, msg = bike.equip_config(p, self.config)
        if ok:
            _ctx["save"](data)
        await self.redraw(interaction, ("✅ " if ok else "❌ ") + msg)

    async def speed(self, interaction):
        await interaction.response.send_message(embed=_speed_embed(self.config), ephemeral=True)


class Shop(ImageView):
    """/프레임매입, /휠매입, /핸들바매입."""

    def __init__(self, interaction, kind):
        super().__init__(interaction.user.id)
        self.kind = kind
        self.pid = None

    async def compose(self, interaction, note):
        _, g, p = _load(interaction.guild_id, interaction.user.id)
        self.clear_items()
        self.add_item(PickSelect("part", f"{bike.KINDS[self.kind]} 고르기",
                                 _part_options(g, self.kind, self.pid, _owned_counts(p)), 0))
        price = bike.price_of(g, self.pid) if self.pid else 0
        button = discord.ui.Button(label=f"{_won(price)}에 구매" if self.pid else "구매", row=1,
                                   style=discord.ButtonStyle.success,
                                   disabled=not self.pid or p["cash"] < price)
        button.callback = self.buy
        self.add_item(button)
        desc = f"보유 현금 **{_won(p['cash'])}**"
        config = bike.equipped_parts(p)
        if self.pid:
            part = bike.PARTS[self.pid]
            desc = f"**{part['name']}** · {_won(price)} · {part['kg']}kg\n" + desc
            if self.kind == "wheel":
                config["rear"] = self.pid
                config.setdefault("front", self.pid)
                desc += "\n휠은 1개 값이에요. 앞·뒤에 하나씩 필요해요."
            else:
                config["frame" if self.kind == "frame" else "bar"] = self.pid
                config.setdefault("frame", "f_tsunami")
            if p["cash"] < price:
                desc += f"\n❌ {_won(price - p['cash'])} 부족해요."
        if note:
            desc += f"\n\n{note}"
        embed = discord.Embed(title=f"🛒 {bike.KINDS[self.kind]} 매입", description=desc, color=COLOR)
        file = await _image(config) if self.pid else None
        if file:
            embed.set_image(url="attachment://bike.png")
            embed.set_footer(text="지금 자전거에 끼워 본 모습이에요")
        return embed, file

    async def picked(self, interaction, _key, pid):
        self.pid = pid
        await self.redraw(interaction)

    async def buy(self, interaction):
        data, g, p = _load(interaction.guild_id, interaction.user.id)
        ok, info, slot = bike.buy(g, p, self.pid)
        if ok:
            name = bike.PARTS[self.pid]["name"]
            db.add_event(g, interaction.user.id, "bike_buy", stock_name=name, qty=1, price=info,
                         amount=-info, cash_after=p["cash"])
            _ctx["save"](data)
            note = f"✅ **{name}** 구매 완료! " + (f"{bike.SLOT_NAMES[slot]}에 장착했어요." if slot
                                              else "`/자전거`에서 장착할 수 있어요.")
        else:
            note = "❌ " + info
        await self.redraw(interaction, note)


class SellView(OwnerView):
    """/프레임판매, /휠판매, /핸들바판매: 고르고 → 확인 버튼."""

    def __init__(self, interaction, kind):
        super().__init__(interaction.user.id, timeout=180)
        self.kind = kind
        self.uid = None

    def build(self, guild_id, user_id):
        _, _, p = _load(guild_id, user_id)
        b = bike.garage(p)
        items = [i for i in b["items"] if bike.PARTS.get(i["part"], {}).get("kind") == self.kind]
        self.clear_items()
        if not items:
            return None
        opts = []
        for it in items[:25]:
            slot = next((bike.SLOT_NAMES[s] for s, u in b["eq"].items() if u == it["uid"]), None)
            desc = f"구매가 {_won(it['paid'])} → 판매가 {_won(bike.refund_of(it))}" + (f" · {slot} 장착 중" if slot else "")
            opts.append(discord.SelectOption(label=bike.PARTS[it["part"]]["name"], value=it["uid"],
                                             description=desc, default=it["uid"] == self.uid))
        self.add_item(PickSelect("uid", "팔 부품 고르기", opts, 0))
        sel = bike.item_by_uid(b, self.uid)
        button = discord.ui.Button(label=f"{_won(bike.refund_of(sel))}에 판매" if sel else "판매", row=1,
                                   style=discord.ButtonStyle.danger, disabled=sel is None)
        button.callback = self.sell
        self.add_item(button)
        return discord.Embed(title=f"💸 {bike.KINDS[self.kind]} 판매",
                             description=f"판매가는 구매가의 {bike.SELL_RATE}%예요. 보유 현금 {_won(p['cash'])}",
                             color=COLOR)

    async def picked(self, interaction, _key, uid):
        self.uid = uid
        embed = self.build(interaction.guild_id, interaction.user.id)
        await interaction.response.edit_message(embed=embed, view=self)

    async def sell(self, interaction):
        data, g, p = _load(interaction.guild_id, interaction.user.id)
        ok, info, item = bike.sell(p, self.uid)
        if ok:
            name = bike.PARTS[item["part"]]["name"]
            db.add_event(g, interaction.user.id, "bike_sell", stock_name=name, qty=1, price=info,
                         amount=info, cash_after=p["cash"], profit=info - item["paid"])
            _ctx["save"](data)
            text = f"✅ **{name}** 판매 완료! {_won(info)} 받았어요. 보유 현금 {_won(p['cash'])}"
        else:
            text = "❌ " + info
        self.stop()
        await interaction.response.edit_message(content=text, embed=None, view=None)


# ---------- 대차 ----------
def _side_by_side(cfg_a, cfg_b) -> bytes:
    a, b = (Image.open(io.BytesIO(bike.render(c))) for c in (cfg_a, cfg_b))
    out = Image.new("RGBA", (a.width + b.width + 60, max(a.height, b.height)), (0, 0, 0, 0))
    out.alpha_composite(a, (0, (out.height - a.height) // 2))
    out.alpha_composite(b, (a.width + 60, (out.height - b.height) // 2))
    buf = io.BytesIO()
    out.save(buf, "PNG")
    return buf.getvalue()


class TradeView(discord.ui.View):
    """1단계: 상대방 수락. 2단계(가치가 다를 때): 더 비싼 쪽이 한 번 더 확인."""

    def __init__(self, guild_id, a: discord.Member, b: discord.Member, sig_a, sig_b, value_a, value_b):
        super().__init__(timeout=180)
        self.guild_id, self.a, self.b = guild_id, a, b
        self.sig = (sig_a, sig_b)
        self.value = (value_a, value_b)
        self.confirmer = None  # None 이면 1단계
        self.done = False
        self.message = None

    async def interaction_check(self, interaction):
        if interaction.user.id not in (self.a.id, self.b.id):
            await interaction.response.send_message("이 대차의 당사자만 누를 수 있어요.", ephemeral=True)
            return False
        return True

    async def finish(self, interaction, text):
        self.done = True
        self.stop()
        await interaction.response.edit_message(content=text, view=None,
                                                allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="동의", style=discord.ButtonStyle.success)
    async def agree(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            return
        need = self.confirmer or self.b
        if interaction.user.id != need.id:
            await interaction.response.send_message(f"지금은 {need.display_name} 님이 눌러야 해요.", ephemeral=True)
            return
        va, vb = self.value
        if self.confirmer is None and va != vb:
            self.confirmer = self.a if va > vb else self.b
            await interaction.response.edit_message(
                content=(f"⚠️ {self.confirmer.mention} 님의 자전거가 **{_won(abs(va - vb))}** 더 비싸요.\n"
                         f"그래도 바꿀까요? 한 번 더 **동의**를 눌러 주세요."),
                view=self, allowed_mentions=discord.AllowedMentions(users=[self.confirmer]))
            return
        await self.execute(interaction)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.done:
            await self.finish(interaction, f"대차가 취소됐어요. ({interaction.user.display_name})")

    async def execute(self, interaction):
        # 여기부터 저장까지 await 가 없어야 중간에 팔거나 바꾸는 일이 끼어들지 못해요
        data, g, pa = _load(self.guild_id, self.a.id)
        pb = _ctx["ensure_player"](g, self.b.id)
        if (not (bike.is_complete(pa) and bike.is_complete(pb))
                or (bike.bike_signature(pa), bike.bike_signature(pb)) != self.sig
                or (bike.bike_value(g, pa), bike.bike_value(g, pb)) != self.value):
            await self.finish(interaction, "❌ 그사이 자전거나 시세가 바뀌어서 대차를 취소했어요. 다시 신청해 주세요.")
            return
        bike.swap_bikes(pa, pb)
        for me, other, p in ((self.a, self.b, pa), (self.b, self.a, pb)):
            db.add_event(g, me.id, "bike_trade", cash_after=p["cash"], counterparty_id=other.id)
        _ctx["save"](data)
        await self.finish(interaction, f"🤝 대차 완료! {self.a.display_name} ↔ {self.b.display_name}")

    async def on_timeout(self):
        if not self.done and self.message:
            try:
                await self.message.edit(content="⌛ 시간이 지나 대차가 취소됐어요.", view=None)
            except discord.HTTPException:
                pass


# ---------- 속도 ----------
def _speed_embed(config, watts=250, rider_kg=70.0, chainring=49, cog=16, max_rpm=130, grade=0.0):
    r = bike.speed_report(config, watts, rider_kg, chainring, cog, max_rpm, grade)
    limit = "페달 회전 한계(고정 기어)" if r["limited_by_gear"] else "파워(공기저항·구름저항)"
    embed = discord.Embed(title=f"⚡ 예상 속도 {r['speed']:.1f} km/h", color=COLOR,
                          description=" / ".join(bike.PARTS[config[s]]["name"] for s in bike.SLOTS))
    embed.add_field(name="속도를 정한 요인", value=limit, inline=False)
    embed.add_field(name="파워 기준", value=f"{r['by_power']:.1f} km/h")
    embed.add_field(name="회전 기준", value=f"{r['by_gear']:.1f} km/h")
    embed.add_field(name="케이던스", value=f"{r['rpm']:.0f} rpm")
    embed.add_field(name="공기저항(CdA)", value=f"{r['cda']:.3f} m²")
    embed.add_field(name="총무게", value=f"{r['mass']:.1f} kg")
    embed.set_footer(text=f"{watts}W · 체중 {rider_kg:g}kg · 기어 {chainring}x{cog} · 최대 {max_rpm}rpm · "
                          f"경사 {grade:g}% · 바람 없음 · 부품별 값은 어림치")
    return embed


# ---------- 개발자 패널: 부품 시세 ----------
class PriceModal(discord.ui.Modal, title="부품 시세 수정"):
    price = discord.ui.TextInput(label="새 가격(원) - 비우면 기본값", required=False, max_length=12)

    def __init__(self, pid, current):
        super().__init__()
        self.pid = pid
        self.price.placeholder = f"{bike.PARTS[pid]['name']} 현재 {current:,}"

    async def on_submit(self, interaction: discord.Interaction):
        if not _ctx["is_dev"](interaction.user.id):
            await interaction.response.send_message("개발자 로그인이 필요해요.", ephemeral=True)
            return
        text = self.price.value.replace(",", "").replace("원", "").strip()
        data, g, _ = _load(interaction.guild_id)
        if not text:
            (g.get("bike_prices") or {}).pop(self.pid, None)
        elif text.isascii() and text.isdigit() and 0 < int(text) <= 1_000_000_000:
            bike.set_price(g, self.pid, int(text))
        else:
            await interaction.response.send_message("1 ~ 1,000,000,000 사이 숫자로 적어 주세요.", ephemeral=True)
            return
        _ctx["save"](data)
        await interaction.response.send_message(
            f"✅ {bike.PARTS[self.pid]['name']} 시세: {_won(bike.price_of(g, self.pid))} (이 서버)", ephemeral=True)


class PriceView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=300)
        _, g, _ = _load(guild_id)
        for row, kind in enumerate(bike.KINDS):
            select = PickSelect(kind, f"{bike.KINDS[kind]} 시세 수정", _part_options(g, kind, None, {}), row)
            self.add_item(select)

    async def interaction_check(self, interaction):
        if not _ctx["is_dev"](interaction.user.id):
            await interaction.response.send_message("개발자 로그인이 필요해요.", ephemeral=True)
            return False
        return True

    async def picked(self, interaction, _key, pid):
        _, g, _ = _load(interaction.guild_id)
        await interaction.response.send_modal(PriceModal(pid, bike.price_of(g, pid)))


async def open_price_panel(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("서버 채널에서 열어 주세요.", ephemeral=True)
        return
    await interaction.response.send_message("이 서버의 부품 시세를 바꿔요. 부품을 고르세요.",
                                            view=PriceView(interaction.guild_id), ephemeral=True)


# ---------- 명령어 등록 ----------
def setup(bot, load, save, ensure_guild, ensure_player, is_dev) -> None:
    _ctx.update(load=load, save=save, ensure_guild=ensure_guild, ensure_player=ensure_player, is_dev=is_dev)
    tree = bot.tree

    @tree.command(name="자전거", description="픽시를 커스터마이즈하는 창을 열거나, 다른 사람의 자전거를 봐요")
    @app_commands.describe(멤버="비우면 내 커스텀 창")
    @app_commands.guild_only()
    async def bike_cmd(interaction: discord.Interaction, 멤버: discord.Member = None):
        if 멤버 is None or 멤버.id == interaction.user.id:
            await Workshop(interaction).send(interaction)
            return
        await interaction.response.defer(thinking=True)
        _, g, p = _load(interaction.guild_id, 멤버.id)
        config = bike.equipped_parts(p)
        embed = discord.Embed(title=f"🚲 {멤버.display_name} 님의 자전거", color=COLOR,
                              description=_build_lines(g, config) + f"\n\n시세 합계 **{_won(bike.bike_value(g, p))}**")
        file = await _image(config)
        if file:
            embed.set_image(url="attachment://bike.png")
        await interaction.followup.send(embed=embed, **({"file": file} if file else {}))

    def add_shop(name, kind):
        @tree.command(name=name, description=f"픽시 {bike.KINDS[kind]}을(를) 사요")
        @app_commands.guild_only()
        async def cmd(interaction: discord.Interaction):
            await Shop(interaction, kind).send(interaction)

    def add_sell(name, kind):
        @tree.command(name=name, description=f"가진 {bike.KINDS[kind]}을(를) 구매가의 90%에 팔아요")
        @app_commands.guild_only()
        async def cmd(interaction: discord.Interaction):
            view = SellView(interaction, kind)
            embed = view.build(interaction.guild_id, interaction.user.id)
            if embed is None:
                await interaction.response.send_message(f"팔 수 있는 {bike.KINDS[kind]}이(가) 없어요.", ephemeral=True)
                return
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    for name, kind in (("프레임매입", "frame"), ("핸들바매입", "bar"), ("휠매입", "wheel")):
        add_shop(name, kind)
    for name, kind in (("프레임판매", "frame"), ("핸들바판매", "bar"), ("휠판매", "wheel")):
        add_sell(name, kind)

    @tree.command(name="대차", description="상대방과 자전거를 통째로 맞바꿔요 (서로 동의해야 해요)")
    @app_commands.describe(상대="자전거를 바꿀 사람")
    @app_commands.guild_only()
    async def trade_cmd(interaction: discord.Interaction, 상대: discord.Member):
        a, b = interaction.user, 상대
        if b.bot or a.id == b.id:
            await interaction.response.send_message("다른 사람을 골라 주세요.", ephemeral=True)
            return
        _, g, pa = _load(interaction.guild_id, a.id)
        pb = _ctx["ensure_player"](g, b.id)
        for who, p in ((a, pa), (b, pb)):
            if not bike.is_complete(p):
                await interaction.response.send_message(
                    f"{who.display_name} 님의 자전거가 아직 완성되지 않았어요. (프레임·앞바퀴·뒷바퀴·핸들바)", ephemeral=True)
                return
        await interaction.response.defer(thinking=True)
        ca, cb = bike.equipped_parts(pa), bike.equipped_parts(pb)
        va, vb = bike.bike_value(g, pa), bike.bike_value(g, pb)
        view = TradeView(interaction.guild_id, a, b, bike.bike_signature(pa), bike.bike_signature(pb), va, vb)
        png = await asyncio.to_thread(_side_by_side, ca, cb)
        embed = discord.Embed(title="🔁 자전거 대차 신청", color=COLOR)
        embed.add_field(name=f"{a.display_name} (왼쪽) · {_won(va)}", value=_build_lines(g, ca), inline=False)
        embed.add_field(name=f"{b.display_name} (오른쪽) · {_won(vb)}", value=_build_lines(g, cb), inline=False)
        embed.set_image(url="attachment://trade.png")
        view.message = await interaction.followup.send(
            content=f"{b.mention} 님, {a.display_name} 님이 자전거를 바꾸자고 해요. 동의하시나요?",
            embed=embed, file=discord.File(io.BytesIO(png), filename="trade.png"), view=view,
            allowed_mentions=discord.AllowedMentions(users=[b]), wait=True)

    @tree.command(name="속도계산", description="지금 장착한 자전거의 예상 속도를 계산해요")
    @app_commands.describe(파워="페달 파워(W), 기본 250", 체중="라이더 체중(kg), 기본 70", 체인링="앞 톱니, 기본 49",
                           코그="뒤 톱니, 기본 16", 케이던스="낼 수 있는 최대 rpm, 기본 130", 경사="경사도(%), 기본 0")
    @app_commands.guild_only()
    async def speed_cmd(interaction: discord.Interaction,
                        파워: app_commands.Range[int, 30, 2000] = 250,
                        체중: app_commands.Range[float, 30.0, 200.0] = 70.0,
                        체인링: app_commands.Range[int, 30, 65] = 49,
                        코그: app_commands.Range[int, 11, 24] = 16,
                        케이던스: app_commands.Range[int, 40, 220] = 130,
                        경사: app_commands.Range[float, -10.0, 20.0] = 0.0):
        _, _, p = _load(interaction.guild_id, interaction.user.id)
        if not bike.is_complete(p):
            await interaction.response.send_message("프레임·앞바퀴·뒷바퀴·핸들바를 모두 장착해야 계산할 수 있어요.", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=_speed_embed(bike.equipped_parts(p), 파워, 체중, 체인링, 코그, 케이던스, 경사))
