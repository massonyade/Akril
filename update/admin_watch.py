"""
Akril — 管理者監視と自動封じ込め (S-1 + S-2)   [v4]

── 塞ぐ穴 ────────────────────────────────────────────────────────
utils.py:205 の is_trusted_member() は administrator 権限があれば無条件で True を返す。
その結果、v3 までは以下がすべて管理者を素通しさせていた:

  bot.py:161            メッセージ全フィルタ      → 即 return で全無効
  anti_raid_strict.py:95 招待リンク厳格排除        → 素通し
  security_suite.py:50   コマンドレート制限        → 免除

つまり管理者アカウントが1つ乗っ取られた時点で防御がほぼ全滅する。
このモジュールは管理者を「免除対象」ではなく「監視対象」として扱い、
危険操作を検知して封じ込める。

── 設計方針（ユーザー決定）──────────────────────────────────────
1. 凍結は必要なものだけ。管理者権限つきロールの付与など明確に危険な操作に限定する。
2. サーバーごとに設定できる。
3. 設定できるのは制作者のみ。管理者には触らせない。
   ← これは必須。想定脅威が「乗っ取られた管理者」である以上、
     管理者が設定を変えられると乗っ取り犯が真っ先に防御を無効化できてしまう。
   実装は config.json の owner_ids（Bot の持ち主）で判定する。

── 動作モード ────────────────────────────────────────────────────
  detect   … 検知して通知するだけ（既定・無害）
  freeze   … detect + 実行者から危険権限ロールを一時剥奪
  lockdown … freeze + サーバー全体を自動ロックダウン

コマンド（すべて制作者専用。管理者には存在しないように見える）:
  !watch / !watch on / !watch off / !watch mode <detect|freeze|lockdown>
  !watch trigger <名前> on|off / !watch threshold <名前> <回数> <秒>
  !watch frozen / !watch unfreeze @user / !watch exempt @user
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import discord
from discord.ext import commands

from utils import create_embed, load_json, save_json, is_owner_id, owner_ids
from update.audit_log import get_events, record

# 持ち主の判定は config.json の owner_ids を使う（utils.is_owner_id）

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin_watch_config.json")
STATE_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin_watch_state.json")

# audit_log.py が実行者を書き込むまでの待ち（あちらは 0.8 秒後に記録する）
AUDIT_SETTLE = 1.6
# 同じ (guild, actor, trigger) で連続発火させない秒数
TRIGGER_COOLDOWN = 90

MODE_DETECT   = "detect"
MODE_FREEZE   = "freeze"
MODE_LOCKDOWN = "lockdown"
MODES = (MODE_DETECT, MODE_FREEZE, MODE_LOCKDOWN)

MODE_LABEL = {
    MODE_DETECT:   "🔍 検知のみ（通知するだけ・無害）",
    MODE_FREEZE:   "🧊 凍結（危険権限ロールを一時剥奪）",
    MODE_LOCKDOWN: "🔒 ロックダウン（凍結＋サーバー全体を封鎖）",
}

# ── トリガー定義 ──────────────────────────────────────────────────
# instant  … 1回でも起きたら即発火（回数を数えない）
# ev_type  … audit_log の種別。回数系はこれを数える
TRIGGERS: dict[str, dict[str, Any]] = {
    "dangerous_role_grant": {
        "label":   "管理者権限つきロールの付与",
        "instant": True,
        "desc":    "administrator を持つロールを誰かに付与した",
    },
    "role_perm_escalation": {
        "label":   "既存ロールへの管理者権限追加",
        "instant": True,
        "desc":    "既にあるロールに administrator を後から足した",
    },
    "mass_ban": {
        "label":   "短時間の大量BAN",
        "instant": False,
        "ev_type": "member_ban",
        "default": (3, 60),
    },
    "mass_kick": {
        "label":   "短時間の大量キック",
        "instant": False,
        "ev_type": "member_kick",
        "default": (4, 60),
    },
    "mass_channel_delete": {
        "label":   "短時間の大量チャンネル削除",
        "instant": False,
        "ev_type": "channel_delete",
        "default": (3, 30),
    },
    "mass_role_delete": {
        "label":   "短時間の大量ロール削除",
        "instant": False,
        "ev_type": "role_delete",
        "default": (3, 30),
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled":    True,
    "mode":       MODE_DETECT,   # 既定は無害な検知のみ
    "notify_dm":  True,
    "triggers":   {k: True for k in TRIGGERS},
    "thresholds": {k: list(v["default"]) for k, v in TRIGGERS.items() if not v["instant"]},
    "exempt_ids": [],
}


def creator_only():
    """制作者以外にはコマンドが存在しないように見せる（CLAUDE.md ④ の規約）。

    内部関数名を is_owner_creator にしているのは意図的。
    dynamic_help.py:249 の _inspect_checks() はチェック関数の __qualname__ に
    "is_owner" が含まれるかで owner 権限を判定している。
    普通の名前にすると !help がこのコマンド群を「メンバー用」に分類してしまい、
    一般メンバーへ存在が露出する。
    """
    async def is_owner_creator(ctx: commands.Context) -> bool:
        if not is_owner_id(ctx.author.id):
            raise commands.CommandNotFound()
        return True
    return commands.check(is_owner_creator)


class AdminWatch(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._cfg: dict = load_json(CONFIG_PATH, {})
        self._state: dict = load_json(STATE_PATH, {})
        self._cooldown: dict[tuple[int, int, str], float] = {}

    # ── 設定 ────────────────────────────────────────────────────
    def cfg(self, guild_id: int) -> dict[str, Any]:
        gid = str(guild_id)
        cur = self._cfg.setdefault(gid, {})
        for k, v in DEFAULT_CONFIG.items():
            if k not in cur:
                cur[k] = (dict(v) if isinstance(v, dict) else
                          list(v) if isinstance(v, list) else v)
        # 後から追加されたトリガーを補完
        for k, meta in TRIGGERS.items():
            cur["triggers"].setdefault(k, True)
            if not meta["instant"]:
                cur["thresholds"].setdefault(k, list(meta["default"]))
        return cur

    def save_cfg(self) -> None:
        save_json(CONFIG_PATH, self._cfg)

    def save_state(self) -> None:
        save_json(STATE_PATH, self._state)

    # ── 判定ヘルパー ────────────────────────────────────────────
    def _protected(self, member: discord.Member) -> bool:
        """凍結してはいけない相手か。"""
        if is_owner_id(member.id):
            return True
        if member.id == member.guild.owner_id:
            return True
        if self.bot.user and member.id == self.bot.user.id:
            return True
        if member.id in self.cfg(member.guild.id).get("exempt_ids", []):
            return True
        return False

    def _on_cooldown(self, guild_id: int, actor_id: int, trigger: str) -> bool:
        key = (guild_id, actor_id, trigger)
        now = time.monotonic()
        if now - self._cooldown.get(key, 0.0) < TRIGGER_COOLDOWN:
            return True
        self._cooldown[key] = now
        return False

    # ── 発火処理 ────────────────────────────────────────────────
    async def _fire(
        self,
        guild: discord.Guild,
        actor: discord.Member | None,
        trigger: str,
        detail: str,
    ) -> None:
        cfg = self.cfg(guild.id)
        if not cfg["enabled"] or not cfg["triggers"].get(trigger, True):
            return
        if actor is None:
            return
        if self._on_cooldown(guild.id, actor.id, trigger):
            return

        meta = TRIGGERS[trigger]
        mode = cfg["mode"]
        actions: list[str] = ["検知・記録しました"]

        # ── 凍結 ──
        froze: list[str] = []
        if mode in (MODE_FREEZE, MODE_LOCKDOWN) and not self._protected(actor):
            froze = await self._freeze(guild, actor, f"AdminWatch: {meta['label']}")
            if froze:
                actions.append(f"危険権限ロール **{len(froze)}件** を一時剥奪しました")
            else:
                actions.append("剥奪対象の危険権限ロールはありませんでした")
        elif mode in (MODE_FREEZE, MODE_LOCKDOWN) and self._protected(actor):
            actions.append("対象が保護対象（サーバー所有者/制作者/除外指定）のため凍結は見送りました")

        # ── ロックダウン ──
        if mode == MODE_LOCKDOWN:
            n = await self._lockdown(guild)
            actions.append(f"**{n}件** のチャンネルを送信禁止にしました（`!sec unlock` で解除）")
            record(guild.id, "akril_lockdown", actor=actor,
                   detail=f"{meta['label']} により自動発動")

        # ── 通知 ──
        embed = discord.Embed(
            title=f"🚨 管理者監視 — {meta['label']}",
            description=detail,
            color=discord.Color.brand_red(),
        )
        embed.add_field(name="実行者", value=f"**{actor.display_name}** ({actor.mention})\n`{actor.id}`", inline=True)
        embed.add_field(name="サーバー", value=guild.name, inline=True)
        embed.add_field(name="動作モード", value=MODE_LABEL[mode], inline=False)
        embed.add_field(name="Akril の対応", value="\n".join(f"・{a}" for a in actions), inline=False)
        if froze:
            embed.add_field(name="剥奪したロール", value=", ".join(froze)[:1000], inline=False)
            embed.add_field(
                name="復旧方法",
                value=f"`!watch unfreeze {actor.id}` で元に戻せます。",
                inline=False,
            )
        embed.set_footer(text="この通知は制作者にのみ送信されます")

        await self._notify(guild, embed)

    async def _freeze(self, guild: discord.Guild, member: discord.Member, reason: str) -> list[str]:
        """危険権限を持つロールだけを剥奪し、復元用に記録する。"""
        me = guild.me
        targets = [
            r for r in member.roles
            if not r.is_default()
            and not r.managed
            and r.permissions.administrator
            and me and me.top_role > r
        ]
        if not targets:
            return []
        try:
            await member.remove_roles(*targets, reason=reason)
        except (discord.Forbidden, discord.HTTPException):
            return []

        g = self._state.setdefault(str(guild.id), {})
        g[str(member.id)] = {
            "roles":  [r.id for r in targets],
            "names":  [r.name for r in targets],
            "at":     int(time.time()),
            "reason": reason,
        }
        self.save_state()
        record(guild.id, "akril_freeze", target=member, detail=reason)
        return [r.name for r in targets]

    async def _lockdown(self, guild: discord.Guild) -> int:
        """security_admin.py の !sec lockdown と同じ処理を自動実行する。"""
        changed = 0
        for channel in guild.text_channels:
            ow = channel.overwrites_for(guild.default_role)
            if ow.send_messages is not False:
                ow.send_messages = False
                try:
                    await channel.set_permissions(
                        guild.default_role, overwrite=ow,
                        reason="AdminWatch: 自動ロックダウン",
                    )
                    changed += 1
                except (discord.Forbidden, discord.HTTPException):
                    pass
        return changed

    async def _notify(self, guild: discord.Guild, embed: discord.Embed) -> None:
        cfg = self.cfg(guild.id)
        if not cfg.get("notify_dm", True):
            return
        try:
            owner_id = next(iter(owner_ids()), None)
            if owner_id is None:
                return
            creator = self.bot.get_user(owner_id) or await self.bot.fetch_user(owner_id)
            if creator:
                await creator.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    # ── カウント系トリガーの判定 ────────────────────────────────
    async def _check_burst(self, guild: discord.Guild, trigger: str) -> None:
        cfg = self.cfg(guild.id)
        if not cfg["enabled"] or not cfg["triggers"].get(trigger, True):
            return

        # audit_log.py が実行者を書き込むのを待つ
        await asyncio.sleep(AUDIT_SETTLE)

        count, window = cfg["thresholds"].get(trigger, TRIGGERS[trigger]["default"])
        events = get_events(
            guild.id,
            ev_type=TRIGGERS[trigger]["ev_type"],
            since=time.time() - window,
        )
        by_actor: dict[int, int] = {}
        for e in events:
            aid = (e.get("actor") or {}).get("id")
            if aid:
                by_actor[aid] = by_actor.get(aid, 0) + 1

        for actor_id, n in by_actor.items():
            if n < count:
                continue
            actor = guild.get_member(actor_id)
            if actor is None:
                continue
            await self._fire(
                guild, actor, trigger,
                f"**{window} 秒以内に {n} 件** の操作を検知しました（閾値 {count} 件）。",
            )

    # ── リスナー ────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        added = [r for r in after.roles if r not in before.roles]
        dangerous = [r for r in added if r.permissions.administrator]
        if not dangerous:
            return

        cfg = self.cfg(after.guild.id)
        if not cfg["enabled"] or not cfg["triggers"].get("dangerous_role_grant", True):
            return

        await asyncio.sleep(AUDIT_SETTLE)
        evs = get_events(
            after.guild.id, ev_type="role_grant",
            target_id=after.id, since=time.time() - 30, limit=1,
        )
        actor_id = (evs[0].get("actor") or {}).get("id") if evs else None
        actor = after.guild.get_member(actor_id) if actor_id else None
        if actor is None:
            return

        await self._fire(
            after.guild, actor, "dangerous_role_grant",
            f"**{after.display_name}** に管理者権限を持つロール "
            f"{', '.join(f'`{r.name}`' for r in dangerous)} が付与されました。",
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role) -> None:
        if before.permissions.administrator or not after.permissions.administrator:
            return

        cfg = self.cfg(after.guild.id)
        if not cfg["enabled"] or not cfg["triggers"].get("role_perm_escalation", True):
            return

        await asyncio.sleep(AUDIT_SETTLE)
        evs = get_events(
            after.guild.id, ev_type="role_update",
            target_id=after.id, since=time.time() - 30, limit=1,
        )
        actor_id = (evs[0].get("actor") or {}).get("id") if evs else None
        actor = after.guild.get_member(actor_id) if actor_id else None
        if actor is None:
            return

        await self._fire(
            after.guild, actor, "role_perm_escalation",
            f"ロール `{after.name}` に **administrator 権限が後から追加** されました。\n"
            f"このロールを持つ全員が管理者になります。",
        )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.abc.User) -> None:
        await self._check_burst(guild, "mass_ban")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self._check_burst(member.guild, "mass_kick")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if channel.guild:
            await self._check_burst(channel.guild, "mass_channel_delete")

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self._check_burst(role.guild, "mass_role_delete")

    # ══════════════════════════════════════════════════════════════
    # コマンド（制作者専用）
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="watch", invoke_without_command=True, brief="管理者の危険操作を監視する設定")
    @creator_only()
    async def watch(self, ctx: commands.Context) -> None:
        cfg = self.cfg(ctx.guild.id)
        state = "🟢 有効" if cfg["enabled"] else "🔴 無効"

        trig_lines = []
        for key, meta in TRIGGERS.items():
            on = "🟢" if cfg["triggers"].get(key, True) else "🔴"
            if meta["instant"]:
                trig_lines.append(f"{on} `{key}` — {meta['label']}（即時）")
            else:
                c, w = cfg["thresholds"].get(key, meta["default"])
                trig_lines.append(f"{on} `{key}` — {meta['label']}（{w}秒に{c}件）")

        frozen = self._state.get(str(ctx.guild.id), {})

        embed = create_embed(
            "🛡️ 管理者監視 (AdminWatch)",
            f"状態: **{state}**\nモード: {MODE_LABEL[cfg['mode']]}",
            discord.Color.gold(),
        )
        embed.add_field(name="検知トリガー", value="\n".join(trig_lines), inline=False)
        embed.add_field(name="凍結中", value=f"{len(frozen)} 人", inline=True)
        embed.add_field(name="制作者DM通知", value="🟢 ON" if cfg["notify_dm"] else "🔴 OFF", inline=True)
        embed.add_field(
            name="コマンド",
            value=(
                "`!watch on` / `!watch off`\n"
                "`!watch mode <detect|freeze|lockdown>`\n"
                "`!watch trigger <名前> on|off`\n"
                "`!watch threshold <名前> <回数> <秒>`\n"
                "`!watch frozen` / `!watch unfreeze @user`\n"
                "`!watch exempt @user` — 監視除外のトグル"
            ),
            inline=False,
        )
        embed.set_footer(text="このコマンドは制作者専用です（管理者でも使用できません）")
        await ctx.send(embed=embed)

    @watch.command(name="on", brief="管理者監視を有効化")
    @creator_only()
    async def watch_on(self, ctx: commands.Context) -> None:
        self.cfg(ctx.guild.id)["enabled"] = True
        self.save_cfg()
        await ctx.send(embed=create_embed(
            "🟢 有効化", "このサーバーで管理者監視を有効にしました。", discord.Color.green()))

    @watch.command(name="off", brief="管理者監視を無効化")
    @creator_only()
    async def watch_off(self, ctx: commands.Context) -> None:
        self.cfg(ctx.guild.id)["enabled"] = False
        self.save_cfg()
        await ctx.send(embed=create_embed(
            "🔴 無効化", "このサーバーで管理者監視を無効にしました。", discord.Color.orange()))

    @watch.command(name="mode", brief="検知のみ/凍結/ロックダウンを切替")
    @creator_only()
    async def watch_mode(self, ctx: commands.Context, mode: str) -> None:
        mode = mode.lower()
        if mode not in MODES:
            await ctx.send(embed=create_embed(
                "❌ 指定エラー",
                "指定できるモード:\n" + "\n".join(f"`{m}` — {MODE_LABEL[m]}" for m in MODES),
                discord.Color.red(),
            ))
            return
        self.cfg(ctx.guild.id)["mode"] = mode
        self.save_cfg()
        warn = ""
        if mode == MODE_LOCKDOWN:
            warn = "\n\n⚠️ 誤検知した場合サーバー全体が送信禁止になります。まず `freeze` で運用することを推奨します。"
        await ctx.send(embed=create_embed(
            "⚙️ モード変更", f"モードを {MODE_LABEL[mode]} に変更しました。{warn}",
            discord.Color.green(),
        ))

    @watch.command(name="trigger", brief="検知トリガーの有効・無効")
    @creator_only()
    async def watch_trigger(self, ctx: commands.Context, name: str, state: str) -> None:
        if name not in TRIGGERS:
            await ctx.send(embed=create_embed(
                "❌ 指定エラー",
                "指定できるトリガー:\n" + "\n".join(f"`{k}` — {v['label']}" for k, v in TRIGGERS.items()),
                discord.Color.red(),
            ))
            return
        val = state.lower() in ("on", "true", "1", "有効")
        self.cfg(ctx.guild.id)["triggers"][name] = val
        self.save_cfg()
        await ctx.send(embed=create_embed(
            "⚙️ トリガー変更",
            f"`{name}`（{TRIGGERS[name]['label']}）を **{'有効' if val else '無効'}** にしました。",
            discord.Color.green(),
        ))

    @watch.command(name="threshold", brief="検知の閾値（回数と秒数）を変更")
    @creator_only()
    async def watch_threshold(self, ctx: commands.Context, name: str, count: int, window: int) -> None:
        if name not in TRIGGERS or TRIGGERS[name]["instant"]:
            await ctx.send(embed=create_embed(
                "❌ 指定エラー",
                "回数を設定できるトリガー:\n" + "\n".join(
                    f"`{k}` — {v['label']}" for k, v in TRIGGERS.items() if not v["instant"]
                ),
                discord.Color.red(),
            ))
            return
        if not (1 <= count <= 50) or not (5 <= window <= 3600):
            await ctx.send(embed=create_embed(
                "❌ 範囲エラー", "回数は 1〜50、秒数は 5〜3600 で指定してください。", discord.Color.red()))
            return
        self.cfg(ctx.guild.id)["thresholds"][name] = [count, window]
        self.save_cfg()
        await ctx.send(embed=create_embed(
            "⚙️ 閾値変更",
            f"`{name}` を **{window} 秒に {count} 件** で発火するようにしました。",
            discord.Color.green(),
        ))

    @watch.command(name="frozen", brief="権限凍結中のユーザー一覧")
    @creator_only()
    async def watch_frozen(self, ctx: commands.Context) -> None:
        frozen = self._state.get(str(ctx.guild.id), {})
        if not frozen:
            await ctx.send(embed=create_embed(
                "🧊 凍結中のユーザー", "現在いません。", discord.Color.dark_gray()))
            return
        lines = []
        for uid, info in frozen.items():
            member = ctx.guild.get_member(int(uid))
            name = member.display_name if member else f"（退出済み）`{uid}`"
            lines.append(
                f"**{name}** — <t:{info['at']}:R>\n"
                f"　└ 剥奪: {', '.join(info.get('names', []))}\n"
                f"　└ 復旧: `!watch unfreeze {uid}`"
            )
        await ctx.send(embed=create_embed(
            "🧊 凍結中のユーザー", "\n\n".join(lines), discord.Color.blue()))

    @watch.command(name="unfreeze", brief="凍結を解除してロールを復元")
    @creator_only()
    async def watch_unfreeze(self, ctx: commands.Context, member: discord.Member) -> None:
        g = self._state.get(str(ctx.guild.id), {})
        info = g.get(str(member.id))
        if not info:
            await ctx.send(embed=create_embed(
                "ℹ️ 対象外", f"{member.display_name} は凍結されていません。", discord.Color.blue()))
            return

        restored, failed = [], []
        for rid in info["roles"]:
            role = ctx.guild.get_role(rid)
            if not role:
                failed.append(f"`{rid}`（削除済み）")
                continue
            try:
                await member.add_roles(role, reason=f"AdminWatch: {ctx.author} により凍結解除")
                restored.append(role.name)
            except (discord.Forbidden, discord.HTTPException):
                failed.append(role.name)

        del g[str(member.id)]
        self.save_state()

        desc = f"{member.mention} の凍結を解除しました。"
        if restored:
            desc += f"\n\n**復元したロール:** {', '.join(restored)}"
        if failed:
            desc += f"\n**復元できなかったロール:** {', '.join(failed)}"
        await ctx.send(embed=create_embed("🔓 凍結解除", desc, discord.Color.green()))

    @watch.command(name="exempt", brief="監視除外のトグル")
    @creator_only()
    async def watch_exempt(self, ctx: commands.Context, member: discord.Member) -> None:
        cfg = self.cfg(ctx.guild.id)
        ids: list[int] = cfg.setdefault("exempt_ids", [])
        if member.id in ids:
            ids.remove(member.id)
            msg = f"{member.mention} を監視除外から**外しました**（再び監視対象になります）。"
        else:
            ids.append(member.id)
            msg = f"{member.mention} を監視除外に**追加しました**（凍結されなくなります）。"
        self.save_cfg()
        await ctx.send(embed=create_embed("⚙️ 監視除外", msg, discord.Color.green()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminWatch(bot))
    print("[AdminWatch] 管理者監視・自動封じ込めを読み込みました")
