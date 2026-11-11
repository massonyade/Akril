"""
Akril — 統計ダッシュボード
指定チャンネルのメッセージを5分ごとに自動更新してサーバー統計を表示。
複数の埋め込みで構成し、削除されても自動で再送信。
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from update._lib import get_guild_security_settings
from utils import create_embed, read_json_or_bak, write_json_atomic

DASHBOARD_DATA_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "dashboard_data.json"
)

DISCORD_EPOCH = 1420070400000
JST = timezone(timedelta(hours=9))
UPDATE_INTERVAL = 5  # 分

# ── セキュリティトグル重み（akril_info.py と同じ定義） ────────────
_TOGGLE_WEIGHTS: dict[str, int] = {
    "invite_block": 8, "scam_filter": 8, "advanced_url": 8,
    "token_leak_block": 7, "dangerous_files": 7, "everyone_ping_block": 6,
    "dangerous_role_alert": 6, "webhook_alert": 6, "channel_nuke_alert": 6,
    "command_rate_limit": 5, "security_log_channel_id": 5,
    "dm_report_limit": 4, "honeypot_enabled": 4,
}
_VERI_SCORES = {
    discord.VerificationLevel.none: 0, discord.VerificationLevel.low: 2,
    discord.VerificationLevel.medium: 5, discord.VerificationLevel.high: 8,
    discord.VerificationLevel.highest: 12,
}
_ECF_SCORES = {
    discord.ContentFilter.disabled: 0,
    discord.ContentFilter.no_role: 1,
    discord.ContentFilter.all_members: 3,
}
_SAFETY_LABELS = [
    (90, "S"), (75, "A"), (50, "B"), (25, "C"), (0, "D")
]


# ── ヘルパー ───────────────────────────────────────────────────────
def _load() -> dict:
    return read_json_or_bak(DASHBOARD_DATA_PATH, {})


def _save(data: dict) -> None:
    write_json_atomic(DASHBOARD_DATA_PATH, data, indent=4)


# ══════════════════════════════════════════════════════════════════
# 置き去りメッセージの見分け方
#
# ダッシュボードは3通のメッセージを貼り、以降は編集で更新する。
# 貼り直しが起きたとき、**追跡から外れたまま残ってしまう**ことがあった。
# 実際にサーバーへ残っていた例: 9/5 の「参加統計」だけが残り、
# 現在の3通は 9/16 に別途貼られていた（message_ids には 9/16 の3件しか無い）。
#
# 残骸を掃除するには「これは自分が貼ったダッシュボードだ」と
# 後から見分けられる必要がある。3通のうち footer があるのは3通目だけなので、
# タイトル・フィールド名・footer のどれかで判定する。
# フィールド名は _build_embeds が付けているものと必ず一致させる。
# ══════════════════════════════════════════════════════════════════
_DASH_TITLE_MARK = "ダッシュボード"
_DASH_FOOTER_MARK = "Akril ダッシュボード"
_DASH_FIELD_MARKS = frozenset({
    "👥 メンバー", "🟢 オンライン状況",
    "📈 参加統計", "💬 活動状況", "🎭 構成",
    "🛡️ サーバー安全度", "🤖 Akril 状態", "🕐 更新情報",
})


def _is_dashboard_message(msg: discord.Message, bot: commands.Bot) -> bool:
    """自分が貼ったダッシュボードのメッセージか。"""
    if not bot.user or msg.author.id != bot.user.id:
        return False
    for e in msg.embeds:
        if e.title and _DASH_TITLE_MARK in e.title:
            return True
        if e.footer and e.footer.text and e.footer.text.startswith(_DASH_FOOTER_MARK):
            return True
        for f in e.fields:
            if f.name in _DASH_FIELD_MARKS:
                return True
    return False


def _snowflake_to_dt(snowflake: int) -> datetime:
    return datetime.fromtimestamp(
        ((snowflake >> 22) + DISCORD_EPOCH) / 1000, tz=timezone.utc
    )


def _calc_safety(guild: discord.Guild, settings: dict) -> tuple[int, str]:
    score = 0
    for key, weight in _TOGGLE_WEIGHTS.items():
        val = settings.get(key)
        if key == "security_log_channel_id":
            if val is not None:
                score += weight
        elif val:
            score += weight
    score += _VERI_SCORES.get(guild.verification_level, 0)
    score += 5 if guild.mfa_level else 0
    score += _ECF_SCORES.get(guild.explicit_content_filter, 0)
    score = min(score, 100)
    label = "D"
    for threshold, lbl in _SAFETY_LABELS:
        if score >= threshold:
            label = lbl
            break
    return score, label


def _bar(value: int, max_value: int = 100, length: int = 10) -> str:
    filled = round(value / max_value * length)
    return "█" * filled + "░" * (length - filled)


def _fmt_uptime(start: datetime) -> str:
    secs = int((datetime.now(timezone.utc) - start).total_seconds())
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m    = r // 60
    return f"{d}日 {h:02d}時間 {m:02d}分"


# ── 埋め込み生成 ───────────────────────────────────────────────────
def _build_embeds(
    guild: discord.Guild,
    bot: commands.Bot,
    settings: dict,
    today_joins: int,
    today_messages: int,
    start_time: datetime,
) -> list[discord.Embed]:

    now_jst = datetime.now(JST)

    # ── メンバー統計 ──
    humans = sum(1 for m in guild.members if not m.bot)
    bots   = sum(1 for m in guild.members if m.bot)
    online = sum(
        1 for m in guild.members
        if not m.bot and m.status == discord.Status.online
    )
    idle = sum(
        1 for m in guild.members
        if not m.bot and m.status == discord.Status.idle
    )
    dnd = sum(
        1 for m in guild.members
        if not m.bot and m.status == discord.Status.dnd
    )
    offline = humans - online - idle - dnd

    # ── 参加統計（30日平均 0.01単位）──
    since_30 = datetime.now(timezone.utc) - timedelta(days=30)
    joins_30 = sum(
        1 for m in guild.members
        if not m.bot and m.joined_at and m.joined_at >= since_30
    )
    avg_join = round(joins_30 / 30, 2)

    # ── チャンネル活動度 ──
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    active_ch = sum(
        1 for ch in guild.text_channels
        if ch.last_message_id
        and _snowflake_to_dt(ch.last_message_id) >= week_ago
    )
    total_ch = len(guild.text_channels)

    # ── セキュリティ ──
    score, grade = _calc_safety(guild, settings)
    grade_emoji = {"S": "🌟", "A": "🟢", "B": "🟡", "C": "🟠", "D": "🔴"}.get(grade, "❓")

    # ── Akril状態 ──
    ping_ms = round(bot.latency * 1000) if math.isfinite(bot.latency) else 0
    ping_emoji = "🟢" if ping_ms < 100 else "🟡" if ping_ms < 250 else "🔴"

    # ── サーバー稼働日数 ──
    age_days = (datetime.now(timezone.utc) - guild.created_at.replace(tzinfo=timezone.utc)).days

    # ════════════════════════════════════════════════════════
    # Embed 1 — サーバー概要
    # ════════════════════════════════════════════════════════
    e1 = discord.Embed(
        title=f"🏠  {guild.name}  —  ダッシュボード",
        description=(
            f"サーバーID: `{guild.id}`\n"
            f"稼働: {age_days:,} 日目　｜　"
            f"ブースト: Lv.**{guild.premium_tier}** ({guild.premium_subscription_count}件)"
        ),
        color=discord.Color.blurple(),
    )
    if guild.icon:
        e1.set_thumbnail(url=guild.icon.url)

    e1.add_field(
        name="👥 メンバー",
        value=(
            f"総数　: **{guild.member_count:,}人**\n"
            f"人間　: {humans:,}人\n"
            f"Bot　 : {bots}体"
        ),
        inline=True,
    )
    e1.add_field(
        name="🟢 オンライン状況",
        value=(
            f"🟢 オンライン : {online:,}人\n"
            f"🟡 離席中　　: {idle:,}人\n"
            f"🔴 取込み中　: {dnd:,}人\n"
            f"⚫ オフライン : {offline:,}人"
        ),
        inline=True,
    )
    e1.add_field(name="\u200b", value="\u200b", inline=True)

    # ════════════════════════════════════════════════════════
    # Embed 2 — 参加・活動統計
    # ════════════════════════════════════════════════════════
    e2 = discord.Embed(color=discord.Color.teal())

    e2.add_field(
        name="📈 参加統計",
        value=(
            f"本日の参加者　: **{today_joins}人**\n"
            f"30日平均/日　 : **{avg_join:.2f}人**\n"
            f"30日間合計　  : {joins_30}人"
        ),
        inline=True,
    )
    e2.add_field(
        name="💬 活動状況",
        value=(
            f"今日のメッセージ: **{today_messages:,}件**\n"
            f"7日アクティブch: **{active_ch} / {total_ch}**\n"
            f"総チャンネル数　: {total_ch}個"
        ),
        inline=True,
    )
    e2.add_field(
        name="🎭 構成",
        value=(
            f"ロール　: {len(guild.roles)}個\n"
            f"絵文字　: {len(guild.emojis)}個\n"
            f"スタンプ: {len(guild.stickers)}個"
        ),
        inline=True,
    )

    # ════════════════════════════════════════════════════════
    # Embed 3 — セキュリティ & Akril状態
    # ════════════════════════════════════════════════════════
    e3 = discord.Embed(color=discord.Color.dark_teal())

    e3.add_field(
        name="🛡️ サーバー安全度",
        value=(
            f"{grade_emoji} ランク **{grade}**　`[{_bar(score)}]` **{score}/100**\n"
            f"認証レベル: {guild.verification_level.name}\n"
            f"2段階認証(管理): {'有効 🔒' if guild.mfa_level else '無効 🔓'}"
        ),
        inline=False,
    )
    e3.add_field(
        name="🤖 Akril 状態",
        value=(
            f"Ping　　: {ping_emoji} **{ping_ms}ms**\n"
            f"稼働時間: **{_fmt_uptime(start_time)}**\n"
            f"稼働サーバー: {len(bot.guilds)}件"
        ),
        inline=True,
    )
    e3.add_field(
        name="🕛 更新情報",
        value=(
            f"最終更新: **{now_jst.strftime('%H:%M')}** (JST)\n"
            f"{UPDATE_INTERVAL}分ごとに自動更新\n"
            f"次回: {(now_jst + timedelta(minutes=UPDATE_INTERVAL)).strftime('%H:%M')} (JST)"
        ),
        inline=True,
    )
    e3.set_footer(text=f"Akril ダッシュボード  |  {now_jst.strftime('%Y/%m/%d')}")

    return [e1, e2, e3]


# ── Cog ───────────────────────────────────────────────────────────
class Dashboard(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot        = bot
        self.start_time = datetime.now(timezone.utc)
        # guild_id → 今日のメッセージ数（セッション内カウント）
        self._msg_count: dict[int, int] = {}
        # on_ready は再接続のたびに発火するので、掃除は1回だけにする
        self._swept_once = False
        self._update_loop.start()
        self._reset_loop.start()

    def cog_unload(self) -> None:
        self._update_loop.cancel()
        self._reset_loop.cancel()

    # ── 起動時に残骸を掃除 ────────────────────────────────────────
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """前回の稼働で置き去りになったダッシュボードを片付ける。

        通常運転では3通を編集し続けるだけなので、
        一度置き去りになった分は自力では消えない（実際に9/5の1通が残っていた）。
        起動時に一度だけ掃除すれば、再起動で自動的に消える。

        on_ready は再接続のたびに発火するため、1プロセスにつき1回に限る。
        毎回走らせると、回線が不安定なときに履歴取得を無駄に繰り返す。
        """
        if self._swept_once:
            return
        self._swept_once = True

        data = _load()
        total = 0
        for gid_str, cfg in list(data.items()):
            if not cfg.get("enabled", False):
                continue
            guild = self.bot.get_guild(int(gid_str))
            if not guild:
                continue
            ch = guild.get_channel(cfg.get("channel_id") or 0)
            if not isinstance(ch, discord.TextChannel):
                continue
            keep = set(cfg.get("message_ids") or [])
            total += await self._sweep_orphans(ch, keep)
        if total:
            print(f"[Dashboard] 起動時の掃除で合計 {total} 件を削除しました")

    # ── 今日のメッセージ数カウント ────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild or message.author.bot:
            return
        self._msg_count[message.guild.id] = (
            self._msg_count.get(message.guild.id, 0) + 1
        )

    # ── JST 00:00 にメッセージカウントをリセット ─────────────────
    from datetime import time as _time
    @tasks.loop(time=_time(hour=0, minute=0, second=0, tzinfo=JST))
    async def _reset_loop(self) -> None:
        self._msg_count.clear()

    @_reset_loop.before_loop
    async def _before_reset(self) -> None:
        await self.bot.wait_until_ready()

    # ── 5分ごとにダッシュボードを更新 ────────────────────────────
    @tasks.loop(minutes=UPDATE_INTERVAL)
    async def _update_loop(self) -> None:
        data = _load()
        for gid_str, cfg in list(data.items()):
            if not cfg.get("enabled", False):
                continue
            guild = self.bot.get_guild(int(gid_str))
            if not guild:
                continue
            await self._update_guild(guild, cfg, data)

    @_update_loop.error
    async def _update_error(self, error: Exception) -> None:
        print(f"[Dashboard] ループエラー（自動再起動）: {error}")
        self._update_loop.restart()

    @_update_loop.before_loop
    async def _before_update(self) -> None:
        await self.bot.wait_until_ready()

    async def _update_guild(self, guild: discord.Guild, cfg: dict, data: dict) -> None:
        ch_id = cfg.get("channel_id")
        if not ch_id:
            return
        channel = guild.get_channel(ch_id)
        if not isinstance(channel, discord.TextChannel):
            return

        settings = get_guild_security_settings(guild.id)

        # 今日の参加者数（JST基準）
        today_jst = datetime.now(JST).date()
        today_joins = sum(
            1 for m in guild.members
            if not m.bot
            and m.joined_at
            and m.joined_at.astimezone(JST).date() == today_jst
        )

        embeds = _build_embeds(
            guild, self.bot, settings,
            today_joins,
            self._msg_count.get(guild.id, 0),
            self.start_time,
        )

        msg_ids: list[int] = cfg.get("message_ids", [])
        gid_str = str(guild.id)

        # ── 既存メッセージの状態を確かめる ──
        # 旧実装は NotFound と HTTPException を同じ扱いにして None を入れていた。
        # HTTPException はレート制限や 5xx など**一時的な失敗**でも飛ぶので、
        # まだ存在するメッセージを「消えた」と誤判定していた。
        # すると下の貼り直しで追跡から外れ、**チャンネルに置き去りになる。**
        # これが今回の残骸の原因。判定材料が揃わないときは何もせず次の周期に回す。
        messages, sure = await self._fetch_tracked(channel, msg_ids)
        if not sure:
            print(f"[Dashboard] {guild.name}: 既存メッセージを確認できないため"
                  f"今回の更新を見送ります（次の周期で再試行）")
            return

        # 必要な数のメッセージが揃っているか確認
        if len(messages) == len(embeds) and all(m is not None for m in messages):
            # 全て編集
            try:
                for msg, emb in zip(messages, embeds):
                    await msg.edit(embed=emb)
                return
            except (discord.Forbidden, discord.HTTPException):
                pass

        # 再送信（古いメッセージを削除してから）
        for msg in messages:
            if msg:
                try:
                    await msg.delete()
                except (discord.Forbidden, discord.HTTPException):
                    pass

        new_ids: list[int] = []
        try:
            for emb in embeds:
                sent = await channel.send(embed=emb)
                new_ids.append(sent.id)
        except (discord.Forbidden, discord.HTTPException) as e:
            print(f"[Dashboard] 送信失敗 ({guild.name}): {e}")
        finally:
            # 途中で失敗しても、**送れた分は必ず記録する。**
            # 旧実装は例外時に return して new_ids を捨てていたため、
            # すでに送ったメッセージが誰にも追跡されない状態で残っていた。
            # setdefault なのは、finally の中で KeyError を出すと
            # 本来の例外が隠れてしまうため。
            data.setdefault(gid_str, dict(cfg))["message_ids"] = new_ids
            _save(data)

        # 貼り直したあとは、追跡外のダッシュボードが残っていないか掃除する
        await self._sweep_orphans(channel, set(new_ids))

    # ══════════════════════════════════════════════════════════════
    # 取得と掃除
    # ══════════════════════════════════════════════════════════════
    async def _fetch_tracked(
        self, channel: discord.TextChannel, ids: list[int]
    ) -> tuple[list[discord.Message | None], bool]:
        """追跡中のメッセージを取る。

        戻り値は (メッセージ列, 判定が信頼できるか)。
        「本当に消えている（NotFound）」と「今は確かめられない」を区別する。
        後者で貼り直すと、生きているメッセージを置き去りにしてしまう。
        """
        out: list[discord.Message | None] = []
        for mid in ids:
            try:
                out.append(await channel.fetch_message(mid))
            except discord.NotFound:
                out.append(None)          # 本当に消えている
            except discord.Forbidden:
                return out, False         # 権限が無い。触らない
            except discord.HTTPException:
                return out, False         # 一時的な失敗。消えたと決めつけない
        return out, True

    async def _sweep_orphans(
        self, channel: discord.TextChannel, keep: set[int], limit: int = 200
    ) -> int:
        """追跡していないダッシュボードの残骸を消す。削除した件数を返す。

        message_ids に載っていないものは、過去の貼り直しで置き去りになった分。
        判定は _is_dashboard_message に任せる（自分が貼ったものだけを対象にする）。
        """
        removed = 0
        try:
            async for msg in channel.history(limit=limit):
                if msg.id in keep:
                    continue
                if not _is_dashboard_message(msg, self.bot):
                    continue
                try:
                    await msg.delete()
                    removed += 1
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    pass
        except (discord.Forbidden, discord.HTTPException) as e:
            print(f"[Dashboard] 履歴を読めませんでした（#{channel.name}）: {e}")
        if removed:
            print(f"[Dashboard] 置き去りのダッシュボード {removed} 件を"
                  f"削除しました（#{channel.name}）")
        return removed

    # ── コマンド群 ─────────────────────────────────────────────────
    def _embed(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return create_embed(title, desc, color)

    @commands.group(name="dashboard", aliases=["dash"], invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def dashboard_cmd(self, ctx: commands.Context) -> None:
        data = _load()
        cfg  = data.get(str(ctx.guild.id), {})
        ch_id   = cfg.get("channel_id")
        enabled = cfg.get("enabled", False)

        await ctx.send(
            embed=self._embed(
                "📊 統計ダッシュボード — ヘルプ",
                f"**現在の状態:** {'🟢 稼働中' if enabled else '🔴 停止中'}\n"
                f"**ダッシュボードch:** {f'<#{ch_id}>' if ch_id else '未設定'}\n\n"
                "**`!dashboard setup #ch`** — ダッシュボードを設置\n"
                "**`!dashboard stop`** — ダッシュボードを停止\n"
                "**`!dashboard update`** — 今すぐ更新\n"
                "**`!dashboard clean`** — 置き去りの古いダッシュボードを削除\n"
                "**`!dashboard status`** — 現在の設定を確認\n\n"
                f"💡 {UPDATE_INTERVAL}分ごとに自動更新されます。",
                discord.Color.blurple(),
            )
        )

    @dashboard_cmd.command(name="setup")
    @commands.has_permissions(administrator=True)
    async def dash_setup(
        self, ctx: commands.Context, channel: discord.TextChannel | None = None
    ) -> None:
        """ダッシュボードを設置する"""
        target = channel or ctx.channel
        data   = _load()
        gid    = str(ctx.guild.id)

        # 古いメッセージがあれば削除
        old_cfg = data.get(gid, {})
        old_ch  = ctx.guild.get_channel(old_cfg.get("channel_id", 0))
        for mid in old_cfg.get("message_ids", []):
            if old_ch:
                try:
                    msg = await old_ch.fetch_message(mid)
                    await msg.delete()
                except (discord.NotFound, discord.HTTPException, discord.Forbidden):
                    pass

        # 追跡から外れた残骸も片付ける。
        # 旧実装は message_ids に載っているものだけ消していたため、
        # 設置しなおしても過去の置き去りは残り続けた。
        # 設置先を変える場合は、元のチャンネルと新しいチャンネルの両方を見る。
        if isinstance(old_ch, discord.TextChannel):
            await self._sweep_orphans(old_ch, set())
        if isinstance(target, discord.TextChannel) and target != old_ch:
            await self._sweep_orphans(target, set())

        data[gid] = {
            "channel_id":  target.id,
            "message_ids": [],
            "enabled":     True,
        }
        _save(data)

        processing = await ctx.send(
            embed=self._embed(
                "⏳ ダッシュボードを構築中...",
                f"{target.mention} にダッシュボードを送信しています。",
                discord.Color.blurple(),
            )
        )

        # 初回即時更新
        await self._update_guild(ctx.guild, data[gid], data)

        await processing.edit(
            embed=self._embed(
                "✅ ダッシュボード設置完了",
                f"{target.mention} にダッシュボードを設置しました。\n"
                f"以降 **{UPDATE_INTERVAL}分ごと** に自動更新されます。",
                discord.Color.green(),
            )
        )

    @dashboard_cmd.command(name="stop")
    @commands.has_permissions(administrator=True)
    async def dash_stop(self, ctx: commands.Context) -> None:
        """ダッシュボードを停止する"""
        data = _load()
        gid  = str(ctx.guild.id)
        if gid not in data:
            await ctx.send(embed=self._embed("⚠️ 未設定", "ダッシュボードはまだ設置されていません。", discord.Color.orange()))
            return
        data[gid]["enabled"] = False
        _save(data)
        await ctx.send(embed=self._embed("🔴 停止しました", "ダッシュボードの自動更新を停止しました。\n再開する場合は `!dashboard setup` を実行してください。", discord.Color.dark_gray()))

    @dashboard_cmd.command(name="update")
    @commands.has_permissions(administrator=True)
    async def dash_update(self, ctx: commands.Context) -> None:
        """今すぐ手動で更新する"""
        data = _load()
        gid  = str(ctx.guild.id)
        cfg  = data.get(gid)
        if not cfg or not cfg.get("enabled"):
            await ctx.send(embed=self._embed("⚠️ 未設定", "ダッシュボードが設置されていません。`!dashboard setup` で設置してください。", discord.Color.orange()))
            return
        msg = await ctx.send(embed=self._embed("⏳ 更新中...", "ダッシュボードを更新しています。", discord.Color.blurple()))
        await self._update_guild(ctx.guild, cfg, data)
        await msg.edit(embed=self._embed("✅ 更新完了", "ダッシュボードを更新しました。", discord.Color.green()))

    @dashboard_cmd.command(name="clean", aliases=["cleanup"])
    @commands.has_permissions(administrator=True)
    async def dash_clean(
        self, ctx: commands.Context, channel: discord.TextChannel | None = None
    ) -> None:
        """置き去りのダッシュボードを掃除する。

        いま使っている3通は残し、それ以外の古いダッシュボードを削除します。
        再起動時にも自動で行われますが、すぐ消したいときはこちらを使います。
        """
        data = _load()
        cfg  = data.get(str(ctx.guild.id), {})
        target = channel or ctx.guild.get_channel(cfg.get("channel_id") or 0)
        if not isinstance(target, discord.TextChannel):
            await ctx.send(embed=self._embed(
                "⚠️ 対象がわかりません",
                "ダッシュボードが設置されていません。\n"
                "掃除したいチャンネルを `!dashboard clean #ch` で指定してください。",
                discord.Color.orange()))
            return

        keep = set(cfg.get("message_ids") or [])
        prog = await ctx.send(embed=self._embed(
            "⏳ 掃除中...", f"{target.mention} を確認しています。",
            discord.Color.blurple()))
        removed = await self._sweep_orphans(target, keep)
        await prog.edit(embed=self._embed(
            "✅ 掃除完了" if removed else "✨ 残骸はありません",
            (f"{target.mention} から置き去りのダッシュボード "
             f"**{removed} 件** を削除しました。\n"
             f"現在使用中の {len(keep)} 件は残してあります。"
             if removed else
             f"{target.mention} に置き去りのダッシュボードはありませんでした。"),
            discord.Color.green()))

    @dashboard_cmd.command(name="status")
    @commands.has_permissions(administrator=True)
    async def dash_status(self, ctx: commands.Context) -> None:
        """現在の設定を確認する"""
        data = _load()
        cfg  = data.get(str(ctx.guild.id), {})
        ch_id   = cfg.get("channel_id")
        enabled = cfg.get("enabled", False)
        msg_ids = cfg.get("message_ids", [])

        await ctx.send(
            embed=self._embed(
                "📊 ダッシュボード — 設定状況",
                f"**状態:** {'🟢 稼働中' if enabled else '🔴 停止中'}\n"
                f"**チャンネル:** {f'<#{ch_id}>' if ch_id else '未設定'}\n"
                f"**管理メッセージ数:** {len(msg_ids)}件\n"
                f"**更新間隔:** {UPDATE_INTERVAL}分\n"
                f"**今日のメッセージ数（カウント中）:** "
                f"{self._msg_count.get(ctx.guild.id, 0):,}件",
                discord.Color.blurple(),
            )
        )

    @dashboard_cmd.error
    async def dash_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._embed("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=self._embed("❌ 引数エラー", "チャンネルの指定が正しくありません。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Dashboard(bot))
    print("[Dashboard] 統計ダッシュボードを読み込みました")