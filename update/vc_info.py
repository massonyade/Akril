"""
Akril — VC情報・統計システム

on_voice_state_update でリアルタイムに参加/退出を記録し、
!vcinfo で個人の通話統計を表示する。

追跡項目:
  総通話時間 / 参加回数 / 通話開始回数（誰もいないchに入室）/
  最長セッション / 平均セッション / よく使うVC /
  よく使う時間帯 / 今月の通話時間 / 最終参加情報
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic

VCINFO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vcinfo_data.json")
JST = timezone(timedelta(hours=9))


# ── ユーティリティ ─────────────────────────────────────────────────
def _now() -> datetime:
    return datetime.now(JST)

def _ts() -> float:
    return datetime.now(timezone.utc).timestamp()

def _fmt_time(seconds: int) -> str:
    """秒数を読みやすい形式に変換"""
    if seconds <= 0:
        return "0秒"
    if seconds < 60:
        return f"{seconds}秒"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m}分 {s}秒"
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h}時間 {m}分"

def _month_key() -> str:
    return _now().strftime("%Y-%m")

def _hour_label(hour: int) -> str:
    return f"{hour}〜{hour+1}時台"


# ── データ読み書き ─────────────────────────────────────────────────
def _load() -> dict:
    return read_json_or_bak(VCINFO_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(VCINFO_PATH, data, indent=2)

def _user_data(data: dict, guild_id: int, user_id: int) -> dict:
    gid, uid = str(guild_id), str(user_id)
    data.setdefault(gid, {})
    data[gid].setdefault(uid, {
        "total_time_sec":     0,
        "join_count":         0,
        "start_count":        0,
        "longest_session":    0,
        "channel_time":       {},   # channel_id -> seconds
        "channel_names":      {},   # channel_id -> name
        "monthly_time":       {},   # "YYYY-MM" -> seconds
        "hourly_joins":       {},   # "HH" -> join count
        "last_join_ts":       None,
        "last_leave_ts":      None,
        "last_session_sec":   0,
    })
    return data[gid][uid]

def _commit(data: dict, guild_id: int, user_id: int,
            session_sec: int, ch: discord.VoiceChannel,
            was_start: bool, join_ts: float) -> None:
    """セッション終了時にデータを更新する"""
    ud = _user_data(data, guild_id, user_id)
    month = datetime.fromtimestamp(join_ts, JST).strftime("%Y-%m")
    hour  = str(datetime.fromtimestamp(join_ts, JST).hour)
    cid   = str(ch.id)

    ud["total_time_sec"]  += session_sec
    ud["longest_session"]  = max(ud["longest_session"], session_sec)
    ud["last_session_sec"] = session_sec
    ud["last_leave_ts"]    = _ts()

    ud["channel_time"][cid] = ud["channel_time"].get(cid, 0) + session_sec
    ud["channel_names"][cid] = ch.name

    ud["monthly_time"][month] = ud["monthly_time"].get(month, 0) + session_sec

    if was_start:
        ud["start_count"] += 1

    _save(data)


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class VCInfo(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # アクティブセッション: (guild_id, user_id) → {join_ts, channel, was_start}
        self._active: dict[tuple[int, int], dict] = {}

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── セッション開始 ────────────────────────────────────────────
    def _start_session(
        self, member: discord.Member, channel: discord.VoiceChannel
    ) -> None:
        key      = (member.guild.id, member.id)
        humans   = [m for m in channel.members if not m.bot]
        was_start = len(humans) <= 1   # 自分が最初の人間

        # 参加カウントと時間帯を記録
        data = _load()
        ud   = _user_data(data, member.guild.id, member.id)
        ud["join_count"] += 1
        hour = str(_now().hour)
        ud["hourly_joins"][hour] = ud["hourly_joins"].get(hour, 0) + 1
        ud["last_join_ts"] = _ts()
        _save(data)

        self._active[key] = {
            "join_ts":   _ts(),
            "channel":   channel,
            "was_start": was_start,
        }

    # ── セッション終了 ────────────────────────────────────────────
    def _end_session(self, member: discord.Member) -> None:
        key = (member.guild.id, member.id)
        sess = self._active.pop(key, None)
        if not sess:
            return
        sec = int(_ts() - sess["join_ts"])
        if sec < 5:
            return   # 5秒未満はノイズとして除外
        data = _load()
        _commit(data, member.guild.id, member.id,
                sec, sess["channel"], sess["was_start"], sess["join_ts"])

    # ── on_voice_state_update ─────────────────────────────────────
    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after:  discord.VoiceState,
    ) -> None:
        if member.bot:
            return

        joined  = after.channel  is not None
        left    = before.channel is not None
        moved   = joined and left and before.channel.id != after.channel.id
        entered = joined and not left

        if moved:
            # チャンネル移動: 旧セッション終了 → 新セッション開始
            self._end_session(member)
            self._start_session(member, after.channel)
        elif entered:
            # 新規参加
            self._start_session(member, after.channel)
        elif left and not joined:
            # 退出
            self._end_session(member)

    # ══════════════════════════════════════════════════════════════
    # !vcinfo コマンド
    # ══════════════════════════════════════════════════════════════
    @commands.command(name="vcinfo")
    async def vcinfo_cmd(
        self,
        ctx:    commands.Context,
        member: discord.Member | None = None,
    ) -> None:
        """
        VC参加統計を表示する。
        使い方: !vcinfo        → 自分の統計
                !vcinfo @user  → 指定ユーザーの統計
        """
        target = member or ctx.author
        data   = _load()
        ud     = _user_data(data, ctx.guild.id, target.id)

        # 現在のアクティブセッション
        key      = (ctx.guild.id, target.id)
        active   = self._active.get(key)
        cur_sec  = int(_ts() - active["join_ts"]) if active else 0
        total    = ud["total_time_sec"] + cur_sec

        # 今月
        month_sec = ud["monthly_time"].get(_month_key(), 0) + (cur_sec if active else 0)

        # よく使うVC (チャンネル名付き)
        ch_time = ud["channel_time"].copy()
        if active:
            cid = str(active["channel"].id)
            ch_time[cid] = ch_time.get(cid, 0) + cur_sec
            ud["channel_names"][cid] = active["channel"].name
        fav_ch_id = max(ch_time, key=ch_time.get) if ch_time else None
        fav_ch_name = ud["channel_names"].get(fav_ch_id, "不明") if fav_ch_id else "—"
        fav_ch_time = ch_time.get(fav_ch_id, 0) if fav_ch_id else 0

        # よく使う時間帯
        hourly = ud["hourly_joins"]
        if hourly:
            peak_hour = int(max(hourly, key=lambda h: hourly[h]))
            peak_label = _hour_label(peak_hour)
        else:
            peak_label = "データなし"

        # 参加回数（アクティブ中は +1 済み）
        join_count = ud["join_count"]

        # 平均セッション長
        if join_count > 0 and total > 0:
            avg_sec = total // join_count
        else:
            avg_sec = 0

        # 最終参加・最終通話時間
        last_join_str = "データなし"
        if ud["last_join_ts"]:
            dt = datetime.fromtimestamp(ud["last_join_ts"], JST)
            last_join_str = dt.strftime("%Y/%m/%d %H:%M")

        # Embed 構築
        status_icon = "🟢 通話中" if active else "⚫ オフライン"
        embed = discord.Embed(
            title=f"🎙️ {target.display_name} の通話統計",
            description=f"**{ctx.guild.name}** 内での通話データです。",
            color=discord.Color.green() if active else discord.Color.blurple(),
        )
        embed.set_thumbnail(url=target.display_avatar.url)

        # ── 通算データ ──────────────────────────────────────────────
        embed.add_field(
            name="📊 通算データ",
            value=(
                f"総通話時間: **{_fmt_time(total)}**\n"
                f"参加回数: **{join_count}回**\n"
                f"通話開始: **{ud['start_count']}回** *(誰もいないchに入室)*\n"
                f"最長セッション: **{_fmt_time(ud['longest_session'])}**\n"
                f"平均セッション: **{_fmt_time(avg_sec)}**"
            ),
            inline=False,
        )

        # ── 今月のデータ ────────────────────────────────────────────
        embed.add_field(
            name=f"📅 今月（{_month_key()}）",
            value=(
                f"通話時間: **{_fmt_time(month_sec)}**"
            ),
            inline=True,
        )

        # ── よく使うVC ──────────────────────────────────────────────
        embed.add_field(
            name="🏆 よく使うVC",
            value=(
                f"**{fav_ch_name}**\n"
                f"合計: {_fmt_time(fav_ch_time)}"
            ),
            inline=True,
        )

        # ── よく使う時間帯 ──────────────────────────────────────────
        embed.add_field(
            name="🌙 よく使う時間帯",
            value=f"**{peak_label}**",
            inline=True,
        )

        # ── 現在の状態 ──────────────────────────────────────────────
        if active:
            embed.add_field(
                name="🔴 現在",
                value=(
                    f"**{active['channel'].name}** で通話中\n"
                    f"経過: {_fmt_time(cur_sec)}"
                ),
                inline=True,
            )
        else:
            embed.add_field(
                name="⚫ 現在",
                value="通話していません",
                inline=True,
            )

        # ── 最終参加 ────────────────────────────────────────────────
        embed.add_field(
            name="🕐 最終参加",
            value=(
                f"{last_join_str}\n"
                f"通話時間: {_fmt_time(ud['last_session_sec'])}"
            ),
            inline=True,
        )

        # ── チャンネル別ランキング（上位3件）──────────────────────────
        if ch_time:
            top3 = sorted(ch_time.items(), key=lambda x: -x[1])[:3]
            rank_lines = []
            medals = ["🥇", "🥈", "🥉"]
            for i, (cid, sec) in enumerate(top3):
                cname = ud["channel_names"].get(cid, f"ID:{cid}")
                rank_lines.append(f"{medals[i]} {cname}: {_fmt_time(sec)}")
            embed.add_field(
                name="📈 通話時間ランキング（上位3ch）",
                value="\n".join(rank_lines),
                inline=False,
            )

        embed.set_footer(
            text=f"JST {_now().strftime('%Y/%m/%d %H:%M:%S')}  |  Akril VC統計"
        )
        await ctx.send(embed=embed)

    @vcinfo_cmd.error
    async def vcinfo_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MemberNotFound):
            await ctx.send(embed=self._e(
                "❌ ユーザーが見つかりません",
                "@メンションまたはユーザーIDで指定してください。",
                discord.Color.red(),
            ))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=self._e(
                "❌ 引数エラー",
                "使い方: `!vcinfo` または `!vcinfo @user`",
                discord.Color.red(),
            ))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VCInfo(bot))
    print("[VCInfo] VC情報・統計システムを読み込みました")