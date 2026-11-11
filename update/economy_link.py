"""
Akril — 経済の実体化 (R-3)   [v4]

v3 までの問題:
  economy / stock / farm / lottery / blackjack / role_shop と経済系が6つ揃っているのに、
  コインの使い道が実質「ロール購入」だけで、数字が増えるだけの閉じた系になっていた。
  逆にサーバーでの活動はコインに一切つながっていなかった。

このモジュールが繋ぐ2方向:

  ① 活動 → コイン
     発言・VC滞在でコインが貯まる。荒稼ぎ防止のクールダウンつき。

  ② コイン → 権限・体験
     `!perk` で「自分専用カラーロール」「一時ボイスチャンネル」「ピン留め権」を購入。
     いずれも期限つきで、切れたら自動で片付く。

コマンド:
  !perk                  — 特典一覧
  !perk buy <ID>         — 購入
  !perk mine             — 自分が持っている特典
  !perk color <色コード> — 購入済みカラーロールの色を変更
  !activity [@user]      — 活動状況と累計獲得コイン

  管理者:
  !perk set price <ID> <額>       — 価格変更
  !perk set reward msg|vc <額>    — 活動報酬の額を変更
  !perk set duration <ID> <時間>  — 有効期間を変更
  !perk set on|off                — このサーバーで機能を有効/無効
"""
from __future__ import annotations

import os
import re
import time
from typing import Any

import discord
from discord.ext import commands, tasks

from utils import create_embed, load_json, save_json
from update.economy import eco_add, eco_get, eco_remove

DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "economy_link.json")

MSG_COOLDOWN_SEC = 60      # 発言報酬のクールダウン
VC_TICK_MINUTES  = 10      # VC報酬の付与間隔
CLEANUP_MINUTES  = 5       # 期限切れ特典の掃除間隔
SAVE_INTERVAL_SEC = 60     # 統計の書き込みをまとめる間隔
                           # 発言のたびに JSON を書くと賑やかなサーバーで
                           # 書き込みが止まらなくなるため、まとめて保存する

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

# ── 特典の定義 ────────────────────────────────────────────────────
PERKS: dict[str, dict[str, Any]] = {
    "color": {
        "name":  "🎨 自分専用カラーロール",
        "desc":  "自分だけの色付きロールを作成します。`!perk color #ff8800` で好きな色に変更できます。",
        "price": 3000,
        "hours": 168,   # 7日
    },
    "vc": {
        "name":  "🔊 一時ボイスチャンネル",
        "desc":  "自分専用のボイスチャンネルを作成します。誰もいなくなると自動で削除されます。",
        "price": 1500,
        "hours": 12,
    },
    "pin": {
        "name":  "📌 ピン留め権",
        "desc":  "自分のメッセージを1つピン留めできます。返信しながら購入してください。",
        "price": 800,
        "hours": 0,     # 使い切り
    },
}

DEFAULT_GUILD: dict[str, Any] = {
    "enabled":       True,
    "reward_msg":    3,      # 発言1回（クールダウン内は加算されない）
    "reward_vc":     15,     # VC 10分ごと
    "prices":        {k: v["price"] for k, v in PERKS.items()},
    "durations":     {k: v["hours"] for k, v in PERKS.items()},
}


class EconomyLink(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._data: dict = load_json(DATA_PATH, {})
        self._msg_cd: dict[tuple[int, int], float] = {}
        self._dirty = False
        self.cleanup.start()
        self.vc_reward.start()
        self.flush.start()

    def cog_unload(self) -> None:
        self.cleanup.cancel()
        self.vc_reward.cancel()
        self.flush.cancel()
        self._save()

    # ── データ ──────────────────────────────────────────────────
    def _save(self) -> None:
        """即時保存。購入など「失うと困る」変更のときだけ使う。"""
        save_json(DATA_PATH, self._data)
        self._dirty = False

    def _touch(self) -> None:
        """統計だけの軽い更新。次の flush でまとめて保存される。"""
        self._dirty = True

    @tasks.loop(seconds=SAVE_INTERVAL_SEC)
    async def flush(self) -> None:
        if self._dirty:
            self._save()

    @flush.before_loop
    async def _before_flush(self) -> None:
        await self.bot.wait_until_ready()

    def g(self, guild_id: int) -> dict[str, Any]:
        gid = str(guild_id)
        cur = self._data.setdefault(gid, {})
        for k, v in DEFAULT_GUILD.items():
            if k not in cur:
                cur[k] = dict(v) if isinstance(v, dict) else v
        cur.setdefault("owned", {})     # user_id -> {perk_id: {...}}
        cur.setdefault("stats", {})     # user_id -> {"msgs":n,"vc_min":n,"earned":n}
        for k in PERKS:
            cur["prices"].setdefault(k, PERKS[k]["price"])
            cur["durations"].setdefault(k, PERKS[k]["hours"])
        return cur

    def _stats(self, guild_id: int, user_id: int) -> dict[str, int]:
        g = self.g(guild_id)
        return g["stats"].setdefault(str(user_id), {"msgs": 0, "vc_min": 0, "earned": 0})

    # ══════════════════════════════════════════════════════════════
    # ① 活動 → コイン
    # ══════════════════════════════════════════════════════════════
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild or message.is_system():
            return
        g = self.g(message.guild.id)
        if not g["enabled"] or g["reward_msg"] <= 0:
            return

        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        if now - self._msg_cd.get(key, 0.0) < MSG_COOLDOWN_SEC:
            return
        self._msg_cd[key] = now

        amount = int(g["reward_msg"])
        eco_add(message.guild.id, message.author.id, amount)
        st = self._stats(message.guild.id, message.author.id)
        st["msgs"] += 1
        st["earned"] += amount
        self._touch()

    @tasks.loop(minutes=VC_TICK_MINUTES)
    async def vc_reward(self) -> None:
        """VC に滞在しているメンバーへ定期的にコインを配る。"""
        for guild in self.bot.guilds:
            g = self.g(guild.id)
            if not g["enabled"] or g["reward_vc"] <= 0:
                continue
            amount = int(g["reward_vc"])
            for vc in guild.voice_channels:
                humans = [m for m in vc.members if not m.bot]
                if len(humans) < 2:
                    continue  # 1人だけの放置では稼げないようにする
                for m in humans:
                    if m.voice and (m.voice.self_deaf or m.voice.deaf):
                        continue  # スピーカーミュートは滞在とみなさない
                    eco_add(guild.id, m.id, amount)
                    st = self._stats(guild.id, m.id)
                    st["vc_min"] += VC_TICK_MINUTES
                    st["earned"] += amount
        self._touch()

    @vc_reward.before_loop
    async def _before_vc(self) -> None:
        await self.bot.wait_until_ready()

    # ══════════════════════════════════════════════════════════════
    # ② コイン → 権限・体験
    # ══════════════════════════════════════════════════════════════
    def _owned(self, guild_id: int, user_id: int) -> dict[str, Any]:
        return self.g(guild_id)["owned"].setdefault(str(user_id), {})

    @tasks.loop(minutes=CLEANUP_MINUTES)
    async def cleanup(self) -> None:
        """期限切れの特典を片付ける。"""
        now = time.time()
        changed = False
        for gid, g in list(self._data.items()):
            guild = self.bot.get_guild(int(gid))
            if not guild:
                continue
            for uid, owned in list(g.get("owned", {}).items()):
                for pid, info in list(owned.items()):
                    expires = info.get("expires", 0)
                    if not expires or expires > now:
                        continue
                    await self._revoke(guild, int(uid), pid, info)
                    del owned[pid]
                    changed = True
                if not owned:
                    g["owned"].pop(uid, None)
                    changed = True
        # 空になった一時VCも掃除する
        for gid, g in list(self._data.items()):
            guild = self.bot.get_guild(int(gid))
            if not guild:
                continue
            for uid, owned in list(g.get("owned", {}).items()):
                info = owned.get("vc")
                if not info or not info.get("channel_id"):
                    continue
                ch = guild.get_channel(info["channel_id"])
                if isinstance(ch, discord.VoiceChannel) and not ch.members:
                    if time.time() - info.get("at", 0) > 300:  # 作成5分後から対象
                        try:
                            await ch.delete(reason="Akril: 一時VCが空のため自動削除")
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                        owned.pop("vc", None)
                        changed = True
        if changed:
            self._save()

    @cleanup.before_loop
    async def _before_cleanup(self) -> None:
        await self.bot.wait_until_ready()

    async def _revoke(self, guild: discord.Guild, user_id: int, perk_id: str, info: dict) -> None:
        if perk_id == "color" and info.get("role_id"):
            role = guild.get_role(info["role_id"])
            if role:
                try:
                    await role.delete(reason="Akril: カラーロールの期限切れ")
                except (discord.Forbidden, discord.HTTPException):
                    pass
        elif perk_id == "vc" and info.get("channel_id"):
            ch = guild.get_channel(info["channel_id"])
            if ch:
                try:
                    await ch.delete(reason="Akril: 一時VCの期限切れ")
                except (discord.Forbidden, discord.HTTPException):
                    pass

    # ── コマンド ────────────────────────────────────────────────
    @commands.group(name="perk", invoke_without_command=True, brief="コインで買える特典の一覧")
    async def perk(self, ctx: commands.Context) -> None:
        g = self.g(ctx.guild.id)
        if not g["enabled"]:
            await ctx.send(embed=create_embed(
                "🔴 無効", "このサーバーでは特典機能が無効になっています。", discord.Color.dark_gray()))
            return

        bal = eco_get(ctx.guild.id, ctx.author.id)
        embed = create_embed(
            "✨ 特典ショップ",
            f"コインをサーバー内の権限・体験に交換できます。\n"
            f"あなたの残高: **{bal:,}** コイン",
            discord.Color.gold(),
        )
        for pid, meta in PERKS.items():
            price = g["prices"][pid]
            hours = g["durations"][pid]
            period = "使い切り" if hours == 0 else (
                f"{hours // 24}日間" if hours % 24 == 0 else f"{hours}時間")
            afford = "✅" if bal >= price else "❌"
            embed.add_field(
                name=f"{afford} {meta['name']} — `{pid}`",
                value=f"{meta['desc']}\n**{price:,}** コイン / {period}",
                inline=False,
            )
        embed.add_field(
            name="使い方",
            value="`!perk buy <ID>` で購入　/　`!perk mine` で保有中の確認",
            inline=False,
        )
        embed.set_footer(text=f"発言 +{g['reward_msg']}コイン ・ VC {VC_TICK_MINUTES}分ごと +{g['reward_vc']}コイン")
        await ctx.send(embed=embed)

    @perk.command(name="buy", brief="特典を購入")
    async def perk_buy(self, ctx: commands.Context, perk_id: str = "") -> None:
        g = self.g(ctx.guild.id)
        if not g["enabled"]:
            return
        perk_id = perk_id.lower()
        if perk_id not in PERKS:
            await ctx.send(embed=create_embed(
                "❌ ID エラー",
                f"指定できるID: {', '.join(f'`{k}`' for k in PERKS)}",
                discord.Color.red(),
            ))
            return

        owned = self._owned(ctx.guild.id, ctx.author.id)
        if perk_id in owned and PERKS[perk_id]["hours"] > 0:
            await ctx.send(embed=create_embed(
                "ℹ️ 購入済み",
                f"{PERKS[perk_id]['name']} は既に有効です（`!perk mine` で確認）。",
                discord.Color.blue(),
            ))
            return

        price = int(g["prices"][perk_id])
        ok, bal = eco_remove(ctx.guild.id, ctx.author.id, price)
        if not ok:
            await ctx.send(embed=create_embed(
                "💸 残高不足",
                f"{PERKS[perk_id]['name']} は **{price:,}** コイン必要です。\n"
                f"あなたの残高: **{bal:,}** コイン",
                discord.Color.red(),
            ))
            return

        try:
            result = await self._grant(ctx, perk_id, g)
        except Exception as e:  # noqa: BLE001 — 付与に失敗したら必ず返金する
            eco_add(ctx.guild.id, ctx.author.id, price)
            await ctx.send(embed=create_embed(
                "❌ 付与に失敗しました",
                f"コインは返金しました。\n```{e}```",
                discord.Color.red(),
            ))
            return

        if result is None:
            eco_add(ctx.guild.id, ctx.author.id, price)
            return

        self._save()
        await ctx.send(embed=create_embed(
            "✅ 購入完了",
            f"{PERKS[perk_id]['name']} を購入しました。\n\n{result}\n\n"
            f"残高: **{eco_get(ctx.guild.id, ctx.author.id):,}** コイン",
            discord.Color.green(),
        ))

    async def _grant(self, ctx: commands.Context, perk_id: str, g: dict) -> str | None:
        hours = int(g["durations"][perk_id])
        expires = int(time.time() + hours * 3600) if hours else 0
        owned = self._owned(ctx.guild.id, ctx.author.id)

        if perk_id == "color":
            role = await ctx.guild.create_role(
                name=f"🎨 {ctx.author.display_name}",
                colour=discord.Colour.random(),
                reason="Akril: カラーロール購入",
            )
            me = ctx.guild.me
            if me and me.top_role.position > 1:
                try:
                    await role.edit(position=max(me.top_role.position - 1, 1))
                except (discord.Forbidden, discord.HTTPException):
                    pass
            await ctx.author.add_roles(role, reason="Akril: カラーロール購入")
            owned["color"] = {"role_id": role.id, "expires": expires, "at": int(time.time())}
            return (f"{role.mention} を作成しました。\n"
                    f"`!perk color #ff8800` のように書くと色を変更できます。\n"
                    f"有効期限: <t:{expires}:R>")

        if perk_id == "vc":
            overwrites = {
                ctx.guild.default_role: discord.PermissionOverwrite(connect=True),
                ctx.author: discord.PermissionOverwrite(
                    connect=True, manage_channels=True, move_members=True),
            }
            ch = await ctx.guild.create_voice_channel(
                name=f"🔊 {ctx.author.display_name} の部屋",
                overwrites=overwrites,
                category=ctx.channel.category,
                reason="Akril: 一時VC購入",
            )
            owned["vc"] = {"channel_id": ch.id, "expires": expires, "at": int(time.time())}
            return (f"{ch.mention} を作成しました。あなたはこのVCの管理権を持ちます。\n"
                    f"誰もいない状態が続くと自動削除されます。\n"
                    f"有効期限: <t:{expires}:R>")

        if perk_id == "pin":
            ref = ctx.message.reference
            if not (ref and isinstance(ref.resolved, discord.Message)):
                await ctx.send(embed=create_embed(
                    "ℹ️ 使い方",
                    "ピン留めしたい**自分のメッセージに返信しながら** `!perk buy pin` と書いてください。\n"
                    "コインは消費していません。",
                    discord.Color.blue(),
                ))
                return None
            target = ref.resolved
            if target.author.id != ctx.author.id:
                await ctx.send(embed=create_embed(
                    "❌ 対象エラー",
                    "ピン留めできるのは自分のメッセージだけです。コインは消費していません。",
                    discord.Color.red(),
                ))
                return None
            await target.pin(reason="Akril: ピン留め権の使用")
            return f"[メッセージ]({target.jump_url}) をピン留めしました。"

        return None

    @perk.command(name="mine", aliases=["my"], brief="保有中の特典と失効時刻")
    async def perk_mine(self, ctx: commands.Context) -> None:
        owned = self._owned(ctx.guild.id, ctx.author.id)
        if not owned:
            await ctx.send(embed=create_embed(
                "✨ 保有中の特典", "現在ありません。`!perk` で購入できます。", discord.Color.dark_gray()))
            return
        lines = []
        for pid, info in owned.items():
            meta = PERKS.get(pid, {"name": pid})
            exp = info.get("expires", 0)
            when = f"<t:{exp}:R> に失効" if exp else "使い切り"
            lines.append(f"{meta['name']} — {when}")
        await ctx.send(embed=create_embed(
            "✨ 保有中の特典", "\n".join(lines), discord.Color.gold()))

    @perk.command(name="color", brief="カラーロールの色を変更")
    async def perk_color(self, ctx: commands.Context, code: str = "") -> None:
        owned = self._owned(ctx.guild.id, ctx.author.id)
        info = owned.get("color")
        if not info:
            await ctx.send(embed=create_embed(
                "❌ 未購入",
                "先に `!perk buy color` でカラーロールを購入してください。",
                discord.Color.red(),
            ))
            return
        m = HEX_RE.match(code.strip())
        if not m:
            await ctx.send(embed=create_embed(
                "❌ 色の指定エラー",
                "`!perk color #ff8800` のように6桁の16進数で指定してください。",
                discord.Color.red(),
            ))
            return
        role = ctx.guild.get_role(info["role_id"])
        if not role:
            owned.pop("color", None)
            self._save()
            await ctx.send(embed=create_embed(
                "❌ ロールが見つかりません", "購入し直してください。", discord.Color.red()))
            return
        colour = discord.Colour(int(m.group(1), 16))
        await role.edit(colour=colour, reason="Akril: カラーロールの色変更")
        await ctx.send(embed=create_embed(
            "🎨 色を変更しました", f"{role.mention} の色を `#{m.group(1).lower()}` にしました。", colour))

    @commands.command(name="activity", brief="活動状況と累計獲得コイン")
    async def activity(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        member = member or ctx.author
        st = self._stats(ctx.guild.id, member.id)
        g = self.g(ctx.guild.id)
        bal = eco_get(ctx.guild.id, member.id)

        hours, mins = divmod(st["vc_min"], 60)
        embed = create_embed(
            f"📈 {member.display_name} の活動",
            "サーバーでの活動でどれだけコインを得たかの記録です。",
            discord.Color.blurple(),
        )
        embed.set_thumbnail(url=member.display_avatar.url if member.display_avatar else None)
        embed.add_field(name="💬 報酬対象の発言", value=f"**{st['msgs']:,}** 回", inline=True)
        embed.add_field(name="🔊 VC滞在", value=f"**{hours}** 時間 **{mins}** 分", inline=True)
        embed.add_field(name="🪙 活動で得たコイン", value=f"**{st['earned']:,}**", inline=True)
        embed.add_field(name="現在の残高", value=f"**{bal:,}** コイン", inline=False)
        embed.set_footer(
            text=f"発言 +{g['reward_msg']}（{MSG_COOLDOWN_SEC}秒に1回）・"
                 f"VC {VC_TICK_MINUTES}分ごと +{g['reward_vc']}（2人以上で有効）"
        )
        await ctx.send(embed=embed)

    # ── 管理者設定 ──────────────────────────────────────────────
    @perk.group(name="set", invoke_without_command=True, brief="特典機能と活動報酬の設定")
    @commands.has_permissions(administrator=True)
    async def perk_set(self, ctx: commands.Context) -> None:
        g = self.g(ctx.guild.id)
        await ctx.send(embed=create_embed(
            "⚙️ 特典機能の設定",
            f"状態: **{'🟢 有効' if g['enabled'] else '🔴 無効'}**\n"
            f"発言報酬: **{g['reward_msg']}** / VC報酬: **{g['reward_vc']}**\n\n"
            "`!perk set on` / `!perk set off`\n"
            "`!perk set price <ID> <額>`\n"
            "`!perk set reward msg|vc <額>`\n"
            "`!perk set duration <ID> <時間>`",
            discord.Color.blurple(),
        ))

    @perk_set.command(name="on", brief="特典機能を有効化")
    @commands.has_permissions(administrator=True)
    async def perk_set_on(self, ctx: commands.Context) -> None:
        self.g(ctx.guild.id)["enabled"] = True
        self._save()
        await ctx.send(embed=create_embed("🟢 有効化", "特典機能と活動報酬を有効にしました。", discord.Color.green()))

    @perk_set.command(name="off", brief="特典機能を無効化")
    @commands.has_permissions(administrator=True)
    async def perk_set_off(self, ctx: commands.Context) -> None:
        self.g(ctx.guild.id)["enabled"] = False
        self._save()
        await ctx.send(embed=create_embed("🔴 無効化", "特典機能と活動報酬を無効にしました。", discord.Color.orange()))

    @perk_set.command(name="price", brief="特典の価格を変更")
    @commands.has_permissions(administrator=True)
    async def perk_set_price(self, ctx: commands.Context, perk_id: str, price: int) -> None:
        if perk_id not in PERKS or not (0 <= price <= 10_000_000):
            await ctx.send(embed=create_embed(
                "❌ 指定エラー",
                f"ID: {', '.join(f'`{k}`' for k in PERKS)} / 価格: 0〜10,000,000",
                discord.Color.red()))
            return
        self.g(ctx.guild.id)["prices"][perk_id] = price
        self._save()
        await ctx.send(embed=create_embed(
            "⚙️ 価格変更", f"{PERKS[perk_id]['name']} を **{price:,}** コインにしました。", discord.Color.green()))

    @perk_set.command(name="reward", brief="活動報酬の額を変更")
    @commands.has_permissions(administrator=True)
    async def perk_set_reward(self, ctx: commands.Context, kind: str, amount: int) -> None:
        kind = kind.lower()
        key = {"msg": "reward_msg", "message": "reward_msg", "vc": "reward_vc"}.get(kind)
        if not key or not (0 <= amount <= 10000):
            await ctx.send(embed=create_embed(
                "❌ 指定エラー", "`!perk set reward msg 3` / `!perk set reward vc 15`（0〜10000）",
                discord.Color.red()))
            return
        self.g(ctx.guild.id)[key] = amount
        self._save()
        label = "発言1回あたり" if key == "reward_msg" else f"VC {VC_TICK_MINUTES}分ごと"
        await ctx.send(embed=create_embed(
            "⚙️ 報酬変更", f"{label}の報酬を **{amount}** コインにしました。", discord.Color.green()))

    @perk_set.command(name="duration", brief="特典の有効期間を変更")
    @commands.has_permissions(administrator=True)
    async def perk_set_duration(self, ctx: commands.Context, perk_id: str, hours: int) -> None:
        if perk_id not in PERKS or not (0 <= hours <= 8760):
            await ctx.send(embed=create_embed(
                "❌ 指定エラー", "時間は 0〜8760（0で使い切り）で指定してください。", discord.Color.red()))
            return
        self.g(ctx.guild.id)["durations"][perk_id] = hours
        self._save()
        await ctx.send(embed=create_embed(
            "⚙️ 期間変更",
            f"{PERKS[perk_id]['name']} の有効期間を **{hours} 時間** にしました。",
            discord.Color.green()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EconomyLink(bot))
    print("[EconomyLink] 経済連動（活動報酬・特典ショップ）を読み込みました")
