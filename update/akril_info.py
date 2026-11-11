"""
Akril — 詳細情報コマンド   [v4]

バージョン・稼働状況・コマンド統計・サーバー安全度に加えて、
v4 で追加された防御機能（管理者監視 / 破壊的コマンドガード /
権限スナップショット / 監査タイムライン）の稼働状況を表示する。

  !akrilinfo          — 総合情報
  !akrilinfo v4       — v4 新機能の詳細
  !akrilinfo modules  — Cog のロード状況
"""
from __future__ import annotations

from datetime import datetime, timezone

import discord
from discord.ext import commands

from update._lib import get_guild_security_settings

VERSION = "4.0.0"
CODENAME = "Sentinel"   # v4 のテーマ: 監視と復旧


# ── セッション統計（再起動でリセット）──────────────────────────────
class _Stats:
    start_time: datetime = datetime.now(timezone.utc)
    commands_ok:  int = 0
    commands_err: int = 0
    security_alerts: int = 0

_stats = _Stats()


# ══════════════════════════════════════════════════════════════════
# 安全度スコア（v4 で再配分）
#   セキュリティトグル 60pt / Discord ネイティブ 15pt / v4 防御 25pt
# ══════════════════════════════════════════════════════════════════
_TOGGLE_WEIGHTS: dict[str, int] = {
    "invite_block":            6,
    "scam_filter":             6,
    "advanced_url":            6,
    "token_leak_block":        5,
    "dangerous_files":         5,
    "everyone_ping_block":     5,
    "dangerous_role_alert":    5,
    "webhook_alert":           4,
    "channel_nuke_alert":      4,
    "command_rate_limit":      4,
    "security_log_channel_id": 4,   # None でなければ加算
    "dm_report_limit":         3,
    "honeypot_enabled":        3,
}   # 合計 60

_VERI_SCORES = {
    discord.VerificationLevel.none:    0,
    discord.VerificationLevel.low:     2,
    discord.VerificationLevel.medium:  4,
    discord.VerificationLevel.high:    6,
    discord.VerificationLevel.highest: 9,
}
_ECF_SCORES = {
    discord.ContentFilter.disabled:    0,
    discord.ContentFilter.no_role:     1,
    discord.ContentFilter.all_members: 2,
}   # + MFA 4pt = 合計 15

# v4 防御（合計 25pt）
_V4_WEIGHTS = {
    "admin_watch_enabled": 6,
    "admin_watch_active":  6,   # detect 以外（freeze/lockdown）で加算
    "guard_enabled":       5,
    "snapshot_present":    5,
    "audit_active":        3,
}

_SAFETY_LABELS = [
    (90, "⭐ 最高  S"),
    (75, "🟢 高い  A"),
    (50, "🟡 普通  B"),
    (25, "🟠 低い  C"),
    (0,  "🔴 危険  D"),
]


def _v4_status(bot: commands.Bot, guild: discord.Guild) -> dict[str, object]:
    """v4 の各防御が有効かどうかを集める。Cog 未ロードでも落ちないようにする。"""
    st: dict[str, object] = {
        "admin_watch": None,   # None=未ロード / dict=設定
        "guard":       None,
        "snapshots":   None,
        "audit":       None,
    }

    watch = bot.get_cog("AdminWatch")
    if watch is not None:
        try:
            st["admin_watch"] = watch.cfg(guild.id)
        except Exception:
            pass

    guard = bot.get_cog("CommandGuard")
    if guard is not None:
        try:
            st["guard"] = {"enabled": guard._enabled(guild.id)}
        except Exception:
            pass

    if bot.get_cog("PermSnapshot") is not None:
        try:
            from update.perm_snapshot import list_snapshots
            st["snapshots"] = list_snapshots(guild.id)
        except Exception:
            pass

    if bot.get_cog("AuditTimeline") is not None:
        try:
            from update.audit_log import get_events
            st["audit"] = get_events(guild.id, limit=1)
        except Exception:
            pass

    return st


def _calc_safety(guild: discord.Guild, settings: dict, v4: dict) -> tuple[int, str]:
    score = 0
    for key, weight in _TOGGLE_WEIGHTS.items():
        val = settings.get(key)
        if key == "security_log_channel_id":
            if val is not None:
                score += weight
        elif val:
            score += weight

    score += _VERI_SCORES.get(guild.verification_level, 0)
    score += 4 if guild.mfa_level else 0
    score += _ECF_SCORES.get(guild.explicit_content_filter, 0)

    watch = v4.get("admin_watch")
    if isinstance(watch, dict):
        if watch.get("enabled"):
            score += _V4_WEIGHTS["admin_watch_enabled"]
        if watch.get("mode") in ("freeze", "lockdown"):
            score += _V4_WEIGHTS["admin_watch_active"]
    guard = v4.get("guard")
    if isinstance(guard, dict) and guard.get("enabled"):
        score += _V4_WEIGHTS["guard_enabled"]
    if v4.get("snapshots"):
        score += _V4_WEIGHTS["snapshot_present"]
    if v4.get("audit"):
        score += _V4_WEIGHTS["audit_active"]

    score = min(score, 100)
    label = "🔴 危険  D"
    for threshold, lbl in _SAFETY_LABELS:
        if score >= threshold:
            label = lbl
            break
    return score, label


def _fmt_uptime(dt: datetime) -> str:
    secs = int((datetime.now(timezone.utc) - dt).total_seconds())
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    return f"{d}日 {h:02d}時間 {m:02d}分 {s:02d}秒"


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class AkrilInfo(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_command_completion(self, ctx: commands.Context) -> None:
        _stats.commands_ok += 1

    @commands.Cog.listener()
    async def on_command_error(self, ctx: commands.Context, error: Exception) -> None:
        ignored = (
            commands.MissingPermissions,
            commands.BadArgument,
            commands.MissingRequiredArgument,
            commands.CommandNotFound,
            commands.CheckFailure,
        )
        if not isinstance(error, ignored):
            _stats.commands_err += 1

    # ── !akrilinfo ──────────────────────────────────────────────
    @commands.group(name="akrilinfo", invoke_without_command=True, brief="Akrilの詳細情報と安全度")
    @commands.has_permissions(administrator=True)
    async def akril_info(self, ctx: commands.Context) -> None:
        """Akril の詳細情報を表示します。"""
        now = datetime.now(timezone.utc)
        ping_ms = round(self.bot.latency * 1000)
        total_cmds = _stats.commands_ok + _stats.commands_err
        err_rate = f"{(_stats.commands_err / total_cmds * 100):.1f}%" if total_cmds else "0.0%"

        settings = get_guild_security_settings(ctx.guild.id)
        v4 = _v4_status(self.bot, ctx.guild)
        safety_score, safety_label = _calc_safety(ctx.guild, settings, v4)
        bar = "█" * (safety_score // 10) + "░" * (10 - safety_score // 10)

        embed = discord.Embed(
            title=f"🤖  Akril 詳細情報  —  v{VERSION} 「{CODENAME}」",
            color=discord.Color.blurple(),
        )
        if self.bot.user:
            embed.set_thumbnail(url=self.bot.user.display_avatar.url)

        embed.add_field(
            name="📦 バージョン",
            value=(
                f"Akril: **v{VERSION}**\n"
                f"discord.py: {discord.__version__}\n"
                f"稼働サーバー数: **{len(self.bot.guilds)}**\n"
                f"読込Cog数: **{len(self.bot.cogs)}**"
            ),
            inline=True,
        )

        ping_status = "🟢" if ping_ms < 100 else "🟡" if ping_ms < 250 else "🔴"
        embed.add_field(
            name="⏱️ 稼働状況",
            value=(
                f"起動: {_stats.start_time.strftime('%m/%d %H:%M')} UTC\n"
                f"稼働時間: **{_fmt_uptime(_stats.start_time)}**\n"
                f"Ping: {ping_status} **{ping_ms}ms**"
            ),
            inline=True,
        )

        embed.add_field(
            name="📊 コマンド統計（今セッション）",
            value=(
                f"総実行数: **{total_cmds}**回\n"
                f"✅ 成功: {_stats.commands_ok}回　❌ エラー: {_stats.commands_err}回\n"
                f"エラー率: {err_rate}"
            ),
            inline=False,
        )

        embed.add_field(
            name="🛡️ v4 防御機能",
            value=self._v4_summary(v4),
            inline=False,
        )

        embed.add_field(
            name=f"🔰 このサーバーの安全度 — {safety_label}",
            value=(
                f"`[{bar}]` **{safety_score} / 100**\n"
                "セキュリティ機能60 + Discord設定15 + v4防御25 で自動算出\n"
                "詳細は `!akrilinfo v4`"
            ),
            inline=False,
        )

        embed.set_footer(
            text=f"集計日時: {now.strftime('%Y/%m/%d %H:%M')} UTC  |  Akril v{VERSION}"
        )
        await ctx.send(embed=embed)

    def _v4_summary(self, v4: dict) -> str:
        lines = []

        watch = v4.get("admin_watch")
        if watch is None:
            lines.append("🔘 管理者監視 — 未ロード")
        elif not watch.get("enabled"):
            lines.append("🔴 管理者監視 — 無効")
        else:
            mode = {"detect": "検知のみ", "freeze": "凍結", "lockdown": "ロックダウン"}.get(
                watch.get("mode", "detect"), watch.get("mode"))
            lines.append(f"🟢 管理者監視 — **{mode}**")

        guard = v4.get("guard")
        if guard is None:
            lines.append("🔘 破壊的コマンドガード — 未ロード")
        else:
            lines.append(
                "🟢 破壊的コマンドガード — 有効" if guard.get("enabled")
                else "🔴 破壊的コマンドガード — 無効"
            )

        snaps = v4.get("snapshots")
        if snaps is None:
            lines.append("🔘 権限スナップショット — 未ロード")
        elif not snaps:
            lines.append("🟡 権限スナップショット — まだ取得なし（`!snap now`）")
        else:
            lines.append(f"🟢 権限スナップショット — **{len(snaps)}件** 保存中")

        audit = v4.get("audit")
        if audit is None:
            lines.append("🔘 監査タイムライン — 未ロード")
        elif not audit:
            lines.append("🟡 監査タイムライン — 記録待ち")
        else:
            lines.append(f"🟢 監査タイムライン — 記録中（最新 <t:{audit[0]['t']}:R>）")

        return "\n".join(lines)

    # ── !akrilinfo v4 ───────────────────────────────────────────
    @akril_info.command(name="v4", brief="v4新機能の稼働状況")
    @commands.has_permissions(administrator=True)
    async def akril_info_v4(self, ctx: commands.Context) -> None:
        v4 = _v4_status(self.bot, ctx.guild)

        embed = discord.Embed(
            title=f"🛡️ Akril v{VERSION}「{CODENAME}」— 新機能の状態",
            description="v4 で追加された防御・補助機能の詳細です。",
            color=discord.Color.gold(),
        )

        watch = v4.get("admin_watch")
        if isinstance(watch, dict):
            on = [k for k, v in watch.get("triggers", {}).items() if v]
            embed.add_field(
                name="🛡️ 管理者監視 (AdminWatch)",
                value=(
                    f"状態: {'🟢 有効' if watch.get('enabled') else '🔴 無効'}　"
                    f"モード: `{watch.get('mode')}`\n"
                    f"有効トリガー: **{len(on)}** 種\n"
                    "設定は制作者専用コマンド `!watch`"
                ),
                inline=False,
            )
        else:
            embed.add_field(name="🛡️ 管理者監視", value="未ロード", inline=False)

        guard = v4.get("guard")
        if isinstance(guard, dict):
            try:
                from update._guard import DESTRUCTIVE
                n = len(DESTRUCTIVE)
            except Exception:
                n = 0
            embed.add_field(
                name="🚧 破壊的コマンドガード",
                value=(
                    f"状態: {'🟢 有効' if guard.get('enabled') else '🔴 無効'}\n"
                    f"保護対象: **{n}** コマンド\n"
                    "一覧は `!guard list`"
                ),
                inline=False,
            )

        snaps = v4.get("snapshots")
        if snaps is not None:
            try:
                from update.perm_snapshot import RETENTION_DAYS
            except Exception:
                RETENTION_DAYS = 3
            latest = f"<t:{snaps[0][2]['taken_at']}:R>" if snaps else "なし"
            embed.add_field(
                name="📸 権限スナップショット",
                value=(
                    f"保存数: **{len(snaps)}** 件　最新: {latest}\n"
                    f"取得: 毎日 JST 00:00　保持: {RETENTION_DAYS} 日\n"
                    "差分確認は `!snap diff 1`"
                ),
                inline=False,
            )

        if v4.get("audit") is not None:
            try:
                from update.audit_log import MAX_AGE_DAYS, _store
                n = len(_store.get(str(ctx.guild.id), []))
                age = MAX_AGE_DAYS
            except Exception:
                n, age = 0, 14
            embed.add_field(
                name="📜 監査タイムライン",
                value=(
                    f"記録件数: **{n}** 件（{age}日保持）\n"
                    "`!log` / `!log user @user` / `!log range 24h`"
                ),
                inline=False,
            )

        if self.bot.get_cog("AIAction") is not None:
            embed.add_field(
                name="🤖 自然言語コマンド",
                value="`!do 荒らしを沈めて` のように指示できます（承認ボタン必須）。",
                inline=False,
            )
        if self.bot.get_cog("EconomyLink") is not None:
            embed.add_field(
                name="✨ 経済連動",
                value="`!perk` で特典購入 / `!activity` で活動statsを確認。",
                inline=False,
            )

        embed.set_footer(text=f"Akril v{VERSION}")
        await ctx.send(embed=embed)

    # ── !akrilinfo modules ──────────────────────────────────────
    @akril_info.command(name="modules", aliases=["cogs"], brief="Cogのロード状況")
    @commands.has_permissions(administrator=True)
    async def akril_info_modules(self, ctx: commands.Context) -> None:
        loaded = sorted(self.bot.extensions.keys())
        cogs = sorted(self.bot.cogs.keys())
        v4_new = {
            "update.command_guard", "update.audit_log", "update.admin_watch",
            "update.perm_snapshot", "update.ai_action", "update.economy_link",
        }
        lines = []
        for ext in loaded:
            mark = "🆕" if ext in v4_new else "・"
            lines.append(f"{mark} `{ext.replace('update.', '')}`")

        missing = sorted(v4_new - set(loaded))

        embed = discord.Embed(
            title="🧩 モジュールのロード状況",
            description=f"拡張 **{len(loaded)}** / Cog **{len(cogs)}**",
            color=discord.Color.blurple(),
        )
        # 1フィールド1024文字制限に収まるよう分割
        chunk: list[str] = []
        idx = 1
        for line in lines:
            chunk.append(line)
            if sum(len(x) + 1 for x in chunk) > 900:
                embed.add_field(name=f"読込済み ({idx})", value="\n".join(chunk), inline=True)
                chunk, idx = [], idx + 1
        if chunk:
            embed.add_field(name=f"読込済み ({idx})", value="\n".join(chunk), inline=True)

        if missing:
            embed.add_field(
                name="⚠️ v4 で読み込まれていないモジュール",
                value="\n".join(f"`{m}`" for m in missing)
                      + "\n起動ログにエラーが出ていないか確認してください。",
                inline=False,
            )
        embed.set_footer(text=f"🆕 = v4 で追加  |  Akril v{VERSION}")
        await ctx.send(embed=embed)

    @akril_info.error
    async def akril_info_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(
                embed=discord.Embed(
                    title="🔒 権限エラー",
                    description="このコマンドには **管理者** 権限が必要です。",
                    color=discord.Color.red(),
                )
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AkrilInfo(bot))
    print(f"[AkrilInfo] Akril情報コマンドを読み込みました (v{VERSION} {CODENAME})")
