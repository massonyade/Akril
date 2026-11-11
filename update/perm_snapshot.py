"""
Akril — 権限スナップショットと差分ロールバック (S-3)   [v4]

v3 までの問題:
  server_clone.py はサーバー構造の複製・復元ができるが粒度が粗く、
  「荒らされた分だけ戻す」ができない（実質は全消し再構築になる）。

このモジュールは毎日 JST 00:00 にロール権限とチャンネル権限オーバーライドだけを
スナップショットし、差分プレビュー付きで巻き戻せるようにする。

  取得: 1日1回（JST 00:00）＋ `!snap now` の手動取得
  保持: 3日間（それより古いものは自動削除）
  保存先: update/snapshots/<guild_id>/<YYYY-MM-DD_HHMM>.json

コマンド:
  !snap                  — 状態とスナップショット一覧
  !snap now              — 今すぐ取得（管理者）
  !snap list             — 一覧
  !snap diff <番号>      — 現在との差分を表示
  !snap rollback <番号>  — 差分プレビュー → 確認 → 権限を巻き戻す（制作者専用）

ロールバックで戻すもの:
  ・既存ロールの権限値
  ・既存チャンネルの権限オーバーライド
削除されたロール/チャンネルの再作成は行わない（メンバー割り当てが復元できず
かえって混乱するため）。差分には「復元できないもの」として明示する。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, time as dt_time, timedelta, timezone

import discord
from discord.ext import commands, tasks

from utils import create_embed, write_json_atomic, is_owner_id
from update._guard import ConfirmView
from update.audit_log import record

# 持ち主の判定は config.json の owner_ids を使う

JST = timezone(timedelta(hours=9))
SNAPSHOT_TIME = dt_time(hour=0, minute=0, second=0, tzinfo=JST)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SNAP_DIR = os.path.join(BASE_DIR, "snapshots")

RETENTION_DAYS = 3      # ユーザー指定: 3日で削除
FORMAT_VERSION = 1


def creator_only():
    """制作者専用。内部関数名の "is_owner" は dynamic_help の権限判定に拾わせるため
    （詳細は admin_watch.py の同名関数のコメントを参照）。"""
    async def is_owner_creator(ctx: commands.Context) -> bool:
        if not is_owner_id(ctx.author.id):
            raise commands.CommandNotFound()
        return True
    return commands.check(is_owner_creator)


# ══════════════════════════════════════════════════════════════════
# スナップショットの取得・保存
# ══════════════════════════════════════════════════════════════════
def _guild_dir(guild_id: int) -> str:
    path = os.path.join(SNAP_DIR, str(guild_id))
    os.makedirs(path, exist_ok=True)
    return path


def build_snapshot(guild: discord.Guild) -> dict:
    """ロール権限とチャンネルオーバーライドだけを軽量に切り出す。"""
    snap = {
        "format":     FORMAT_VERSION,
        "guild_id":   guild.id,
        "guild_name": guild.name,
        "taken_at":   int(time.time()),
        "roles":      [],
        "channels":   [],
    }

    for r in guild.roles:
        snap["roles"].append({
            "id":          r.id,
            "name":        r.name,
            "permissions": r.permissions.value,
            "position":    r.position,
            "color":       r.color.value,
            "hoist":       r.hoist,
            "mentionable": r.mentionable,
            "managed":     r.managed,
            "default":     r.is_default(),
        })

    for ch in guild.channels:
        overwrites = []
        for target, ow in ch.overwrites.items():
            allow, deny = ow.pair()
            overwrites.append({
                "id":    target.id,
                "type":  "role" if isinstance(target, discord.Role) else "member",
                "name":  getattr(target, "name", str(target.id)),
                "allow": allow.value,
                "deny":  deny.value,
            })
        snap["channels"].append({
            "id":         ch.id,
            "name":       ch.name,
            "type":       str(ch.type),
            "overwrites": overwrites,
        })

    return snap


def save_snapshot(guild: discord.Guild, *, manual: bool = False) -> str:
    snap = build_snapshot(guild)
    snap["manual"] = manual
    stamp = datetime.now(JST).strftime("%Y-%m-%d_%H%M")
    suffix = "_manual" if manual else ""
    path = os.path.join(_guild_dir(guild.id), f"{stamp}{suffix}.json")
    write_json_atomic(path, snap, indent=1)
    return path


def prune_snapshots(guild_id: int) -> int:
    """保持期間を過ぎたスナップショットを削除して、削除件数を返す。"""
    d = _guild_dir(guild_id)
    cutoff = time.time() - RETENTION_DAYS * 86400
    removed = 0
    for name in os.listdir(d):
        if not name.endswith(".json"):
            continue
        path = os.path.join(d, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            pass
    return removed


def list_snapshots(guild_id: int) -> list[tuple[str, str, dict]]:
    """(ファイル名, パス, メタ情報) を新しい順で返す。"""
    d = _guild_dir(guild_id)
    out = []
    for name in sorted(os.listdir(d), reverse=True):
        if not name.endswith(".json"):
            continue
        path = os.path.join(d, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                snap = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        out.append((name, path, snap))
    return out


# ══════════════════════════════════════════════════════════════════
# 差分
# ══════════════════════════════════════════════════════════════════
def _perm_names(value: int) -> set[str]:
    return {n for n, v in discord.Permissions(value) if v}


def diff_snapshot(guild: discord.Guild, snap: dict) -> dict:
    """スナップショットと現在の状態の差分を求める。"""
    cur = build_snapshot(guild)

    old_roles = {r["id"]: r for r in snap["roles"]}
    new_roles = {r["id"]: r for r in cur["roles"]}
    old_chs   = {c["id"]: c for c in snap["channels"]}
    new_chs   = {c["id"]: c for c in cur["channels"]}

    result: dict = {
        "role_perm_changed": [],   # 権限が変わったロール
        "roles_deleted":     [],   # スナップショット後に消えたロール
        "roles_added":       [],   # スナップショット後に増えたロール
        "ch_ow_changed":     [],   # オーバーライドが変わったチャンネル
        "chs_deleted":       [],
        "chs_added":         [],
    }

    for rid, old in old_roles.items():
        new = new_roles.get(rid)
        if new is None:
            result["roles_deleted"].append(old)
            continue
        if old["permissions"] != new["permissions"]:
            o, n = _perm_names(old["permissions"]), _perm_names(new["permissions"])
            result["role_perm_changed"].append({
                "id": rid, "name": new["name"],
                "gained": sorted(n - o), "lost": sorted(o - n),
                "old": old["permissions"], "new": new["permissions"],
            })
    for rid, new in new_roles.items():
        if rid not in old_roles:
            result["roles_added"].append(new)

    for cid, old in old_chs.items():
        new = new_chs.get(cid)
        if new is None:
            result["chs_deleted"].append(old)
            continue
        o = {(w["id"], w["allow"], w["deny"]) for w in old["overwrites"]}
        n = {(w["id"], w["allow"], w["deny"]) for w in new["overwrites"]}
        if o != n:
            result["ch_ow_changed"].append({
                "id": cid, "name": new["name"],
                "old": old["overwrites"], "new": new["overwrites"],
            })
    for cid, new in new_chs.items():
        if cid not in old_chs:
            result["chs_added"].append(new)

    return result


def diff_is_empty(d: dict) -> bool:
    return not any(d.values())


def format_diff(d: dict, guild: discord.Guild) -> discord.Embed:
    if diff_is_empty(d):
        return create_embed(
            "✅ 差分なし",
            "スナップショット時点と現在で、権限に違いはありません。",
            discord.Color.green(),
        )

    embed = create_embed(
        "🔍 スナップショットとの差分",
        "「現在」がスナップショット時点からどう変わったかを表示しています。",
        discord.Color.orange(),
    )

    if d["role_perm_changed"]:
        lines = []
        for c in d["role_perm_changed"][:8]:
            bits = []
            if c["gained"]:
                mark = " ⚠️" if "administrator" in c["gained"] else ""
                bits.append(f"➕ {', '.join(c['gained'][:5])}{mark}")
            if c["lost"]:
                bits.append(f"➖ {', '.join(c['lost'][:5])}")
            lines.append(f"**{c['name']}**\n　{' / '.join(bits)}")
        embed.add_field(
            name=f"🔧 権限が変わったロール（{len(d['role_perm_changed'])}件）",
            value="\n".join(lines)[:1024], inline=False,
        )

    if d["ch_ow_changed"]:
        names = ", ".join(f"`{c['name']}`" for c in d["ch_ow_changed"][:15])
        embed.add_field(
            name=f"📝 権限上書きが変わったチャンネル（{len(d['ch_ow_changed'])}件）",
            value=names[:1024], inline=False,
        )

    if d["roles_deleted"]:
        embed.add_field(
            name=f"🗑️ 消えたロール（{len(d['roles_deleted'])}件・復元不可）",
            value=", ".join(f"`{r['name']}`" for r in d["roles_deleted"][:15])[:1024],
            inline=False,
        )
    if d["chs_deleted"]:
        embed.add_field(
            name=f"🗑️ 消えたチャンネル（{len(d['chs_deleted'])}件・復元不可）",
            value=", ".join(f"`{c['name']}`" for c in d["chs_deleted"][:15])[:1024],
            inline=False,
        )
    if d["roles_added"]:
        embed.add_field(
            name=f"➕ 増えたロール（{len(d['roles_added'])}件・そのまま残ります）",
            value=", ".join(f"`{r['name']}`" for r in d["roles_added"][:15])[:1024],
            inline=False,
        )
    if d["chs_added"]:
        embed.add_field(
            name=f"➕ 増えたチャンネル（{len(d['chs_added'])}件・そのまま残ります）",
            value=", ".join(f"`{c['name']}`" for c in d["chs_added"][:15])[:1024],
            inline=False,
        )

    embed.set_footer(text="ロールバックで戻せるのは「権限」と「権限上書き」のみです")
    return embed


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class PermSnapshot(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        os.makedirs(SNAP_DIR, exist_ok=True)
        self.daily_snapshot.start()

    def cog_unload(self) -> None:
        self.daily_snapshot.cancel()

    @tasks.loop(time=SNAPSHOT_TIME)
    async def daily_snapshot(self) -> None:
        """毎日 JST 00:00 に全サーバーのスナップショットを取得する。"""
        taken = 0
        for guild in self.bot.guilds:
            try:
                save_snapshot(guild)
                prune_snapshots(guild.id)
                taken += 1
            except Exception as e:  # noqa: BLE001 — 1サーバーの失敗で全体を止めない
                print(f"[PermSnapshot] {guild.name} の取得に失敗: {e}")
        print(f"[PermSnapshot] 定期スナップショット完了（{taken} サーバー）")

    @daily_snapshot.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    # ── コマンド ────────────────────────────────────────────────
    @commands.group(name="snap", invoke_without_command=True, brief="権限スナップショットの状態と次回取得")
    @commands.has_permissions(administrator=True)
    async def snap(self, ctx: commands.Context) -> None:
        snaps = list_snapshots(ctx.guild.id)
        nxt = datetime.now(JST).replace(hour=0, minute=0, second=0) + timedelta(days=1)

        embed = create_embed(
            "📸 権限スナップショット",
            "ロール権限とチャンネル権限上書きを毎日保存し、差分だけ巻き戻せます。",
            discord.Color.blurple(),
        )
        embed.add_field(name="取得タイミング", value="毎日 **JST 00:00**", inline=True)
        embed.add_field(name="保持期間", value=f"**{RETENTION_DAYS} 日**", inline=True)
        embed.add_field(name="保存数", value=f"**{len(snaps)}** 件", inline=True)
        embed.add_field(name="次回取得", value=f"<t:{int(nxt.timestamp())}:R>", inline=False)
        if snaps:
            latest = snaps[0][2]
            embed.add_field(
                name="最新スナップショット",
                value=f"<t:{latest['taken_at']}:R>　ロール {len(latest['roles'])} / "
                      f"チャンネル {len(latest['channels'])}",
                inline=False,
            )
        embed.add_field(
            name="コマンド",
            value="`!snap now` / `!snap list` / `!snap diff <番号>` / `!snap rollback <番号>`",
            inline=False,
        )
        await ctx.send(embed=embed)

    @snap.command(name="now", brief="今すぐスナップショットを取得")
    @commands.has_permissions(administrator=True)
    async def snap_now(self, ctx: commands.Context) -> None:
        path = save_snapshot(ctx.guild, manual=True)
        removed = prune_snapshots(ctx.guild.id)
        snap = build_snapshot(ctx.guild)
        await ctx.send(embed=create_embed(
            "📸 スナップショットを取得しました",
            f"ロール **{len(snap['roles'])}** 件 / チャンネル **{len(snap['channels'])}** 件を保存しました。\n"
            f"ファイル: `{os.path.basename(path)}`"
            + (f"\n保持期間を過ぎた {removed} 件を削除しました。" if removed else ""),
            discord.Color.green(),
        ))

    @snap.command(name="list", brief="保存済みスナップショットの一覧")
    @commands.has_permissions(administrator=True)
    async def snap_list(self, ctx: commands.Context) -> None:
        snaps = list_snapshots(ctx.guild.id)
        if not snaps:
            await ctx.send(embed=create_embed(
                "📸 スナップショット一覧",
                "まだ保存されていません。`!snap now` で今すぐ取得できます。",
                discord.Color.dark_gray(),
            ))
            return
        lines = []
        for i, (name, _path, snap) in enumerate(snaps, 1):
            kind = "手動" if snap.get("manual") else "定期"
            lines.append(
                f"**{i}.** <t:{snap['taken_at']}:f>（{kind}）\n"
                f"　└ ロール {len(snap['roles'])} / チャンネル {len(snap['channels'])}　`{name}`"
            )
        await ctx.send(embed=create_embed(
            "📸 スナップショット一覧",
            "\n".join(lines) + f"\n\n`!snap diff <番号>` で現在との差分を確認できます。",
            discord.Color.blurple(),
        ))

    @snap.command(name="diff", brief="現在との権限差分を表示")
    @commands.has_permissions(administrator=True)
    async def snap_diff(self, ctx: commands.Context, index: int = 1) -> None:
        snaps = list_snapshots(ctx.guild.id)
        if not (1 <= index <= len(snaps)):
            await ctx.send(embed=create_embed(
                "❌ 指定エラー",
                f"1〜{len(snaps)} の番号を指定してください（`!snap list` で確認）。",
                discord.Color.red(),
            ))
            return
        _name, _path, snap = snaps[index - 1]
        d = diff_snapshot(ctx.guild, snap)
        embed = format_diff(d, ctx.guild)
        embed.set_author(name=f"スナップショット #{index}（{datetime.fromtimestamp(snap['taken_at']).strftime('%m/%d %H:%M')}）")
        await ctx.send(embed=embed)

    @snap.command(name="rollback", brief="権限をスナップショット時点に巻き戻す")
    @creator_only()
    async def snap_rollback(self, ctx: commands.Context, index: int = 1) -> None:
        snaps = list_snapshots(ctx.guild.id)
        if not (1 <= index <= len(snaps)):
            await ctx.send(embed=create_embed(
                "❌ 指定エラー", f"1〜{len(snaps)} の番号を指定してください。", discord.Color.red()))
            return

        _name, _path, snap = snaps[index - 1]
        d = diff_snapshot(ctx.guild, snap)
        if diff_is_empty(d):
            await ctx.send(embed=format_diff(d, ctx.guild))
            return

        n_roles = len(d["role_perm_changed"])
        n_chs = len(d["ch_ow_changed"])
        preview = format_diff(d, ctx.guild)
        preview.title = "⚠️ ロールバック確認"
        preview.color = discord.Color.red()
        preview.description = (
            f"<t:{snap['taken_at']}:f> 時点の権限に巻き戻します。\n\n"
            f"**変更されるもの**: ロール {n_roles} 件 / チャンネル {n_chs} 件\n"
            "消えたロール・チャンネルの再作成は行いません。"
        )

        view = ConfirmView(ctx.author.id, label="↩️ 巻き戻す", timeout=45)
        await ctx.send(embed=preview, view=view)
        await view.wait()
        if view.confirmed is not True:
            return

        status = await ctx.send(embed=create_embed(
            "⏳ 実行中", "権限を巻き戻しています…", discord.Color.orange()))

        ok_roles, ng_roles, ok_chs, ng_chs = 0, 0, 0, 0
        reason = f"Akril rollback by {ctx.author}"

        for c in d["role_perm_changed"]:
            role = ctx.guild.get_role(c["id"])
            if not role or role.managed:
                ng_roles += 1
                continue
            try:
                await role.edit(permissions=discord.Permissions(c["old"]), reason=reason)
                ok_roles += 1
            except (discord.Forbidden, discord.HTTPException):
                ng_roles += 1

        for c in d["ch_ow_changed"]:
            channel = ctx.guild.get_channel(c["id"])
            if not channel:
                ng_chs += 1
                continue
            failed = False
            for w in c["old"]:
                target = (ctx.guild.get_role(w["id"]) if w["type"] == "role"
                          else ctx.guild.get_member(w["id"]))
                if target is None:
                    continue
                try:
                    await channel.set_permissions(
                        target,
                        overwrite=discord.PermissionOverwrite.from_pair(
                            discord.Permissions(w["allow"]),
                            discord.Permissions(w["deny"]),
                        ),
                        reason=reason,
                    )
                except (discord.Forbidden, discord.HTTPException):
                    failed = True
            ok_chs += 0 if failed else 1
            ng_chs += 1 if failed else 0

        record(ctx.guild.id, "akril_rollback", actor=ctx.author,
               detail=f"#{index} へ巻き戻し（ロール {ok_roles} / ch {ok_chs}）")

        await status.edit(embed=create_embed(
            "↩️ ロールバック完了",
            f"**ロール権限**: 復元 {ok_roles} 件 / 失敗 {ng_roles} 件\n"
            f"**チャンネル権限上書き**: 復元 {ok_chs} 件 / 失敗 {ng_chs} 件\n\n"
            + ("消えたロール・チャンネルは再作成していません。必要なら手動で作成してください。"
               if d["roles_deleted"] or d["chs_deleted"] else ""),
            discord.Color.green(),
        ))

    @snap.error
    async def snap_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, commands.BadArgument):
            await ctx.send(embed=create_embed(
                "❌ 引数エラー", "番号は数字で指定してください（`!snap list` で確認）。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PermSnapshot(bot))
    print(f"[PermSnapshot] 権限スナップショットを読み込みました（JST 00:00 / {RETENTION_DAYS}日保持）")
