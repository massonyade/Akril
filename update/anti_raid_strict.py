"""
強力な荒らし対策モジュール (Webhooks/アプリ連携のブロック、完全な招待リンク排除)

2026-09-10 の変更:
  ① 通報先チャンネルのハードコードを廃止。
     旧: RAID_ALERT_CHANNEL_ID を全サーバー共通の固定値で使っていたため、
         そのIDを持たない他の11サーバーでは通報が黙って捨てられていた。
     新: send_security_alert() でサーバーごとに解決する（security_suite と同じ経路）。
  ② Webhook 荒らしを検知したら Webhook 自体を削除する。
     従来はメッセージを1件消すだけで Webhook が生き残り、投稿が続けられた。
     同じ Webhook が直前に投稿したメッセージもまとめて消す。
  ③ Webhook 荒らしの実行者を 1週間タイムアウトする。
     監査ログから作成者を特定するほか、Akril 以外のプレフィックス（. / # $ % など）で
     直前にコマンドを打っている人がいれば、その人も対象にする。
     荒らしは他 Bot 経由で Webhook を叩くことが多いため。
  ④ 招待リンクの処理はこのモジュールに一本化した。
     bot.py 側にあった重複判定（削除のみ・タイムアウトなし）は削除済み。

処罰は update/_enforce.py 経由で行い、必ず !awl に記録が残る。
"""
from __future__ import annotations

import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from update._enforce import apply_timeout, is_protected
from update._lib import (
    SlidingWindowCounter,
    get_guild_security_settings,
    get_main_module,
    send_security_alert,
)
from update.awl import ACT_DELETE, record_action
from utils import load_config

# 招待リンクの厳格な正規表現
STRICT_INVITE_RE = re.compile(
    r"(?i)(?:https?://)?(?:www\.)?(?:discord\.(?:gg|io|me|li|com/(?:invite|events))|discordapp\.com/invite)/[a-zA-Z0-9-]+"
)

# Webhookメッセージ: (guild_id, webhook_id) ごとに20秒以内に2件目からブロック
_WEBHOOK_WINDOW_SEC = 20.0
_WEBHOOK_LIMIT = 2  # 1件目は許可、2件目以降でブロック

# Webhook 荒らしへの処罰
WEBHOOK_RAID_TIMEOUT = timedelta(days=7)
INVITE_TIMEOUT       = timedelta(days=1)

# 荒らし直前のコマンド痕跡を探す範囲
PREFIX_SWEEP_SEC      = 300     # 何秒前まで遡るか
PREFIX_SWEEP_MESSAGES = 60      # 何件遡るか
PREFIX_SWEEP_MAX_HITS = 3       # 巻き添えを抑えるため、処罰する人数の上限

# Akril 以外の Bot でよく使われるプレフィックス。
# 「記号1文字＋英数2文字以上」を満たすものだけをコマンドとみなし、
# 「...」「?」のような普通の発言を拾わないようにしている。
_OTHER_PREFIXES = ".,/#$%&*+-=;:>?~^|"
_OTHER_CMD_RE = re.compile(
    r"^[" + re.escape(_OTHER_PREFIXES) + r"][A-Za-z0-9ぁ-んァ-ヶ一-鿿]{2,}"
)


class AntiRaidStrict(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._webhook_counter = SlidingWindowCounter()
        # (guild_id, webhook_id) -> [(時刻, message), ...] 直前の投稿を覚えておく
        self._webhook_seen: dict[tuple[int, int], list[tuple[float, discord.Message]]] = {}
        self._handled: set[tuple[int, int]] = set()

    # ── 通報 ──────────────────────────────────────────────────────
    async def _send_raid_alert(
        self,
        guild: discord.Guild,
        title: str,
        description: str,
        *,
        color: discord.Color | None = None,
    ) -> None:
        """サーバーごとのセキュリティログへ通報する。

        送信先は security_log_channel_id → gatekeeper → report → url_log → tracer の順で解決。
        どれも未設定なら送れないので、その場合はコンソールに残す。
        """
        settings = get_guild_security_settings(guild.id)
        main = get_main_module()
        get_gd = getattr(main, "get_guild_data", None)
        if get_gd:
            await send_security_alert(
                guild, settings, title, description, get_gd,
                color=color or discord.Color.brand_red(),
            )
        else:
            print(f"[AntiRaid][{guild.name}] {title} / {description[:200]}")

    async def _identify_webhook_creator(
        self, guild: discord.Guild, webhook_id: int
    ) -> discord.Member | None:
        """監査ログからWebhook作成者を特定する。"""
        try:
            async for entry in guild.audit_logs(
                limit=20, action=discord.AuditLogAction.webhook_create
            ):
                target = entry.target
                if hasattr(target, "id") and target.id == webhook_id and entry.user:
                    return guild.get_member(entry.user.id)
        except (discord.Forbidden, discord.HTTPException):
            pass
        return None

    # ── 直前に他Botのコマンドを打った人を探す ──────────────────────
    async def _sweep_prefix_users(
        self, channel: discord.TextChannel
    ) -> list[tuple[discord.Member, str]]:
        """荒らしの直前に Akril 以外のプレフィックスでコマンドを打った人を返す。

        Webhook 荒らしは他 Bot のコマンド経由で仕掛けられることが多い。
        監査ログでは Webhook の作成者しか分からないので、その補助として使う。
        誤爆を抑えるため、記号+英数2文字以上の形をしたものだけを対象にし、
        処罰する人数にも上限を設けている。
        """
        try:
            my_prefix = str(load_config().get("prefix", "!"))
        except Exception:  # noqa: BLE001
            my_prefix = "!"

        cutoff = datetime.now(timezone.utc) - timedelta(seconds=PREFIX_SWEEP_SEC)
        found: dict[int, tuple[discord.Member, str]] = {}
        try:
            async for msg in channel.history(limit=PREFIX_SWEEP_MESSAGES, after=cutoff):
                if msg.webhook_id or msg.author.bot:
                    continue
                text = unicodedata.normalize("NFKC", (msg.content or "").strip())
                if not text or text.startswith(my_prefix):
                    continue
                if not _OTHER_CMD_RE.match(text):
                    continue
                member = channel.guild.get_member(msg.author.id)
                if not member or is_protected(self.bot, member):
                    continue
                found.setdefault(member.id, (member, text[:60]))
        except (discord.Forbidden, discord.HTTPException):
            return []
        return list(found.values())[:PREFIX_SWEEP_MAX_HITS]

    # --- 1. Webhookメッセージ: 1件目は許可・2件目以降をブロック ---
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild:
            return

        if message.webhook_id is not None:
            await self._on_webhook_message(message)
            return

        # --- 2. 招待リンクの完全排除（管理者は除外）---
        if not isinstance(message.author, discord.Member):
            return
        if message.author.guild_permissions.administrator:
            return

        if STRICT_INVITE_RE.search(message.content or ""):
            try:
                await message.delete()
            except (discord.Forbidden, discord.NotFound):
                pass

            taken = "メッセージを削除しました"
            if not message.author.bot:
                ok, taken = await apply_timeout(
                    self.bot, message.author, INVITE_TIMEOUT,
                    reason="招待リンクの送信",
                    source="anti_raid_strict",
                    detail=f"#{message.channel.name} での投稿",
                )
                if not ok:
                    taken = f"メッセージは削除しましたが、{taken}"

            await self._send_raid_alert(
                message.guild,
                "🚨 招待リンク送信を検知",
                f"**実行者:** {message.author.mention}（`{message.author.id}`）\n"
                f"**チャンネル:** {message.channel.mention}\n"
                f"**検知理由:** 招待リンクの不正送信\n"
                f"**Akril の対応:** メッセージ削除 ＋ {taken}",
            )

    async def _on_webhook_message(self, message: discord.Message) -> None:
        guild = message.guild
        wid = message.webhook_id
        key = (guild.id, wid)
        now = time.time()

        # 直前の投稿を覚えておく（あとでまとめて消すため）
        seen = self._webhook_seen.setdefault(key, [])
        seen.append((now, message))
        seen[:] = [(t, m) for t, m in seen if now - t <= _WEBHOOK_WINDOW_SEC * 3]

        if not self._webhook_counter.hit(key, _WEBHOOK_WINDOW_SEC, _WEBHOOK_LIMIT):
            return  # 1件目は通過

        if key in self._handled:
            # 同じ Webhook の連投中は最初の1回だけ後処理する
            try:
                await message.delete()
            except (discord.Forbidden, discord.NotFound):
                pass
            return
        self._handled.add(key)

        # ── ① この Webhook の投稿をまとめて削除 ──
        deleted = 0
        for _t, m in list(seen):
            try:
                await m.delete()
                deleted += 1
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass
        seen.clear()

        # 見えていなかった分も同じチャンネルから消す
        if isinstance(message.channel, discord.TextChannel):
            try:
                purged = await message.channel.purge(
                    limit=100,
                    check=lambda m: m.webhook_id == wid,
                    reason="Anti-Raid: Webhook 荒らしの投稿を一括削除",
                )
                deleted += len(purged)
            except (discord.Forbidden, discord.HTTPException):
                pass

        # ── ② Webhook 自体を削除 ──
        wh_removed = False
        try:
            for wh in await message.channel.webhooks():
                if wh.id == wid:
                    await wh.delete(reason="Anti-Raid: 荒らしに使われた Webhook を削除")
                    wh_removed = True
                    break
        except (discord.Forbidden, discord.HTTPException, AttributeError):
            pass

        # ── ③ 実行者を1週間タイムアウト ──
        lines: list[str] = []
        creator = await self._identify_webhook_creator(guild, wid)
        if creator:
            ok, taken = await apply_timeout(
                self.bot, creator, WEBHOOK_RAID_TIMEOUT,
                reason="Webhook を使った荒らし",
                source="anti_raid_strict",
                detail=f"Webhook {wid} / #{message.channel.name}",
            )
            lines.append(f"・作成者 {creator.mention}：{taken}")
        else:
            lines.append("・Webhook の作成者は監査ログから特定できませんでした")

        settings = get_guild_security_settings(guild.id)
        if settings.get("webhook_raid_prefix_sweep", True) and isinstance(
            message.channel, discord.TextChannel
        ):
            for member, sample in await self._sweep_prefix_users(message.channel):
                if creator and member.id == creator.id:
                    continue
                ok, taken = await apply_timeout(
                    self.bot, member, WEBHOOK_RAID_TIMEOUT,
                    reason="Webhook 荒らしの直前に他 Bot のコマンドを実行",
                    source="anti_raid_strict",
                    detail=f"検出したコマンド: {sample}",
                )
                lines.append(f"・{member.mention}（`{sample}`）：{taken}")

        record_action(
            guild.id, creator, ACT_DELETE,
            reason="Webhook 荒らしの投稿を削除",
            detail=f"{deleted} 件削除 / Webhook {'削除済み' if wh_removed else '削除失敗'}",
            source="anti_raid_strict", channel=message.channel,
        )

        await self._send_raid_alert(
            guild,
            "🚨 Webhook 荒らしを検知",
            f"**Webhook ID:** `{wid}`\n"
            f"**チャンネル:** {message.channel.mention}\n"
            f"**検知理由:** {int(_WEBHOOK_WINDOW_SEC)} 秒以内に同一Webhookから "
            f"{_WEBHOOK_LIMIT} 件以上のメッセージ\n\n"
            f"**Akril の対応:**\n"
            f"・投稿 **{deleted} 件** を削除しました\n"
            f"・Webhook 本体を{'**削除しました**' if wh_removed else '削除できませんでした（権限不足の可能性）'}\n"
            + "\n".join(lines),
        )

        # 同じ Webhook を二度処理しないための印は、窓が閉じたら外す
        self.bot.loop.call_later(
            _WEBHOOK_WINDOW_SEC * 3, self._handled.discard, key
        )

    # --- 3. 管理者以外による不正Webhook作成をブロック ---
    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        if not isinstance(channel, discord.TextChannel):
            return

        try:
            async for entry in channel.guild.audit_logs(
                limit=3, action=discord.AuditLogAction.webhook_create
            ):
                if entry.user and not entry.user.guild_permissions.administrator:
                    webhook = entry.target
                    creator = f"**{entry.user}** (`{entry.user.id}`)"
                    deleted = False

                    if isinstance(webhook, discord.Webhook):
                        try:
                            await webhook.delete(
                                reason="Anti-Raid: 管理者以外の不正なWebhook作成をブロック"
                            )
                            deleted = True
                        except (discord.Forbidden, discord.NotFound):
                            pass

                    await self._send_raid_alert(
                        channel.guild,
                        "🚨 不正なWebhook作成を検知",
                        f"今回の荒らしは {creator} により実行された模様です\n\n"
                        f"**チャンネル:** {channel.mention}\n"
                        f"**検知理由:** 管理者権限のないユーザーによるWebhook作成\n"
                        f"**処置:** {'Webhookを即時削除しました' if deleted else 'Webhookの削除に失敗しました（権限不足の可能性あり）'}",
                    )
                    break  # 最新の非管理者エントリのみ処理
        except discord.Forbidden:
            pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AntiRaidStrict(bot))
    print("[Security] 厳格な荒らし対策(AntiRaidStrict)モジュールを読み込みました")
