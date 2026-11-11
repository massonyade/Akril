"""
Akril — 共通通貨システム (economy.py)

全ミニゲームで共有する仮想通貨を管理する。
他のミニゲームは以下の関数をインポートして使用する:

  from update.economy import eco_get, eco_add, eco_remove, eco_has, eco_settings

コマンド（!eco が基礎）:
  !eco [@user]              — 所持コイン確認（!eco balance と同じ）
  !eco pay @user <額>       — ユーザー間送金
  !eco top                  — 富豪ランキング
  !eco daily                — デイリーボーナス
  !eco stats [@user]        — 詳細統計
  管理者のみ:
  !eco give @user <額>      — コイン付与
  !eco take @user <額>      — コイン没収
  !eco reset [@user]        — データリセット
  !eco set daily <額>       — デイリーボーナス額を設定
  !eco set start <額>       — 初期残高を設定
  !eco migrate              — BJ残高を economy に移行（初回のみ）
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic

ECO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "economy.json")
BJ_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blackjack_data.json")
JST      = timezone(timedelta(hours=9))

DEFAULT_SETTINGS = {
    "daily_bonus":    100,
    "start_balance":  1000,
    "transfer_fee":   0,    # 送金手数料率（0〜50 %）
}


# ══════════════════════════════════════════════════════════════════
# 内部データ操作（Cog 外から呼ばれる共有関数）
# ══════════════════════════════════════════════════════════════════
def _load() -> dict:
    return read_json_or_bak(ECO_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(ECO_PATH, data, indent=2)

def _guild(data: dict, guild_id: int) -> dict:
    gid = str(guild_id)
    data.setdefault(gid, {"settings": dict(DEFAULT_SETTINGS), "users": {}})
    data[gid].setdefault("settings", dict(DEFAULT_SETTINGS))
    data[gid].setdefault("users", {})
    return data[gid]

def _new_user(start: int) -> dict:
    return {
        "balance":           start,
        "last_daily":        None,
        "total_earned":      start,
        "total_spent":       0,
        "transaction_count": 0,
    }

def _ensure_user(gdata: dict, user_id: int) -> dict:
    uid = str(user_id)
    if uid not in gdata["users"]:
        start = gdata["settings"]["start_balance"]
        gdata["users"][uid] = _new_user(start)
    return gdata["users"][uid]

def _now_jst() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")

def _today_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d")


# ══════════════════════════════════════════════════════════════════
# 公開 API（他のミニゲームが import して使用する）
# ══════════════════════════════════════════════════════════════════
def eco_get(guild_id: int, user_id: int) -> int:
    """ユーザーの残高を返す（存在しない場合は初期残高で作成）"""
    data  = _load()
    gdata = _guild(data, guild_id)
    udata = _ensure_user(gdata, user_id)
    _save(data)
    return udata["balance"]

def eco_add(guild_id: int, user_id: int, amount: int) -> int:
    """コインを追加し、新しい残高を返す"""
    if amount < 0:
        raise ValueError("eco_add: amount must be non-negative")
    data  = _load()
    gdata = _guild(data, guild_id)
    udata = _ensure_user(gdata, user_id)
    udata["balance"]           += amount
    udata["total_earned"]      += amount
    udata["transaction_count"] += 1
    _save(data)
    return udata["balance"]

def eco_remove(guild_id: int, user_id: int, amount: int) -> tuple[bool, int]:
    """
    コインを減らす。
    返り値: (成功したか, 新しい残高)
    残高不足の場合は False を返し残高を変更しない。
    """
    if amount < 0:
        raise ValueError("eco_remove: amount must be non-negative")
    data  = _load()
    gdata = _guild(data, guild_id)
    udata = _ensure_user(gdata, user_id)
    if udata["balance"] < amount:
        _save(data)
        return False, udata["balance"]
    udata["balance"]           -= amount
    udata["total_spent"]       += amount
    udata["transaction_count"] += 1
    _save(data)
    return True, udata["balance"]

def eco_has(guild_id: int, user_id: int, amount: int) -> bool:
    """指定額のコインを持っているか確認する"""
    return eco_get(guild_id, user_id) >= amount

def eco_transfer(guild_id: int, from_id: int, to_id: int, amount: int) -> tuple[bool, str]:
    """
    ユーザー間送金。
    返り値: (成功したか, メッセージ)
    """
    if amount <= 0:
        return False, "1コイン以上を指定してください。"
    data    = _load()
    gdata   = _guild(data, guild_id)
    from_ud = _ensure_user(gdata, from_id)
    to_ud   = _ensure_user(gdata, to_id)
    if from_ud["balance"] < amount:
        _save(data)
        return False, f"コインが足りません（残高: {from_ud['balance']}コイン）"
    from_ud["balance"]           -= amount
    from_ud["total_spent"]       += amount
    from_ud["transaction_count"] += 1
    to_ud["balance"]             += amount
    to_ud["total_earned"]        += amount
    to_ud["transaction_count"]   += 1
    _save(data)
    return True, f"送金完了"

def eco_settings(guild_id: int) -> dict:
    """サーバーの economy 設定を返す"""
    data  = _load()
    gdata = _guild(data, guild_id)
    return dict(gdata["settings"])


# ══════════════════════════════════════════════════════════════════
# Cog（ユーザー向けコマンド群）
# ══════════════════════════════════════════════════════════════════
class Economy(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── !eco — 残高表示（引数なしまたは @user）──────────────────
    @commands.group(name="eco", invoke_without_command=True)
    async def eco(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        await self._show_balance(ctx, target)

    async def _show_balance(self, ctx: commands.Context, target: discord.Member) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        udata = _ensure_user(gdata, target.id)
        _save(data)

        bal      = udata["balance"]
        earned   = udata["total_earned"]
        spent    = udata["total_spent"]
        profit   = earned - spent - gdata["settings"]["start_balance"]
        sign     = "+" if profit >= 0 else ""
        filled   = min(10, bal // 100)
        bar      = "🟡" * filled + "⬜" * (10 - filled)

        embed = discord.Embed(
            title=f"💰 {target.display_name} の所持コイン",
            color=discord.Color.gold(),
        )
        embed.add_field(name="残高",   value=f"**{bal:,}コイン**\n`{bar}`", inline=False)
        embed.add_field(name="累計獲得", value=f"{earned:,}コイン", inline=True)
        embed.add_field(name="累計使用", value=f"{spent:,}コイン",  inline=True)
        embed.add_field(name="純損益",  value=f"**{sign}{profit:,}コイン**", inline=True)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text=_now_jst() + " JST  |  Akril 共通通貨")
        await ctx.send(embed=embed)

    # ── balance ───────────────────────────────────────────────────
    @eco.command(name="balance", aliases=["bal", "b"])
    async def eco_balance(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        await self._show_balance(ctx, target)

    # ── pay ───────────────────────────────────────────────────────
    @eco.command(name="pay", aliases=["send", "transfer"])
    async def eco_pay(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        """ユーザーにコインを送金する（手数料が設定されている場合は受取額から差し引き）"""
        if member.id == ctx.author.id:
            await ctx.send(embed=self._e("❌ 自己送金不可", "自分自身には送金できません。", discord.Color.red()))
            return
        if member.bot:
            await ctx.send(embed=self._e("❌ Bot不可", "botにはコインを送れません。", discord.Color.red()))
            return
        if amount <= 0:
            await ctx.send(embed=self._e("❌", "1以上の金額を指定してください。", discord.Color.red()))
            return

        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        fee_rate = gdata["settings"].get("transfer_fee", 0) / 100
        fee      = int(amount * fee_rate)
        received = amount - fee   # 受取人は手数料分を引いた額を受け取る

        if not eco_has(ctx.guild.id, ctx.author.id, amount):
            bal = eco_get(ctx.guild.id, ctx.author.id)
            await ctx.send(embed=self._e("❌ コイン不足",
                f"必要: **{amount:,}コイン**\n残高: {bal:,}コイン",
                discord.Color.red()))
            return

        # 送金処理（受取額を送信）
        eco_remove(ctx.guild.id, ctx.author.id, amount)
        eco_add(ctx.guild.id, member.id, received)

        sender_bal = eco_get(ctx.guild.id, ctx.author.id)
        recv_bal   = eco_get(ctx.guild.id, member.id)
        embed = discord.Embed(
            title="✅ 送金完了",
            color=discord.Color.green(),
        )
        embed.add_field(name="送金先",     value=member.mention,               inline=True)
        embed.add_field(name="送金額",     value=f"**{amount:,}コイン**",      inline=True)
        if fee > 0:
            embed.add_field(name="手数料",
                value=f"{fee:,}コイン ({gdata['settings'].get('transfer_fee',0)}%)",
                inline=True)
            embed.add_field(name="受取額", value=f"**{received:,}コイン**",    inline=True)
        embed.add_field(name="\u200b",     value="\u200b",                     inline=False)
        embed.add_field(name="あなたの残高",
            value=f"{sender_bal:,}コイン", inline=True)
        embed.add_field(name=f"{member.display_name} の残高",
            value=f"{recv_bal:,}コイン",  inline=True)
        embed.set_footer(text=_now_jst() + " JST")
        await ctx.send(embed=embed)

    # ── top ───────────────────────────────────────────────────────
    @eco.command(name="top", aliases=["rank", "ranking"])
    async def eco_top(self, ctx: commands.Context) -> None:
        """サーバーの富豪ランキングを表示する"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        users = gdata["users"]
        if not users:
            await ctx.send(embed=self._e("📭 データなし", "まだ誰もコインを持っていません。", discord.Color.dark_gray()))
            return

        ranked = sorted(users.items(), key=lambda x: -x[1]["balance"])[:10]
        medals = ["🥇","🥈","🥉"] + [f"**{i}.**" for i in range(4, 11)]

        # 自分の順位を計算
        my_rank = next((i+1 for i, (uid, _) in enumerate(
            sorted(users.items(), key=lambda x: -x[1]["balance"])
        ) if uid == str(ctx.author.id)), None)

        lines = []
        for i, (uid, ud) in enumerate(ranked):
            m    = ctx.guild.get_member(int(uid))
            name = m.display_name if m else f"ID:{uid}"
            mark = " ← あなた" if uid == str(ctx.author.id) else ""
            lines.append(f"{medals[i]} {name} — **{ud['balance']:,}コイン**{mark}")

        embed = discord.Embed(
            title="🏆 コイン富豪ランキング",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        if my_rank and my_rank > 10:
            my_bal = users.get(str(ctx.author.id), {}).get("balance", 0)
            embed.set_footer(text=f"あなたの順位: {my_rank}位 ({my_bal:,}コイン)  |  Akril 共通通貨")
        else:
            embed.set_footer(text=f"全{len(users)}人  |  Akril 共通通貨")
        await ctx.send(embed=embed)

    # ── daily ─────────────────────────────────────────────────────
    @eco.command(name="daily")
    async def eco_daily(self, ctx: commands.Context) -> None:
        """デイリーボーナスを受け取る（1日1回）"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        udata = _ensure_user(gdata, ctx.author.id)
        today = _today_jst()
        bonus = gdata["settings"]["daily_bonus"]

        if udata["last_daily"] == today:
            await ctx.send(embed=self._e("⏰ 受取済み",
                "今日のデイリーボーナスはすでに受け取り済みです。\n明日また来てください！",
                discord.Color.orange()))
            return

        udata["balance"]      += bonus
        udata["total_earned"] += bonus
        udata["last_daily"]    = today
        _save(data)

        # ── 実績トリガー ──────────────────────────────────────────
        try:
            from update.achievement import trigger as _ach
            await _ach(self.bot, ctx.guild.id, ctx.author.id,
                       "eco_balance", {"balance": udata["balance"]})
        except Exception:
            pass

        embed = discord.Embed(
            title="🎁 デイリーボーナス！",
            description=f"**+{bonus:,}コイン** を獲得しました！\n残高: **{udata['balance']:,}コイン**",
            color=discord.Color.green(),
        )
        embed.set_footer(text="明日また受け取れます  |  Akril 共通通貨")
        await ctx.send(embed=embed)

    # ── stats ─────────────────────────────────────────────────────
    @eco.command(name="stats")
    async def eco_stats(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        """詳細な経済統計を表示する"""
        target = member or ctx.author
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        udata  = _ensure_user(gdata, target.id)
        _save(data)

        start_bal = gdata["settings"]["start_balance"]
        bal       = udata["balance"]
        earned    = udata["total_earned"]
        spent     = udata["total_spent"]
        profit    = earned - spent - start_bal
        txn       = udata["transaction_count"]

        # 全体ランキングを計算
        all_sorted = sorted(gdata["users"].items(), key=lambda x: -x[1]["balance"])
        rank       = next((i+1 for i, (uid, _) in enumerate(all_sorted) if uid == str(target.id)), "—")

        embed = discord.Embed(
            title=f"📊 {target.display_name} の経済統計",
            color=discord.Color.gold(),
        )
        embed.add_field(name="💰 現在の残高",   value=f"**{bal:,}コイン**",          inline=True)
        embed.add_field(name="🏆 サーバー順位", value=f"**{rank}位** / {len(gdata['users'])}人", inline=True)
        embed.add_field(name="\u200b",          value="\u200b",                       inline=False)
        embed.add_field(name="📈 累計獲得",     value=f"{earned:,}コイン",            inline=True)
        embed.add_field(name="📉 累計使用",     value=f"{spent:,}コイン",             inline=True)
        sign = "+" if profit >= 0 else ""
        embed.add_field(name="💹 純損益",       value=f"**{sign}{profit:,}コイン**",  inline=True)
        embed.add_field(name="🔄 取引回数",     value=f"{txn:,}回",                   inline=True)
        embed.add_field(name="🌱 初期残高",     value=f"{start_bal:,}コイン",         inline=True)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text=_now_jst() + " JST  |  Akril 共通通貨")
        await ctx.send(embed=embed)

    # ── give（管理者）────────────────────────────────────────────
    @eco.command(name="give")
    @commands.has_permissions(administrator=True)
    async def eco_give(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        if amount <= 0:
            await ctx.send(embed=self._e("❌", "1以上の値を指定してください。", discord.Color.red())); return
        new_bal = eco_add(ctx.guild.id, member.id, amount)
        await ctx.send(embed=self._e("✅ コイン付与",
            f"{member.mention} に **{amount:,}コイン** を付与しました。\n残高: **{new_bal:,}コイン**",
            discord.Color.green()))

    # ── take（管理者）────────────────────────────────────────────
    @eco.command(name="take")
    @commands.has_permissions(administrator=True)
    async def eco_take(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        if amount <= 0:
            await ctx.send(embed=self._e("❌", "1以上の値を指定してください。", discord.Color.red())); return
        ok, new_bal = eco_remove(ctx.guild.id, member.id, amount)
        if not ok:
            cur = eco_get(ctx.guild.id, member.id)
            await ctx.send(embed=self._e("⚠️ 残高不足",
                f"{member.mention} の残高が不足しています（残高: {cur:,}コイン）。\n"
                f"全額没収するには `!eco take {member.mention} {cur}` を使用してください。",
                discord.Color.orange())); return
        await ctx.send(embed=self._e("✅ コイン没収",
            f"{member.mention} から **{amount:,}コイン** を没収しました。\n残高: **{new_bal:,}コイン**",
            discord.Color.green()))

    # ── reset（管理者）───────────────────────────────────────────
    @eco.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def eco_reset(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        start = gdata["settings"]["start_balance"]

        if member:
            gdata["users"].pop(str(member.id), None)
            _save(data)
            await ctx.send(embed=self._e("✅ リセット完了",
                f"{member.mention} のデータをリセットしました。\n初期残高: **{start:,}コイン**",
                discord.Color.green()))
        else:
            count = len(gdata["users"])
            gdata["users"] = {}
            _save(data)
            await ctx.send(embed=self._e("✅ 全データリセット",
                f"**{count}人** のコインデータをリセットしました。",
                discord.Color.green()))

    # ── set（管理者）─────────────────────────────────────────────
    @eco.command(name="set")
    @commands.has_permissions(administrator=True)
    async def eco_set(self, ctx: commands.Context, key: str, value: int) -> None:
        """
        サーバー設定を変更する。
        key: daily（デイリーボーナス額）/ start（初期残高）
        """
        key_map = {
            "daily": ("daily_bonus",   "デイリーボーナス"),
            "start": ("start_balance", "初期残高"),
            "fee":   ("transfer_fee",  "送金手数料"),
        }
        if key.lower() not in key_map:
            await ctx.send(embed=self._e("❌ 無効なキー",
                "`daily` または `start` を指定してください。", discord.Color.red())); return
        # feeは0を許可（手数料なし）、50%上限
        if key.lower() == "fee":
            if not 0 <= value <= 50:
                await ctx.send(embed=self._e("❌", "手数料は 0〜50 (%) の範囲で指定してください。", discord.Color.red())); return
        elif value <= 0:
            await ctx.send(embed=self._e("❌", "1以上の値を指定してください。", discord.Color.red())); return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        json_key, label = key_map[key.lower()]
        old = gdata["settings"].get(json_key, DEFAULT_SETTINGS[json_key])
        gdata["settings"][json_key] = value
        _save(data)
        await ctx.send(embed=self._e("✅ 設定変更",
            f"**{label}**: {old:,} → **{value:,}コイン**", discord.Color.green()))

    # ── migrate（BJ残高移行）─────────────────────────────────────
    @eco.command(name="migrate")
    @commands.has_permissions(administrator=True)
    async def eco_migrate(self, ctx: commands.Context) -> None:
        """
        ブラックジャックの残高を economy.json に移行する（初回のみ）。
        既に economy.json に残高がある場合は上乗せしない（スキップ）。
        """
        if not os.path.exists(BJ_PATH):
            await ctx.send(embed=self._e("📭 BJデータなし",
                "blackjack_data.json が見つかりません。", discord.Color.dark_gray())); return

        with open(BJ_PATH, "r", encoding="utf-8") as f:
            bj_data = json.load(f)

        gid      = str(ctx.guild.id)
        bj_guild = bj_data.get(gid, {})
        bj_users = bj_guild.get("users", {})
        if not bj_users:
            await ctx.send(embed=self._e("📭 対象なし",
                "このサーバーのBJデータが存在しません。", discord.Color.dark_gray())); return

        eco_data  = _load()
        eco_gdata = _guild(eco_data, ctx.guild.id)

        migrated = 0
        skipped  = 0
        total_coins = 0

        for uid, bj_udata in bj_users.items():
            bj_bal = bj_udata.get("balance", 0)
            if str(uid) in eco_gdata["users"]:
                skipped += 1
                continue
            eco_gdata["users"][str(uid)] = _new_user(0)
            eco_gdata["users"][str(uid)]["balance"]      = bj_bal
            eco_gdata["users"][str(uid)]["total_earned"] = bj_bal
            migrated    += 1
            total_coins += bj_bal

        _save(eco_data)

        embed = discord.Embed(
            title="✅ BJ残高移行完了",
            color=discord.Color.green(),
        )
        embed.add_field(name="移行済み",   value=f"**{migrated}人**",          inline=True)
        embed.add_field(name="スキップ",   value=f"{skipped}人（既存データあり）", inline=True)
        embed.add_field(name="移行コイン合計", value=f"**{total_coins:,}コイン**", inline=False)
        embed.add_field(
            name="次のステップ",
            value=(
                "blackjack.py を economy.py 対応版に更新してください。\n"
                "更新後は BJ の残高と eco の残高が統一されます。"
            ),
            inline=False,
        )
        embed.set_footer(text=_now_jst() + " JST  |  Akril 共通通貨移行")
        await ctx.send(embed=embed)

    # ── エラーハンドラ ────────────────────────────────────────────
    @eco.error
    async def eco_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "管理者権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.MemberNotFound):
            await ctx.send(embed=self._e("❌ ユーザーが見つかりません",
                "@メンションまたはユーザーIDで指定してください。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー",
                "`!eco` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Economy(bot))
    print("[Economy] 共通通貨システムを読み込みました")
