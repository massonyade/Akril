"""
Akril セキュリティ拡張 — 監査・ヌーク検知・コマンドレート制限
（メッセージ本体フィルタは bot.py に統合済み）

自動処罰（2026-09-10 追加）:
  チャンネル大量削除 → 実行者を 1週間タイムアウト
  チャンネル大量作成 → 名前が同一・関連していれば BAN、そうでなければ 1週間タイムアウト
                       「関連」の判定は _names_related() を参照。
  それ以外（危険権限ロールの付与 / Webhook変更 / 大量退出）は通知のみで従来どおり。

処罰は必ず update/_enforce.py 経由で行う。保護対象の判定と
AkrilWarningMemberLog(!awl) への記録がそこにまとまっているため。
"""
from __future__ import annotations

import re
import time
import unicodedata
from datetime import timedelta
from difflib import SequenceMatcher

import discord
from discord.ext import commands

from update._enforce import apply_ban, apply_timeout, find_actor
from update._lib import (
    SlidingWindowCounter,
    get_guild_security_settings,
    get_main_module,
    is_trusted_member,
    role_has_dangerous_permissions,
    send_security_alert,
)
from update.awl import ACT_DETECT, record_action

# チャンネル大量削除・作成に対するタイムアウトの長さ
NUKE_TIMEOUT = timedelta(days=7)

# 作成されたチャンネル名を覚えておく窓（秒）。関連性の判定に使う。
NAME_MEMORY_SEC = 60.0

# 名前の末尾の連番・記号を落とすための正規表現
_TAIL_RE = re.compile(r"[\s_\-‐−ー–—~〜.･・]*\d+\s*$")
_SYM_RE = re.compile(r"[^\w぀-ヿ一-鿿]+")


def _norm_name(name: str) -> str:
    """チャンネル名を比較用に正規化する。

    全角半角・大文字小文字・末尾の連番・記号を落とし、
    カタカナはひらがなに寄せる。「アアア」と「ああああ」のように
    表記だけ変えて量産する手口を同一視するため。
    """
    s = unicodedata.normalize("NFKC", name or "").lower()
    s = "".join(
        chr(ord(c) - 0x60) if 0x30A1 <= ord(c) <= 0x30F6 else c
        for c in s
    )
    s = _TAIL_RE.sub("", s)
    return _SYM_RE.sub("", s)


def _names_related(names: list[str]) -> tuple[bool, str]:
    """作成されたチャンネル名が「同一または関連」かを判定する。

    荒らしツールは同じ名前か連番の名前でチャンネルを量産する。
    人間の一括作成（general-1 / general-2 のような整理）と区別がつかないので、
    ここは「明らかに機械的」と言える場合だけ True にする。

    戻り値: (関連しているか, 判断の理由)
    """
    cleaned = [_norm_name(n) for n in names if n]
    cleaned = [c for c in cleaned if c]
    if len(cleaned) < 2:
        return False, "名前を比較できるだけの数がありません"

    uniq = set(cleaned)
    if len(uniq) == 1:
        return True, f"すべて同じ名前（`{names[0]}`）"

    # 連番を落とした結果、半分以下の種類に収束するなら量産とみなす。
    # 件数が少ないうちは偶然そうなるので、4件以上でしか判定しない。
    if len(cleaned) >= 4 and len(uniq) * 2 <= len(cleaned):
        return True, f"連番を除くと {len(uniq)} 種類しかない"

    # 共通の接頭辞が長い
    prefix = cleaned[0]
    for c in cleaned[1:]:
        while prefix and not c.startswith(prefix):
            prefix = prefix[:-1]
        if not prefix:
            break
    if len(prefix) >= 3:
        return True, f"共通の接頭辞 `{prefix}` を持つ"

    # 総当たりの類似度が高い（2件だけでは偶然が混ざるので3件以上で見る）
    if len(cleaned) < 3:
        return False, "件数が少なく規則性を判断できません"
    pairs = 0
    similar = 0
    for i in range(len(cleaned)):
        for j in range(i + 1, len(cleaned)):
            pairs += 1
            if SequenceMatcher(None, cleaned[i], cleaned[j]).ratio() >= 0.8:
                similar += 1
    if pairs and similar / pairs >= 0.6:
        return True, "名前どうしの類似度が高い"

    return False, "名前に規則性が見られない"


class SecuritySuite(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.command_counter = SlidingWindowCounter()
        self.channel_delete_counter = SlidingWindowCounter()
        # guild_id -> [(作成時刻, チャンネル名), ...]
        self._recent_names: dict[int, list[tuple[float, str]]] = {}
        # 同じ実行者に短時間で二重処罰しないための記録
        self._acted: dict[tuple[int, int, str], float] = {}

    def _recently_acted(self, guild_id: int, actor_id: int, kind: str) -> bool:
        key = (guild_id, actor_id, kind)
        now = time.time()
        last = self._acted.get(key, 0.0)
        if now - last < 120.0:
            return True
        self._acted[key] = now
        return False

    async def cog_load(self) -> None:
        print("[Security] 監査・ヌーク検知モジュールを読み込みました")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            me = guild.me
            if not me:
                continue
            missing = []
            p = me.guild_permissions
            if not p.manage_messages:
                missing.append("メッセージの管理")
            if not p.moderate_members:
                missing.append("メンバーのタイムアウト")
            if not p.view_audit_log:
                missing.append("監査ログの表示")
            if missing:
                print(f"[Security][警告] {guild.name}: {', '.join(missing)}")

    async def _global_command_check(self, ctx: commands.Context) -> bool:
        if not ctx.guild:
            return True
        settings = get_guild_security_settings(ctx.guild.id)
        if not settings.get("command_rate_limit", True):
            return True
        if is_trusted_member(ctx.author, settings):
            return True
        window = float(settings.get("command_window_sec", 8.0))
        burst = int(settings.get("command_burst", 6))
        if self.command_counter.hit((ctx.guild.id, ctx.author.id), window, burst):
            try:
                await ctx.send(
                    embed=discord.Embed(
                        title="⏳ コマンド制限",
                        description="短時間にコマンドを使いすぎています。数秒待ってから再試行してください。",
                        color=discord.Color.orange(),
                    ),
                    delete_after=6,
                )
            except discord.HTTPException:
                pass
            return False
        return True

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        settings = get_guild_security_settings(after.guild.id)
        if not settings.get("dangerous_role_alert", True):
            return
        added = [r for r in after.roles if r not in before.roles]
        dangerous = [r for r in added if role_has_dangerous_permissions(r)]
        if not dangerous:
            return
        main = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        if not get_gd:
            return
        audit_user = "不明"
        try:
            async for entry in after.guild.audit_logs(limit=5, action=discord.AuditLogAction.member_role_update):
                if entry.target.id == after.id:
                    audit_user = f"{entry.user} (`{entry.user.id}`)" if entry.user else "不明"
                    break
        except discord.Forbidden:
            pass
        # 処分はしない（従来どおり通知のみ）。台帳には検知として残す。
        record_action(
            after.guild.id, after, ACT_DETECT,
            reason="危険権限ロールの付与",
            detail=f"ロール: {', '.join(r.name for r in dangerous)} / 操作者: {audit_user}",
            source="security_suite",
        )
        await send_security_alert(
            after.guild,
            settings,
            "🚨 危険権限ロールの付与を検知",
            f"**対象:** {after.mention}\n**ロール:** {', '.join(r.mention for r in dangerous)}\n**操作者:** {audit_user}",
            get_gd,
            color=discord.Color.brand_red(),
        )

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, discord.TextChannel):
            return
        settings = get_guild_security_settings(channel.guild.id)
        if not settings.get("webhook_alert", True):
            return
        main = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        if get_gd:
            await send_security_alert(
                channel.guild,
                settings,
                "🔗 Webhook 変更",
                f"**チャンネル:** {channel.mention}\nWebhook の変更がありました。",
                get_gd,
                color=discord.Color.orange(),
            )

    async def _alert(self, guild: discord.Guild, settings: dict, title: str,
                     body: str, color: discord.Color) -> None:
        main = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        if get_gd:
            await send_security_alert(guild, settings, title, body, get_gd, color=color)

    # ── チャンネル大量削除 → 実行者を1週間タイムアウト ──────────────
    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if not channel.guild:
            return
        settings = get_guild_security_settings(channel.guild.id)
        if not settings.get("channel_nuke_alert", True):
            return
        window = float(settings.get("channel_nuke_window_sec", 12.0))
        threshold = int(settings.get("channel_nuke_threshold", 3))
        if not self.channel_delete_counter.hit(channel.guild.id, window, threshold):
            return

        guild = channel.guild
        actor = await find_actor(guild, discord.AuditLogAction.channel_delete)
        who = f"{actor.mention}（`{actor.id}`）" if actor else "**特定できませんでした**"

        result = "実行者を特定できなかったため処罰できませんでした"
        if actor and not self._recently_acted(guild.id, actor.id, "nuke_delete"):
            ok, result = await apply_timeout(
                self.bot, actor, NUKE_TIMEOUT,
                reason="チャンネルの大量削除",
                source="security_suite",
                detail=f"{window:.0f}秒以内に {threshold} 件以上を削除（直近: {channel.name}）",
            )
            if not ok:
                result = f"⚠️ {result}"
        elif actor:
            result = "直前に同じ実行者へ処罰済みのため重複適用しませんでした"

        await self._alert(
            guild, settings,
            "💥 チャンネル大量削除を検知",
            f"**実行者:** {who}\n"
            f"**検知理由:** {window:.0f} 秒以内に {threshold} 件以上の削除\n"
            f"**直近のチャンネル:** `{channel.name}`\n"
            f"**Akril の対応:** {result}",
            discord.Color.brand_red(),
        )

    # ── チャンネル大量作成 → 名前が関連していれば BAN、それ以外はタイムアウト ──
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        if not channel.guild:
            return
        settings = get_guild_security_settings(channel.guild.id)
        if not settings.get("channel_nuke_alert", True):
            return

        guild = channel.guild
        now = time.time()
        names = self._recent_names.setdefault(guild.id, [])
        names.append((now, channel.name or ""))
        names[:] = [(t, n) for t, n in names if now - t <= NAME_MEMORY_SEC]

        window = float(settings.get("channel_nuke_window_sec", 12.0))
        threshold = int(settings.get("channel_nuke_threshold", 3)) + 2
        if not self.channel_delete_counter.hit(("create", guild.id), window, threshold):
            return

        recent = [n for t, n in names if now - t <= window * 3]
        related, why = _names_related(recent)

        actor = await find_actor(guild, discord.AuditLogAction.channel_create)
        who = f"{actor.mention}（`{actor.id}`）" if actor else "**特定できませんでした**"

        result = "実行者を特定できなかったため処罰できませんでした"
        if actor and not self._recently_acted(guild.id, actor.id, "nuke_create"):
            detail = f"{len(recent)}件を短時間で作成 — {why}"
            if related:
                ok, result = await apply_ban(
                    self.bot, actor,
                    reason="関連した名前のチャンネルを大量作成",
                    source="security_suite", detail=detail,
                )
            else:
                ok, result = await apply_timeout(
                    self.bot, actor, NUKE_TIMEOUT,
                    reason="チャンネルの大量作成",
                    source="security_suite", detail=detail,
                )
            if not ok:
                result = f"⚠️ {result}"
        elif actor:
            result = "直前に同じ実行者へ処罰済みのため重複適用しませんでした"

        sample = "、".join(f"`{n}`" for n in recent[-6:]) or "（不明）"
        await self._alert(
            guild, settings,
            "📁 チャンネル大量作成を検知",
            f"**実行者:** {who}\n"
            f"**作成数:** {len(recent)} 件\n"
            f"**名前の判定:** {'🔴 関連あり' if related else '🟡 関連なし'} — {why}\n"
            f"**作成された名前:** {sample}\n"
            f"**Akril の対応:** {result}",
            discord.Color.brand_red() if related else discord.Color.orange(),
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        settings = get_guild_security_settings(member.guild.id)
        if not settings.get("channel_nuke_alert", True):
            return
        if self.channel_delete_counter.hit(("mass_leave", member.guild.id), 8.0, 8):
            main = get_main_module()
            get_gd = getattr(main, "get_guild_data", None)
            if get_gd:
                await send_security_alert(
                    member.guild,
                    settings,
                    "👥 大量退出を検知",
                    "短時間に多数のメンバーが退出しています。",
                    get_gd,
                    color=discord.Color.dark_orange(),
                )


async def setup(bot: commands.Bot) -> None:
    cog = SecuritySuite(bot)
    await bot.add_cog(cog)
    bot.add_check(cog._global_command_check)
