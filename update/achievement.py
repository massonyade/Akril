"""
Akril — 実績システム v2（条件付き自動判定）

条件タイプ一覧:
  none          — 条件なし（手動付与のみ）
  message       — 特定テキストを送信
  vc_join       — VCに参加（N回）
  vc_time       — 特定時間帯にVC参加
  blackjack_bj  — BJで自然21（N回）
  blackjack_win — BJで勝利（N回）
  blackjack_bust— BJでバースト（N回）
  kuzi          — おみくじで特定の結果（N回）
  stock_profit  — 株で最低N コイン利益
  lottery_win   — 宝くじ当選（N回）
  eco_balance   — コイン残高がN以上に達する

コマンド（!ach が基礎）:
  !ach [@user]              — 自分/ユーザーの実績一覧（進捗付き）
  !ach list                 — 全実績一覧
  管理者のみ:
  !ach add <名前> <報酬> [説明] [アイコン] — 実績を作成
  !ach setcond <ID> <タイプ> [引数...]    — 条件を設定
  !ach remove <ID>          — 実績を削除
  !ach grant @user <ID>     — 手動付与
  !ach revoke @user <ID>    — 取り消し
  !ach channel [#ch|reset]  — 通知チャンネルを設定/解除
  !ach reset [@user]        — データをリセット
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic
from update.economy import eco_add

ACH_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "achievement_data.json")
JST      = timezone(timedelta(hours=9))


# ── 条件タイプの定義 ──────────────────────────────────────────────
COND_TYPES = {
    "none":           "条件なし（手動付与のみ）",
    "message":        "特定テキスト送信",
    "vc_join":        "VC参加（N回）",
    "vc_time":        "特定時間帯にVC参加",
    "blackjack_bj":   "BJで自然21（N回）",
    "blackjack_win":  "BJで勝利（N回）",
    "blackjack_bust": "BJでバースト（N回）",
    "kuzi":           "おみくじで特定の結果（N回）",
    "stock_profit":   "株で最低N コイン利益",
    "lottery_win":    "宝くじ当選（N回）",
    "eco_balance":    "コイン残高達成",
}

# 進捗カウンターを使う条件タイプ
COUNT_BASED = {"vc_join","blackjack_bj","blackjack_win","blackjack_bust","kuzi","lottery_win"}


# ── データ読み書き ─────────────────────────────────────────────────
def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")

def _load() -> dict:
    return read_json_or_bak(ACH_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(ACH_PATH, data, indent=2)

def _guild(data: dict, gid: int) -> dict:
    g = str(gid)
    data.setdefault(g, {
        "notify_channel": None,
        "achievements":   {},
        "user_ach":       {},
        "user_progress":  {},
        "next_id":        1,
    })
    for k,v in [("notify_channel",None),("achievements",{}),
                ("user_ach",{}),("user_progress",{}),("next_id",1)]:
        data[g].setdefault(k, v)
    return data[g]

def _has(gdata: dict, uid: int, ach_id: str) -> bool:
    return ach_id in gdata["user_ach"].get(str(uid), [])

def _progress(gdata: dict, uid: int, ach_id: str) -> dict:
    return gdata["user_progress"].get(str(uid), {}).get(str(ach_id), {})

def _set_progress(gdata: dict, uid: int, ach_id: str, prog: dict) -> None:
    gdata["user_progress"].setdefault(str(uid), {})
    gdata["user_progress"][str(uid)][str(ach_id)] = prog


# ── 条件評価エンジン ──────────────────────────────────────────────
def _check(
    ach:        dict,
    event_type: str,
    event_data: dict,
    cur_prog:   dict,
) -> tuple[bool, dict]:
    """
    条件を評価して (達成したか, 更新後のprogress) を返す。
    """
    cond   = ach.get("condition", {"type": "none", "params": {}})
    ct     = cond.get("type", "none")
    params = cond.get("params", {})
    prog   = dict(cur_prog)

    # 条件なし・手動は自動達成しない
    if ct in ("none", "manual") or ct != event_type:
        return False, prog

    # ── message ────────────────────────────────────────────────────
    if ct == "message":
        required = params.get("text", "").lower()
        ch_id    = params.get("channel_id")
        if not required:
            return False, prog
        if required not in event_data.get("text", "").lower():
            return False, prog
        if ch_id and str(event_data.get("channel_id","")) != str(ch_id):
            return False, prog
        return True, prog

    # ── vc_join ────────────────────────────────────────────────────
    if ct == "vc_join":
        required       = max(1, int(params.get("count", 1)))
        prog["count"]  = prog.get("count", 0) + 1
        return prog["count"] >= required, prog

    # ── vc_time ────────────────────────────────────────────────────
    if ct == "vc_time":
        required_hour = int(params.get("hour", 0))
        event_hour    = int(event_data.get("hour", -1))
        return event_hour == required_hour, prog

    # ── blackjack 系 ───────────────────────────────────────────────
    if ct in ("blackjack_bj", "blackjack_win", "blackjack_bust"):
        required       = max(1, int(params.get("count", 1)))
        prog["count"]  = prog.get("count", 0) + 1
        return prog["count"] >= required, prog

    # ── kuzi ───────────────────────────────────────────────────────
    if ct == "kuzi":
        required_result = params.get("result", "大吉")
        required_count  = max(1, int(params.get("count", 1)))
        if event_data.get("result", "") != required_result:
            return False, prog
        prog["count"] = prog.get("count", 0) + 1
        return prog["count"] >= required_count, prog

    # ── stock_profit ───────────────────────────────────────────────
    if ct == "stock_profit":
        required = int(params.get("amount", 0))
        profit   = int(event_data.get("profit", 0))
        return profit >= required, prog

    # ── lottery_win ────────────────────────────────────────────────
    if ct == "lottery_win":
        required       = max(1, int(params.get("count", 1)))
        prog["count"]  = prog.get("count", 0) + 1
        return prog["count"] >= required, prog

    # ── eco_balance ────────────────────────────────────────────────
    if ct == "eco_balance":
        required = int(params.get("amount", 0))
        balance  = int(event_data.get("balance", 0))
        return balance >= required, prog

    return False, prog


def _cond_summary(ach: dict, cur_prog: dict) -> str:
    """条件の説明文と進捗を返す"""
    cond   = ach.get("condition", {"type":"none","params":{}})
    ct     = cond.get("type","none")
    params = cond.get("params",{})

    if ct == "none":    return "手動付与のみ"
    if ct == "message":
        ch = f"（ch:{params['channel_id']}）" if params.get("channel_id") else ""
        return f"「{params.get('text','')}」を送信{ch}"
    if ct == "vc_join":
        req = params.get("count",1)
        cur = cur_prog.get("count",0)
        return f"VC参加 {cur}/{req}回"
    if ct == "vc_time":
        return f"{params.get('hour',0)}時台にVC参加"
    if ct in ("blackjack_bj","blackjack_win","blackjack_bust"):
        req = params.get("count",1)
        cur = cur_prog.get("count",0)
        label = {"blackjack_bj":"BJ自然21","blackjack_win":"BJ勝利","blackjack_bust":"BJバースト"}[ct]
        return f"{label} {cur}/{req}回"
    if ct == "kuzi":
        req = params.get("count",1)
        cur = cur_prog.get("count",0)
        return f"おみくじ「{params.get('result','大吉')}」{cur}/{req}回"
    if ct == "stock_profit":
        return f"株で{params.get('amount',0):,}コイン以上利益"
    if ct == "lottery_win":
        req = params.get("count",1)
        cur = cur_prog.get("count",0)
        return f"宝くじ当選 {cur}/{req}回"
    if ct == "eco_balance":
        return f"コイン残高{params.get('amount',0):,}以上を達成"
    return "不明"


# ── 通知送信 ──────────────────────────────────────────────────────
async def _notify(
    bot:      commands.Bot,
    guild_id: int,
    user_id:  int,
    ach_id:   str,
    gdata:    dict,
) -> None:
    ach    = gdata["achievements"].get(str(ach_id), {})
    guild  = bot.get_guild(guild_id)
    if not guild: return
    member = guild.get_member(user_id)
    reward = ach.get("reward", 0)
    icon   = ach.get("icon", "🏆")

    embed = discord.Embed(
        title=f"{icon} 実績を解除！",
        description=f"**{ach.get('name','不明')}**",
        color=discord.Color.gold(),
    )
    if ach.get("description"):
        embed.add_field(name="説明",   value=ach["description"],         inline=False)
    if reward > 0:
        embed.add_field(name="報酬",   value=f"**{reward:,}コイン** 獲得！", inline=True)
    if member:
        embed.add_field(name="達成者", value=member.mention,             inline=True)
    embed.set_footer(text=_now() + " JST  |  Akril 実績システム v2")

    notify_id = gdata.get("notify_channel")
    ch = guild.get_channel(int(notify_id)) if notify_id else None
    if not ch:
        ch = next((c for c in guild.text_channels
                   if c.permissions_for(guild.me).send_messages), None)
    if ch:
        try:
            await ch.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass


# ══════════════════════════════════════════════════════════════════
# 公開 API — 他モジュールからインポートして使用
# ══════════════════════════════════════════════════════════════════
async def trigger(
    bot:        commands.Bot,
    guild_id:   int,
    user_id:    int,
    event_type: str,
    event_data: dict[str, Any] | None = None,
) -> list[str]:
    """
    イベント発生時に呼び出す。条件を満たした実績を自動付与し付与IDリストを返す。

    使い方（他モジュールから）:
      from update.achievement import trigger as ach_trigger
      await ach_trigger(self.bot, ctx.guild.id, ctx.author.id, "blackjack_bj")
      await ach_trigger(self.bot, guild_id, user_id, "kuzi", {"result": "大吉"})
      await ach_trigger(self.bot, guild_id, user_id, "stock_profit", {"profit": 3000})
    """
    if event_data is None:
        event_data = {}

    data    = _load()
    gdata   = _guild(data, guild_id)
    granted: list[str] = []

    for ach_id, ach in gdata["achievements"].items():
        if _has(gdata, user_id, ach_id):
            continue  # 取得済み

        cur_prog                 = _progress(gdata, user_id, ach_id)
        satisfied, new_prog      = _check(ach, event_type, event_data, cur_prog)

        # 進捗を更新
        if new_prog != cur_prog:
            _set_progress(gdata, user_id, ach_id, new_prog)

        if satisfied:
            uid = str(user_id)
            gdata["user_ach"].setdefault(uid, [])
            gdata["user_ach"][uid].append(ach_id)
            # コイン報酬
            if ach.get("reward", 0) > 0:
                eco_add(guild_id, user_id, ach["reward"])
            granted.append(ach_id)

    _save(data)

    # 通知（付与された実績ごと）
    for ach_id in granted:
        await _notify(bot, guild_id, user_id, ach_id, gdata)

    return granted


# 後方互換性のため残す
async def grant_achievement(
    bot: commands.Bot, guild_id: int, user_id: int, ach_id: str
) -> bool:
    data  = _load()
    gdata = _guild(data, guild_id)
    if _has(gdata, user_id, ach_id) or ach_id not in gdata["achievements"]:
        return False
    uid = str(user_id)
    gdata["user_ach"].setdefault(uid, [])
    gdata["user_ach"][uid].append(ach_id)
    ach = gdata["achievements"][ach_id]
    if ach.get("reward", 0) > 0:
        eco_add(guild_id, user_id, ach["reward"])
    _save(data)
    await _notify(bot, guild_id, user_id, ach_id, gdata)
    return True


# ══════════════════════════════════════════════════════════════════
# Cog（コマンド + 自動イベント検知）
# ══════════════════════════════════════════════════════════════════
class Achievement(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── on_message: メッセージ条件 ────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild or not message.content:
            return
        await trigger(self.bot, message.guild.id, message.author.id, "message", {
            "text":       message.content,
            "channel_id": message.channel.id,
        })

    # ── on_voice_state_update: VC参加/時間帯条件 ──────────────────
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member,
        before: discord.VoiceState, after: discord.VoiceState,
    ) -> None:
        if member.bot or not member.guild:
            return
        if after.channel and not before.channel:   # VCに新規参加
            hour = datetime.now(JST).hour
            await trigger(self.bot, member.guild.id, member.id, "vc_join")
            await trigger(self.bot, member.guild.id, member.id, "vc_time", {"hour": hour})

    # ── !ach ──────────────────────────────────────────────────────
    @commands.group(name="ach", invoke_without_command=True)
    async def ach(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        earned = gdata["user_ach"].get(str(target.id), [])
        total  = len(gdata["achievements"])

        if not gdata["achievements"]:
            await ctx.send(embed=self._e("🏆 実績システム",
                "まだ実績がありません。`!ach add <名前> <報酬>` で作成してください（管理者のみ）。",
                discord.Color.blurple()))
            return

        embed = discord.Embed(
            title=f"🏆 {target.display_name} の実績",
            description=f"**{len(earned)}/{total}** 個達成",
            color=discord.Color.gold(),
        )
        is_self   = (target.id == ctx.author.id)
        is_admin  = ctx.author.guild_permissions.administrator
        for aid, ach in gdata["achievements"].items():
            got    = aid in earned
            hidden = ach.get("hidden", False)
            if hidden and not got and not is_admin:
                embed.add_field(
                    name="🔒 ???",
                    value="隠し実績 — 達成すると詳細が解放されます",
                    inline=True,
                )
                continue
            icon     = ach.get("icon", "🏆")
            cur_prog = _progress(gdata, target.id, aid)
            cond_str = _cond_summary(ach, cur_prog)
            secret   = " 🔒" if hidden else ""
            embed.add_field(
                name=f"{'✅' if got else '⬜'} {icon} {ach['name']} [{aid}]{secret}",
                value=(
                    f"📋 {ach.get('description','')}\n"
                    f"🎯 {cond_str}\n"
                    f"💰 報酬: {ach.get('reward',0):,}コイン"
                ),
                inline=True,
            )
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text="Akril 実績システム v2")
        await ctx.send(embed=embed)

    # ── !ach list ──────────────────────────────────────────────────
    @ach.command(name="list")
    async def ach_list(self, ctx: commands.Context) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        achs  = gdata["achievements"]
        if not achs:
            await ctx.send(embed=self._e("📭 実績なし","まだ作成されていません。",discord.Color.dark_gray())); return

        embed = discord.Embed(title=f"🏆 実績一覧（{len(achs)}個）", color=discord.Color.gold())
        is_admin = ctx.author.guild_permissions.administrator
        hidden_count = sum(1 for a in achs.values() if a.get("hidden", False))
        for aid, ach in achs.items():
            hidden = ach.get("hidden", False)
            if hidden and not is_admin:
                continue
            earned_count = sum(1 for ul in gdata["user_ach"].values() if aid in ul)
            cond_str     = _cond_summary(ach, {})
            secret_label = " 🔒 隠し実績" if hidden else ""
            embed.add_field(
                name=f"[{aid}] {ach.get('icon','🏆')} {ach['name']}{secret_label}",
                value=(
                    f"📋 {ach.get('description','説明なし')}\n"
                    f"🎯 条件: {cond_str}\n"
                    f"💰 {ach.get('reward',0):,}コイン  👥 {earned_count}人達成"
                ),
                inline=False,
            )
        footer = "Akril 実績システム v2"
        if hidden_count > 0 and not is_admin:
            footer = f"他に隠し実績が {hidden_count}個 あります  |  " + footer
        embed.set_footer(text=footer)
        await ctx.send(embed=embed)

    # ── !ach add ───────────────────────────────────────────────────
    @ach.command(name="add")
    @commands.has_permissions(administrator=True)
    async def ach_add(self, ctx, name: str, reward: int,
                      desc: str="説明なし", icon: str="🏆") -> None:
        if reward < 0:
            await ctx.send(embed=self._e("❌","報酬は0以上を指定してください。",discord.Color.red())); return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        aid   = str(gdata["next_id"]); gdata["next_id"] += 1
        gdata["achievements"][aid] = {
            "name": name, "reward": reward, "description": desc, "icon": icon,
            "condition": {"type": "none", "params": {}},
            "hidden": False,
        }
        _save(data)
        embed = discord.Embed(title=f"✅ [{aid}] {icon} {name} を作成", color=discord.Color.green())
        embed.add_field(name="報酬", value=f"{reward:,}コイン", inline=True)
        embed.add_field(name="条件", value="未設定（手動付与のみ）", inline=True)
        embed.add_field(name="次のステップ",
            value=(
                f"`!ach setcond {aid} blackjack_bj 5` — BJで自然21を5回で達成\n"
                f"`!ach setcond {aid} message テキスト` — 特定テキスト送信\n"
                f"`!ach setcond {aid} none` — 条件なし（手動付与のみ）に戻す\n"
                "詳細: `!ach condhelp`"
            ),
            inline=False)
        await ctx.send(embed=embed)

    # ── !ach setcond ───────────────────────────────────────────────
    @ach.command(name="sethidden")
    @commands.has_permissions(administrator=True)
    async def ach_sethidden(self, ctx, ach_id: str, mode: str) -> None:
        """
        実績を隠し実績に設定する（管理者のみ）。
        mode: on（隠す）/ off（公開）

        隠し実績の動作:
          - !ach list: 管理者以外には表示されない（件数のみ表示）
          - !ach:      未達成時は「🔒 ???」として表示
          - 達成後:    通常通り表示（達成者のみ詳細が見える）
        """
        if mode.lower() not in ("on", "off"):
            await ctx.send(embed=self._e("❌", "`on` または `off` を指定してください。", discord.Color.red()))
            return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        ach   = gdata["achievements"].get(str(ach_id))
        if not ach:
            await ctx.send(embed=self._e("❌", f"ID `{ach_id}` の実績が見つかりません。", discord.Color.red()))
            return
        ach["hidden"] = (mode.lower() == "on")
        _save(data)
        status = "🔒 隠し実績" if ach["hidden"] else "公開実績"
        embed = discord.Embed(
            title=f"✅ [{ach_id}] {ach.get('icon','🏆')} {ach['name']}",
            description=f"**{status}** に設定しました。",
            color=discord.Color.green(),
        )
        if ach["hidden"]:
            embed.add_field(name="動作", value=(
                "管理者以外の !ach list: 非表示（件数のみ）\n"
                "未達成の !ach: ??? として表示\n"
                "達成後: 通常通り表示"
            ), inline=False)

    @ach.command(name="setcond")
    @commands.has_permissions(administrator=True)
    async def ach_setcond(self, ctx, ach_id: str, cond_type: str, *, args: str = "") -> None:
        """
        実績の達成条件を設定する。

        使い方:
          !ach setcond <ID> none
          !ach setcond <ID> message <テキスト> [channel_id]
          !ach setcond <ID> vc_join [回数]
          !ach setcond <ID> vc_time <時間(0-23)>
          !ach setcond <ID> blackjack_bj [回数]
          !ach setcond <ID> blackjack_win [回数]
          !ach setcond <ID> blackjack_bust [回数]
          !ach setcond <ID> kuzi <結果名> [回数]
          !ach setcond <ID> stock_profit <最低利益コイン>
          !ach setcond <ID> lottery_win [回数]
          !ach setcond <ID> eco_balance <残高>
        """
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        ach   = gdata["achievements"].get(str(ach_id))
        if not ach:
            await ctx.send(embed=self._e("❌",f"ID `{ach_id}` の実績が見つかりません。",discord.Color.red())); return

        ct     = cond_type.lower()
        argv   = args.split() if args else []
        params: dict = {}

        if ct not in COND_TYPES:
            await ctx.send(embed=self._e("❌ 不明な条件タイプ",
                "使用可能: " + " / ".join(f"`{k}`" for k in COND_TYPES),
                discord.Color.red())); return

        try:
            if ct == "none":
                params = {}
            elif ct == "message":
                if not argv:
                    raise ValueError("テキストを指定してください")
                params = {"text": argv[0]}
                if len(argv) > 1 and argv[1].isdigit():
                    params["channel_id"] = int(argv[1])
            elif ct == "vc_join":
                params = {"count": int(argv[0]) if argv else 1}
            elif ct == "vc_time":
                if not argv: raise ValueError("時間(0〜23)を指定してください")
                h = int(argv[0])
                if not 0 <= h <= 23: raise ValueError("0〜23の範囲で指定してください")
                params = {"hour": h}
            elif ct in ("blackjack_bj","blackjack_win","blackjack_bust"):
                params = {"count": int(argv[0]) if argv else 1}
            elif ct == "kuzi":
                if not argv: raise ValueError("おみくじの結果名を指定してください (例: 大吉)")
                params = {"result": argv[0], "count": int(argv[1]) if len(argv)>1 else 1}
            elif ct == "stock_profit":
                if not argv: raise ValueError("最低利益額を指定してください")
                params = {"amount": int(argv[0])}
            elif ct == "lottery_win":
                params = {"count": int(argv[0]) if argv else 1}
            elif ct == "eco_balance":
                if not argv: raise ValueError("残高額を指定してください")
                params = {"amount": int(argv[0])}
        except ValueError as e:
            await ctx.send(embed=self._e("❌ 引数エラー",str(e),discord.Color.red())); return

        ach["condition"] = {"type": ct, "params": params}
        _save(data)

        cond_str = _cond_summary(ach, {})
        embed = discord.Embed(
            title=f"✅ [{ach_id}] {ach.get('icon','🏆')} {ach['name']} — 条件を設定",
            color=discord.Color.green(),
        )
        embed.add_field(name="条件タイプ", value=COND_TYPES.get(ct, ct), inline=True)
        embed.add_field(name="条件詳細",   value=cond_str,              inline=True)
        embed.add_field(name="パラメータ", value=str(params),           inline=False)
        embed.set_footer(text="Akril 実績システム v2")
        await ctx.send(embed=embed)

    # ── !ach condhelp ──────────────────────────────────────────────
    @ach.command(name="condhelp")
    async def ach_condhelp(self, ctx) -> None:
        """条件タイプの使い方一覧を表示する"""
        embed = discord.Embed(title="🎯 実績条件タイプ一覧", color=discord.Color.blurple())
        examples = {
            "none":           "条件なし（手動付与のみ）",
            "message":        "`!ach setcond 1 message おはよう` — 「おはよう」を含むメッセージ送信",
            "vc_join":        "`!ach setcond 1 vc_join 10` — VCに10回参加",
            "vc_time":        "`!ach setcond 1 vc_time 3` — 深夜3時台にVC参加",
            "blackjack_bj":   "`!ach setcond 1 blackjack_bj 1` — BJで自然21を1回",
            "blackjack_win":  "`!ach setcond 1 blackjack_win 100` — BJで100回勝利",
            "blackjack_bust": "`!ach setcond 1 blackjack_bust 50` — BJで50回バースト",
            "kuzi":           "`!ach setcond 1 kuzi 大吉 3` — おみくじで大吉を3回",
            "stock_profit":   "`!ach setcond 1 stock_profit 5000` — 株1取引で5000コイン以上利益",
            "lottery_win":    "`!ach setcond 1 lottery_win 5` — 宝くじに5回当選",
            "eco_balance":    "`!ach setcond 1 eco_balance 100000` — 残高10万コイン達成",
        }
        for ct, ex in examples.items():
            embed.add_field(name=f"`{ct}`", value=ex, inline=False)
        embed.set_footer(text="Akril 実績システム v2")
        await ctx.send(embed=embed)

    # ── !ach remove / grant / revoke / channel / reset ────────────
    @ach.command(name="remove")
    @commands.has_permissions(administrator=True)
    async def ach_remove(self, ctx, ach_id: str) -> None:
        data  = _load(); gdata = _guild(data, ctx.guild.id)
        if ach_id not in gdata["achievements"]:
            await ctx.send(embed=self._e("❌","見つかりません。",discord.Color.red())); return
        name = gdata["achievements"][ach_id]["name"]
        del gdata["achievements"][ach_id]
        for ul in gdata["user_ach"].values():
            if ach_id in ul: ul.remove(ach_id)
        _save(data)
        await ctx.send(embed=self._e("✅ 実績を削除",f"**{name}** を削除しました。",discord.Color.green()))

    @ach.command(name="grant")
    @commands.has_permissions(administrator=True)
    async def ach_grant(self, ctx, member: discord.Member, ach_id: str) -> None:
        data  = _load(); gdata = _guild(data, ctx.guild.id)
        if ach_id not in gdata["achievements"]:
            await ctx.send(embed=self._e("❌","見つかりません。",discord.Color.red())); return
        if _has(gdata, member.id, ach_id):
            await ctx.send(embed=self._e("⚠️ 取得済み",f"{member.mention} はすでに持っています。",discord.Color.orange())); return
        ok = await grant_achievement(self.bot, ctx.guild.id, member.id, ach_id)
        if ok:
            ach = gdata["achievements"][ach_id]
            await ctx.send(embed=self._e("✅ 付与",
                f"{member.mention} に **{ach.get('icon','🏆')} {ach['name']}** を付与しました。",
                discord.Color.green()))

    @ach.command(name="revoke")
    @commands.has_permissions(administrator=True)
    async def ach_revoke(self, ctx, member: discord.Member, ach_id: str) -> None:
        data  = _load(); gdata = _guild(data, ctx.guild.id)
        if not _has(gdata, member.id, ach_id):
            await ctx.send(embed=self._e("⚠️","持っていません。",discord.Color.orange())); return
        gdata["user_ach"][str(member.id)].remove(ach_id)
        _save(data)
        ach = gdata["achievements"].get(ach_id, {})
        await ctx.send(embed=self._e("✅ 取り消し",
            f"{member.mention} から **{ach.get('name','不明')}** を取り消しました。",discord.Color.green()))

    @ach.command(name="channel")
    @commands.has_permissions(administrator=True)
    async def ach_channel(self, ctx, ch: discord.TextChannel | str | None = None) -> None:
        data  = _load(); gdata = _guild(data, ctx.guild.id)
        if isinstance(ch, str) and ch.lower() == "reset":
            gdata["notify_channel"] = None; _save(data)
            await ctx.send(embed=self._e("✅ 解除","実行したチャンネルに通知します。",discord.Color.green())); return
        target = ch or ctx.channel
        if isinstance(target, discord.TextChannel):
            gdata["notify_channel"] = target.id; _save(data)
            await ctx.send(embed=self._e("✅ 通知チャンネル設定",
                f"実績通知を {target.mention} に送信します。",discord.Color.green()))

    @ach.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def ach_reset(self, ctx, member: discord.Member | None = None) -> None:
        data  = _load(); gdata = _guild(data, ctx.guild.id)
        if member:
            gdata["user_ach"].pop(str(member.id), None)
            gdata["user_progress"].pop(str(member.id), None)
            _save(data)
            await ctx.send(embed=self._e("✅",f"{member.mention} の実績をリセットしました。",discord.Color.green()))
        else:
            gdata["user_ach"] = {}; gdata["user_progress"] = {}; _save(data)
            await ctx.send(embed=self._e("✅","全員の実績をリセットしました。",discord.Color.green()))

    @ach.error
    async def ach_error(self, ctx, error) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒","管理者権限が必要です。",discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌","引数エラー。`!ach condhelp` で条件タイプを確認してください。",discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Achievement(bot))
    print("[Achievement] 実績システム v2（条件付き）を読み込みました")