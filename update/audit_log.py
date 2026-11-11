"""
Akril — 監査タイムライン (A-4)   [v4]

サーバー内で起きた「誰が・いつ・何を」を横断的に記録して検索可能にする。

v3 までの問題:
  audit_logs を参照していたのは anti_raid_strict.py と security_suite.py だけで、
  どちらもイベント発生時にその場で数件クエリするだけだった。
  荒らしの後から「誰が何をしたか」を追う手段が存在しなかった。

このモジュールが記録するもの:
  BAN / BAN解除 / キック / 退出 / タイムアウト / ロール付与・剥奪 /
  チャンネル作成・削除 / ロール作成・削除・権限変更 / Webhook変更 /
  メッセージ一括削除 / サーバー設定変更

コマンド:
  !log                    — 直近のイベント
  !log user @user         — 特定ユーザーが関係する全イベント
  !log range <1h|24h|7d>  — 期間指定
  !log ch #channel        — チャンネル指定
  !log type <種別>        — 種別指定（!log types で一覧）
  !log types              — 記録している種別の一覧
  !log stats              — 種別ごとの件数

他 Cog 向けの API:
  get_events(guild_id, ...) — 条件に合うイベントを取得（admin_watch.py が使用）
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import discord
from discord.ext import commands, tasks

from utils import create_embed, load_json, save_json

DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_timeline.json")

MAX_EVENTS_PER_GUILD = 1500      # ギルドごとの保持件数
MAX_AGE_DAYS         = 14        # これより古いものは破棄
SAVE_INTERVAL_SEC    = 45        # 書き込みをまとめる間隔
AUDIT_LOOKUP_DELAY   = 0.8       # 監査ログが反映されるまでの待ち
PAGE_SIZE            = 10

# ── イベント種別 ──────────────────────────────────────────────────
TYPES: dict[str, str] = {
    "member_ban":       "🔨 BAN",
    "member_unban":     "🕊️ BAN解除",
    "member_kick":      "👢 キック",
    "member_leave":     "📤 退出",
    "member_join":      "📥 参加",
    "member_timeout":   "🔇 タイムアウト",
    "role_grant":       "➕ ロール付与",
    "role_revoke":      "➖ ロール剥奪",
    "channel_create":   "📁 ch作成",
    "channel_delete":   "🗑️ ch削除",
    "role_create":      "🎭 ロール作成",
    "role_delete":      "🗑️ ロール削除",
    "role_update":      "🔧 ロール権限変更",
    "webhook_update":   "🔗 Webhook変更",
    "bulk_delete":      "💥 メッセージ一括削除",
    "guild_update":     "⚙️ サーバー設定変更",
    "akril_freeze":     "🧊 Akril: 権限凍結",
    "akril_lockdown":   "🔒 Akril: ロックダウン",
    "akril_rollback":   "↩️ Akril: ロールバック",
    "akril_ai_action":  "🤖 Akril: AI経由の実行",
    "akril_auth_ok":    "🔐 Akril: 認証成功",
    "akril_auth_ng":    "🚫 Akril: 認証失敗",
    "akril_auth_queue": "🕓 Akril: 認証を承認待ちに送った",
}

RANGES: dict[str, int] = {
    "1h": 3600, "3h": 10800, "6h": 21600, "12h": 43200,
    "24h": 86400, "1d": 86400, "3d": 259200, "7d": 604800, "1w": 604800,
}

# ギルドID -> イベントのリスト（新しいものが末尾）
_store: dict[str, list[dict[str, Any]]] = {}
_dirty = False


# ══════════════════════════════════════════════════════════════════
# ストレージ
# ══════════════════════════════════════════════════════════════════
def _load_store() -> None:
    global _store
    _store = load_json(DATA_PATH, {})


def _prune(events: list[dict]) -> list[dict]:
    cutoff = time.time() - MAX_AGE_DAYS * 86400
    kept = [e for e in events if e.get("t", 0) >= cutoff]
    return kept[-MAX_EVENTS_PER_GUILD:]


def record(
    guild_id: int,
    ev_type: str,
    *,
    actor: discord.abc.User | discord.Member | None = None,
    target: Any = None,
    detail: str = "",
    channel_id: int | None = None,
) -> None:
    """イベントを1件記録する。他 Cog からも呼べる。"""
    global _dirty
    gid = str(guild_id)
    bucket = _store.setdefault(gid, [])

    def _ident(obj: Any) -> dict[str, Any] | None:
        if obj is None:
            return None
        return {
            "id": getattr(obj, "id", None),
            "name": str(getattr(obj, "display_name", None) or getattr(obj, "name", None) or obj),
        }

    bucket.append({
        "t":      int(time.time()),
        "type":   ev_type,
        "actor":  _ident(actor),
        "target": _ident(target),
        "detail": detail[:400],
        "ch":     channel_id,
    })
    if len(bucket) > MAX_EVENTS_PER_GUILD + 200:
        _store[gid] = _prune(bucket)
    _dirty = True


def get_events(
    guild_id: int,
    *,
    since: float | None = None,
    actor_id: int | None = None,
    target_id: int | None = None,
    ev_type: str | None = None,
    channel_id: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """条件に合うイベントを新しい順で返す。admin_watch.py が判断材料に使う。"""
    events = list(_store.get(str(guild_id), []))
    out: list[dict] = []
    for e in reversed(events):
        if since is not None and e.get("t", 0) < since:
            break  # 新しい順に見ているので、ここから先は全て古い
        if ev_type and e.get("type") != ev_type:
            continue
        if actor_id and (e.get("actor") or {}).get("id") != actor_id:
            continue
        if target_id and (e.get("target") or {}).get("id") != target_id:
            continue
        if channel_id and e.get("ch") != channel_id:
            continue
        out.append(e)
        if limit and len(out) >= limit:
            break
    return out


# ══════════════════════════════════════════════════════════════════
# 表示
# ══════════════════════════════════════════════════════════════════
def _fmt_event(e: dict) -> str:
    label = TYPES.get(e["type"], e["type"])
    ts = f"<t:{e['t']}:R>"
    actor = e.get("actor")
    target = e.get("target")

    parts = [f"{label} {ts}"]
    if target:
        parts.append(f"対象: **{target['name']}**")
    if actor:
        parts.append(f"実行: **{actor['name']}**")
    line = " ・ ".join(parts)
    if e.get("detail"):
        line += f"\n　└ {e['detail'][:120]}"
    return line


class LogPager(discord.ui.View):
    def __init__(self, pages: list[discord.Embed], author_id: int) -> None:
        super().__init__(timeout=120)
        self.pages = pages
        self.page = 0
        self.author_id = author_id
        self._refresh()

    def _refresh(self) -> None:
        self.prev_btn.disabled = self.page == 0
        self.next_btn.disabled = self.page >= len(self.pages) - 1
        self.info_btn.label = f"{self.page + 1} / {len(self.pages)}"

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message("この一覧はあなた用ではありません。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.page -= 1
        self._refresh()
        await i.response.edit_message(embed=self.pages[self.page], view=self)

    @discord.ui.button(label="? / ?", style=discord.ButtonStyle.secondary, disabled=True)
    async def info_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.page += 1
        self._refresh()
        await i.response.edit_message(embed=self.pages[self.page], view=self)

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True


def _build_pages(events: list[dict], title: str, subtitle: str) -> list[discord.Embed]:
    if not events:
        return [create_embed(title, "該当するイベントはありませんでした。", discord.Color.dark_gray())]
    pages: list[discord.Embed] = []
    for i in range(0, len(events), PAGE_SIZE):
        chunk = events[i:i + PAGE_SIZE]
        embed = create_embed(
            title,
            f"{subtitle}\n\n" + "\n\n".join(_fmt_event(e) for e in chunk),
            discord.Color.blurple(),
        )
        embed.set_footer(text=f"全 {len(events)} 件")
        pages.append(embed)
    return pages


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class AuditTimeline(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        _load_store()
        self._flush.start()

    def cog_unload(self) -> None:
        self._flush.cancel()
        self._save_now()

    def _save_now(self) -> None:
        global _dirty
        if not _dirty:
            return
        for gid in list(_store.keys()):
            _store[gid] = _prune(_store[gid])
        save_json(DATA_PATH, _store)
        _dirty = False

    @tasks.loop(seconds=SAVE_INTERVAL_SEC)
    async def _flush(self) -> None:
        self._save_now()

    @_flush.before_loop
    async def _before_flush(self) -> None:
        await self.bot.wait_until_ready()

    # ── 監査ログから実行者を特定 ────────────────────────────────
    async def _executor(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int | None = None,
        *,
        delay: float = AUDIT_LOOKUP_DELAY,
    ) -> tuple[discord.abc.User | None, str]:
        """(実行者, 理由) を返す。取得できなければ (None, "")。"""
        if delay:
            await asyncio.sleep(delay)
        try:
            async for entry in guild.audit_logs(limit=6, action=action):
                if target_id is None or (entry.target and getattr(entry.target, "id", None) == target_id):
                    return entry.user, (entry.reason or "")
        except (discord.Forbidden, discord.HTTPException):
            pass
        return None, ""

    # ── リスナー ────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        age = (discord.utils.utcnow() - member.created_at).days
        record(member.guild.id, "member_join", target=member,
               detail=f"アカウント作成から {age} 日")

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        actor, reason = await self._executor(guild, discord.AuditLogAction.ban, user.id)
        record(guild.id, "member_ban", actor=actor, target=user,
               detail=reason or "理由なし")

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        actor, reason = await self._executor(guild, discord.AuditLogAction.unban, user.id)
        record(guild.id, "member_unban", actor=actor, target=user, detail=reason)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        # キックか自主退出かを監査ログで判別
        actor, reason = await self._executor(member.guild, discord.AuditLogAction.kick, member.id)
        if actor:
            record(member.guild.id, "member_kick", actor=actor, target=member,
                   detail=reason or "理由なし")
        else:
            record(member.guild.id, "member_leave", target=member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        # ロールの増減
        added = [r for r in after.roles if r not in before.roles]
        removed = [r for r in before.roles if r not in after.roles]
        if added or removed:
            actor, _ = await self._executor(
                after.guild, discord.AuditLogAction.member_role_update, after.id
            )
            if added:
                danger = [r for r in added if r.permissions.administrator]
                mark = "　⚠️ **管理者権限を含む**" if danger else ""
                record(after.guild.id, "role_grant", actor=actor, target=after,
                       detail=", ".join(r.name for r in added) + mark)
            if removed:
                record(after.guild.id, "role_revoke", actor=actor, target=after,
                       detail=", ".join(r.name for r in removed))

        # タイムアウト
        b_to = getattr(before, "timed_out_until", None)
        a_to = getattr(after, "timed_out_until", None)
        if a_to and a_to != b_to:
            actor, reason = await self._executor(
                after.guild, discord.AuditLogAction.member_update, after.id
            )
            record(after.guild.id, "member_timeout", actor=actor, target=after,
                   detail=f"解除予定 <t:{int(a_to.timestamp())}:R> {reason}")

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        actor, _ = await self._executor(
            channel.guild, discord.AuditLogAction.channel_create, channel.id
        )
        record(channel.guild.id, "channel_create", actor=actor, target=channel,
               channel_id=channel.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        actor, _ = await self._executor(
            channel.guild, discord.AuditLogAction.channel_delete, channel.id
        )
        record(channel.guild.id, "channel_delete", actor=actor, target=channel,
               channel_id=channel.id)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        actor, _ = await self._executor(
            role.guild, discord.AuditLogAction.role_create, role.id
        )
        record(role.guild.id, "role_create", actor=actor, target=role)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        actor, _ = await self._executor(
            role.guild, discord.AuditLogAction.role_delete, role.id
        )
        record(role.guild.id, "role_delete", actor=actor, target=role)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        if before.permissions.value == after.permissions.value:
            return
        actor, _ = await self._executor(
            after.guild, discord.AuditLogAction.role_update, after.id
        )
        gained = discord.Permissions(after.permissions.value & ~before.permissions.value)
        names = [n for n, v in gained if v]
        mark = "　⚠️ **管理者権限が追加された**" if after.permissions.administrator and not before.permissions.administrator else ""
        record(after.guild.id, "role_update", actor=actor, target=after,
               detail=(("追加: " + ", ".join(names[:6])) if names else "権限変更") + mark)

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        actor, _ = await self._executor(channel.guild, discord.AuditLogAction.webhook_create)
        record(channel.guild.id, "webhook_update", actor=actor, target=channel,
               channel_id=channel.id)

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        if not messages or not messages[0].guild:
            return
        ch = messages[0].channel
        record(messages[0].guild.id, "bulk_delete", target=ch,
               detail=f"{len(messages)} 件のメッセージが一括削除された",
               channel_id=getattr(ch, "id", None))

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        changes = []
        if before.name != after.name:
            changes.append(f"名前 {before.name} → {after.name}")
        if before.verification_level != after.verification_level:
            changes.append(f"認証レベル {before.verification_level} → {after.verification_level}")
        if before.mfa_level != after.mfa_level:
            changes.append(f"2要素認証要求 {before.mfa_level} → {after.mfa_level}")
        if not changes:
            return
        actor, _ = await self._executor(after, discord.AuditLogAction.guild_update)
        record(after.id, "guild_update", actor=actor, detail=" / ".join(changes))

    # ── コマンド ────────────────────────────────────────────────
    async def _show(self, ctx: commands.Context, events: list[dict], title: str, sub: str) -> None:
        pages = _build_pages(events, title, sub)
        if len(pages) == 1:
            await ctx.send(embed=pages[0])
        else:
            await ctx.send(embed=pages[0], view=LogPager(pages, ctx.author.id))

    @commands.group(name="log", invoke_without_command=True, brief="誰がいつ何をしたかの記録を検索")
    @commands.has_permissions(administrator=True)
    async def log_cmd(self, ctx: commands.Context) -> None:
        events = get_events(ctx.guild.id, limit=50)
        await self._show(ctx, events, "📜 監査タイムライン", "直近のイベント")

    @log_cmd.command(name="user", brief="特定ユーザーの行動記録を表示")
    @commands.has_permissions(administrator=True)
    async def log_user(self, ctx: commands.Context, member: discord.Member | discord.User) -> None:
        as_actor = get_events(ctx.guild.id, actor_id=member.id, limit=60)
        as_target = get_events(ctx.guild.id, target_id=member.id, limit=60)
        merged = sorted(
            {id(e): e for e in as_actor + as_target}.values(),
            key=lambda e: e["t"], reverse=True,
        )[:60]
        await self._show(
            ctx, merged, f"📜 {member.display_name} の行動記録",
            f"実行 {len(as_actor)} 件 / 対象 {len(as_target)} 件",
        )

    @log_cmd.command(name="range", brief="期間を指定して記録を表示")
    @commands.has_permissions(administrator=True)
    async def log_range(self, ctx: commands.Context, span: str = "24h") -> None:
        sec = RANGES.get(span.lower())
        if not sec:
            await ctx.send(embed=create_embed(
                "❌ 指定エラー",
                f"指定できる期間: {', '.join(f'`{k}`' for k in RANGES)}",
                discord.Color.red(),
            ))
            return
        events = get_events(ctx.guild.id, since=time.time() - sec, limit=80)
        await self._show(ctx, events, "📜 監査タイムライン", f"直近 {span} のイベント")

    @log_cmd.command(name="ch", aliases=["channel"], brief="チャンネル単位で記録を表示")
    @commands.has_permissions(administrator=True)
    async def log_channel(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        events = get_events(ctx.guild.id, channel_id=channel.id, limit=60)
        await self._show(ctx, events, f"📜 {channel.name} の記録", channel.mention)

    @log_cmd.command(name="type", brief="種別を指定して記録を表示")
    @commands.has_permissions(administrator=True)
    async def log_type(self, ctx: commands.Context, ev_type: str) -> None:
        if ev_type not in TYPES:
            await ctx.send(embed=create_embed(
                "❌ 種別エラー", "`!log types` で一覧を確認してください。", discord.Color.red(),
            ))
            return
        events = get_events(ctx.guild.id, ev_type=ev_type, limit=60)
        await self._show(ctx, events, f"📜 {TYPES[ev_type]}", f"種別: `{ev_type}`")

    @log_cmd.command(name="types", brief="記録している種別の一覧")
    @commands.has_permissions(administrator=True)
    async def log_types(self, ctx: commands.Context) -> None:
        body = "\n".join(f"{label} — `{key}`" for key, label in TYPES.items())
        await ctx.send(embed=create_embed("📜 記録している種別", body, discord.Color.blurple()))

    @log_cmd.command(name="stats", brief="記録件数の統計")
    @commands.has_permissions(administrator=True)
    async def log_stats(self, ctx: commands.Context) -> None:
        events = _store.get(str(ctx.guild.id), [])
        counts: dict[str, int] = {}
        for e in events:
            counts[e["type"]] = counts.get(e["type"], 0) + 1
        if not counts:
            await ctx.send(embed=create_embed(
                "📊 統計", "まだ記録がありません。", discord.Color.dark_gray()))
            return
        body = "\n".join(
            f"{TYPES.get(k, k)} … **{v}** 件"
            for k, v in sorted(counts.items(), key=lambda x: -x[1])
        )
        oldest = min(e["t"] for e in events)
        embed = create_embed("📊 監査タイムライン統計", body, discord.Color.blurple())
        embed.set_footer(text=f"合計 {len(events)} 件 / 最古 {MAX_AGE_DAYS} 日保持")
        embed.add_field(name="記録開始", value=f"<t:{oldest}:R>", inline=True)
        await ctx.send(embed=embed)

    @log_cmd.error
    async def log_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red(),
            ))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=create_embed(
                "❌ 引数エラー",
                "`!log` / `!log user @user` / `!log range 24h` / `!log ch #ch` / `!log type <種別>`",
                discord.Color.red(),
            ))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AuditTimeline(bot))
    print("[AuditLog] 監査タイムラインを読み込みました")
