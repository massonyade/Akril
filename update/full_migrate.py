"""
Akril — サーバー丸ごと引っ越し `!migrate`   [v4]

なぜ必要だったか:
  引っ越し用の機能は2つあったが、**それぞれ別のものしか運べなかった**。

    !clone      … チャンネル・ロール・絵文字などの「サーバー構造」
    !akrilmove  … トグル・セキュリティ・経済などの「Akril の設定」

  そのため `!akrilmove import` だけを実行すると、引き継ぎ先に
  同名のチャンネル・ロールが存在せず **未マッチが大量に出る**。
  （実際に「チャンネル 0個マッチ / 未マッチ 9個」という結果になった）

  このモジュールは両方を1つのファイルにまとめ、**正しい順序で**流し込む。

順序が重要:
    ① サーバー構造を復元（チャンネル・ロールを作る）
    ② Akril の設定を引き継ぐ（作られたチャンネル・ロールに名前で紐付く）
  この順にすることで未マッチがほぼ無くなる。逆順だと意味がない。

コマンド:
  !migrate              — ヘルプと保存済み一覧
  !migrate export       — サーバー構造＋Akril設定を1ファイルに書き出す（管理者）
  !migrate list         — 保存済み一覧
  !migrate info <ID>    — 中身の詳細
  !migrate import <ID>  — ①構造 → ②設定 の順で引き継ぐ（制作者専用・破壊的）
  !migrate delete <ID>  — 保存データを削除（制作者専用）

**過去のメンバーへ招待を送る機能は持たない。** 構造・設定・データのみを移す。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed, write_json_atomic, is_owner_id
from update._guard import ConfirmView
from update.server_clone import _backup as _clone_backup
from update.server_clone import _restore as _clone_restore
from update.akril_migrate import _export as _akril_export
from update.akril_migrate import _import as _akril_import

# 持ち主の判定は config.json の owner_ids を使う
UPD_DIR = os.path.dirname(os.path.abspath(__file__))
JST = timezone(timedelta(hours=9))
FORMAT_VERSION = 1


def creator_only():
    """制作者専用。内部関数名の "is_owner" は dynamic_help の権限判定に拾わせるため
    （詳細は admin_watch.py の同名関数のコメントを参照）。"""
    async def is_owner_creator(ctx: commands.Context) -> bool:
        if not is_owner_id(ctx.author.id):
            raise commands.CommandNotFound()
        return True
    return commands.check(is_owner_creator)


def _path(gid: int) -> str:
    return os.path.join(UPD_DIR, f"full_{gid}.json")


def _now() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


def _load(gid: int) -> dict | None:
    p = _path(gid)
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _list_all() -> list[tuple[int, dict]]:
    out = []
    for fn in sorted(os.listdir(UPD_DIR)):
        if not (fn.startswith("full_") and fn.endswith(".json")):
            continue
        try:
            gid = int(fn[5:-5])
        except ValueError:
            continue
        d = _load(gid)
        if d:
            out.append((gid, d))
    return out


def _summary(d: dict) -> dict[str, int]:
    clone = d.get("clone") or {}
    akril = d.get("akril") or {}
    return {
        "roles":      len(clone.get("roles", [])),
        "categories": len(clone.get("categories", [])),
        "channels":   len(clone.get("channels", [])),
        "emojis":     len(clone.get("emojis", [])),
        "stickers":   len(clone.get("stickers", [])),
        "settings":   len(clone.get("guild_settings") or {}),
        "toggles":    len(akril.get("toggles", {})),
        "ban":        len(akril.get("ban_list", [])),
        "extra":      len(akril.get("extra") or {}),
    }


class FullMigrate(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ══════════════════════════════════════════════════════════════
    @commands.group(name="migrate", invoke_without_command=True,
                    brief="サーバー構造とAkril設定をまとめて引っ越す")
    @commands.has_permissions(administrator=True)
    async def migrate(self, ctx: commands.Context) -> None:
        """サーバー構造とAkrilの設定をまとめて別サーバーへ移す機能です。"""
        saved = _list_all()
        embed = create_embed(
            "📦 サーバー丸ごと引っ越し",
            "**サーバー構造**と **Akril の設定**を1つにまとめて移します。\n"
            "`!clone` と `!akrilmove` を正しい順序で自動実行します。",
            discord.Color.blurple(),
        )
        embed.add_field(
            name="運ぶもの",
            value="**① サーバー構造** … カテゴリ・チャンネル・ロール・権限・絵文字・"
                  "スタンプ・サーバー設定（認証レベル/AFK/アイコン等）\n"
                  "**② Akril の設定** … トグル・セキュリティ・警告・自動BAN・"
                  "経済・実績・ショップなど",
            inline=False,
        )
        embed.add_field(
            name="使い方",
            value="**引っ越し元で**\n"
                  "```\n!migrate export\n```\n"
                  "**引っ越し先で**\n"
                  "```\n!migrate import <表示されたID>\n```",
            inline=False,
        )
        if saved:
            lines = [
                f"`{gid}` — {d.get('source_guild_name','?')}（{d.get('exported_at','?')}）"
                for gid, d in saved[:10]
            ]
            embed.add_field(name=f"保存済み（{len(saved)}件）", value="\n".join(lines), inline=False)
        else:
            embed.add_field(name="保存済み", value="まだありません", inline=False)
        embed.add_field(
            name="コマンド",
            value="`!migrate export` / `!migrate list` / `!migrate info <ID>`\n"
                  "`!migrate import <ID>` / `!migrate delete <ID>`",
            inline=False,
        )
        embed.set_footer(text="過去のメンバーへ招待を送る機能はありません。構造と設定のみを移します。")
        await ctx.send(embed=embed)

    # ── エクスポート ────────────────────────────────────────────
    @migrate.command(name="export", brief="サーバー構造とAkril設定をまとめて書き出す")
    @commands.has_permissions(administrator=True)
    async def migrate_export(self, ctx: commands.Context) -> None:
        """このサーバーの構造とAkrilの設定を1ファイルに書き出します。"""
        status = await ctx.send(embed=create_embed(
            "⏳ 書き出し中…", "サーバー構造を読み取っています（絵文字が多いと時間がかかります）",
            discord.Color.orange()))

        try:
            clone = await _clone_backup(ctx.guild)
        except Exception as e:
            await status.edit(embed=create_embed(
                "❌ サーバー構造の取得に失敗", f"```{e}```", discord.Color.red()))
            return

        await status.edit(embed=create_embed(
            "⏳ 書き出し中…", "Akril の設定を読み取っています", discord.Color.orange()))
        try:
            akril = _akril_export(ctx.guild)
        except Exception as e:
            await status.edit(embed=create_embed(
                "❌ Akril設定の取得に失敗", f"```{e}```", discord.Color.red()))
            return

        data = {
            "format_version":    FORMAT_VERSION,
            "source_guild_id":   ctx.guild.id,
            "source_guild_name": ctx.guild.name,
            "exported_at":       _now(),
            "clone":             clone,
            "akril":             akril,
        }
        path = _path(ctx.guild.id)
        try:
            write_json_atomic(path, data, indent=1)
        except OSError as e:
            await status.edit(embed=create_embed("❌ 保存に失敗", f"```{e}```", discord.Color.red()))
            return

        s = _summary(data)
        size = os.path.getsize(path) / 1024
        embed = create_embed(
            "✅ 書き出し完了",
            f"**{ctx.guild.name}** の構造と設定を保存しました。",
            discord.Color.green(),
        )
        embed.add_field(name="ID", value=f"`{ctx.guild.id}`", inline=True)
        embed.add_field(name="サイズ", value=f"{size:,.1f} KB", inline=True)
        embed.add_field(name="保存日時", value=data["exported_at"], inline=True)
        embed.add_field(
            name="① サーバー構造",
            value=f"ロール {s['roles']} / カテゴリ {s['categories']} / "
                  f"チャンネル {s['channels']}\n"
                  f"絵文字 {s['emojis']} / スタンプ {s['stickers']} / "
                  f"サーバー設定 {s['settings']}項目",
            inline=False,
        )
        embed.add_field(
            name="② Akril の設定",
            value=f"トグル {s['toggles']} / 自動BAN {s['ban']}件 / 追加設定 {s['extra']}種",
            inline=False,
        )
        embed.add_field(
            name="次にやること",
            value=f"引っ越し先のサーバーで\n```\n!migrate import {ctx.guild.id}\n```",
            inline=False,
        )
        await status.edit(embed=embed)

    # ── 一覧・詳細 ──────────────────────────────────────────────
    @migrate.command(name="list", brief="保存済みの引っ越しデータ一覧")
    @commands.has_permissions(administrator=True)
    async def migrate_list(self, ctx: commands.Context) -> None:
        """書き出し済みの引っ越しデータを一覧表示します。"""
        saved = _list_all()
        if not saved:
            await ctx.send(embed=create_embed(
                "📦 保存済みデータ", "まだありません。`!migrate export` で作成できます。",
                discord.Color.dark_gray()))
            return
        lines = []
        for gid, d in saved:
            s = _summary(d)
            size = os.path.getsize(_path(gid)) / 1024
            lines.append(
                f"**{d.get('source_guild_name','?')}**\n"
                f"　ID: `{gid}`　{size:,.1f} KB　{d.get('exported_at','?')}\n"
                f"　ch {s['channels']} / ロール {s['roles']} / 追加設定 {s['extra']}種"
            )
        await ctx.send(embed=create_embed(
            f"📦 保存済みデータ（{len(saved)}件）", "\n\n".join(lines)[:4000],
            discord.Color.blurple()))

    @migrate.command(name="info", brief="引っ越しデータの中身を確認")
    @commands.has_permissions(administrator=True)
    async def migrate_info(self, ctx: commands.Context, gid: int) -> None:
        """指定したIDの引っ越しデータの内訳を表示します。"""
        d = _load(gid)
        if not d:
            await ctx.send(embed=create_embed(
                "❌ 見つかりません", f"ID `{gid}` のデータはありません。", discord.Color.red()))
            return
        s = _summary(d)
        clone = d.get("clone") or {}
        akril = d.get("akril") or {}
        embed = create_embed(
            f"📦 {d.get('source_guild_name','?')}",
            f"ID `{gid}`　保存日時 {d.get('exported_at','?')}",
            discord.Color.blurple(),
        )
        embed.add_field(
            name="① サーバー構造",
            value=f"ロール **{s['roles']}** / カテゴリ **{s['categories']}** / "
                  f"チャンネル **{s['channels']}**\n"
                  f"絵文字 **{s['emojis']}** / スタンプ **{s['stickers']}**\n"
                  f"サーバー設定 **{s['settings']}** 項目"
                  f"（形式 v{clone.get('format_version','?')}）",
            inline=False,
        )
        extra = list((akril.get("extra") or {}).keys())
        embed.add_field(
            name="② Akril の設定",
            value=f"トグル **{s['toggles']}** / 自動BAN **{s['ban']}**件\n"
                  f"追加設定 **{s['extra']}** 種"
                  + (f"\n　{', '.join(x.replace('.json','') for x in extra[:12])}" if extra else ""),
            inline=False,
        )
        await ctx.send(embed=embed)

    # ── 引き継ぎ（本体）────────────────────────────────────────
    @migrate.command(name="import", brief="構造→設定の順でまとめて引き継ぐ")
    @creator_only()
    async def migrate_import(self, ctx: commands.Context, gid: int) -> None:
        """サーバー構造を復元してから、Akrilの設定を引き継ぎます。"""
        d = _load(gid)
        if not d:
            await ctx.send(embed=create_embed(
                "❌ 見つかりません",
                f"ID `{gid}` のデータはありません。`!migrate list` で確認してください。",
                discord.Color.red()))
            return

        s = _summary(d)
        warn = create_embed(
            "⚠️ サーバー丸ごと引っ越しの確認",
            f"**{d.get('source_guild_name','?')}** の内容をこのサーバーに流し込みます。\n\n"
            "**この操作は元に戻せません。**",
            discord.Color.red(),
        )
        warn.add_field(
            name="実行する順序",
            value="**① サーバー構造を復元**\n"
                  f"　ロール {s['roles']} / カテゴリ {s['categories']} / "
                  f"チャンネル {s['channels']} / 絵文字 {s['emojis']} を作成\n"
                  f"　サーバー設定 {s['settings']} 項目を適用\n"
                  "**② Akril の設定を引き継ぐ**\n"
                  f"　トグル {s['toggles']} / 自動BAN {s['ban']}件 / 追加設定 {s['extra']}種\n"
                  "　→ ①で作ったチャンネル・ロールに名前で紐付きます",
            inline=False,
        )
        warn.add_field(
            name="注意",
            value="・**このサーバーの既存のチャンネル・ロールと重複**する可能性があります\n"
                  "・Akril より上位のロールは作成・変更できません\n"
                  "・過去のメンバーへ招待を送る処理は**行いません**",
            inline=False,
        )
        view = ConfirmView(ctx.author.id, label="✅ 引っ越しを実行", timeout=60)
        prompt = await ctx.send(embed=warn, view=view)
        await view.wait()
        if view.confirmed is not True:
            return

        status = await ctx.send(embed=create_embed(
            "⏳ ① サーバー構造を復元中…", "しばらくお待ちください", discord.Color.orange()))

        async def on_status(text: str) -> None:
            try:
                await status.edit(embed=create_embed(
                    "⏳ ① サーバー構造を復元中…", text, discord.Color.orange()))
            except discord.HTTPException:
                pass

        # ── ① 構造 ──
        try:
            cstats = await _clone_restore(ctx.guild, d.get("clone") or {}, on_status)
        except Exception as e:
            await status.edit(embed=create_embed(
                "❌ サーバー構造の復元に失敗", f"```{e}```\n設定の引き継ぎは実行していません。",
                discord.Color.red()))
            return

        # ── ② 設定（①で作られたチャンネル・ロールに紐付く）──
        await status.edit(embed=create_embed(
            "⏳ ② Akril の設定を引き継ぎ中…", "作成したチャンネル・ロールに紐付けています",
            discord.Color.orange()))
        try:
            astats = _akril_import(ctx.guild, d.get("akril") or {})
        except Exception as e:
            await status.edit(embed=create_embed(
                "⚠️ 構造は復元できましたが設定の引き継ぎに失敗",
                f"```{e}```\n`!akrilmove import {gid}` を個別に試してください。",
                discord.Color.orange()))
            return

        result = create_embed(
            "✅ 引っ越し完了",
            f"**{d.get('source_guild_name','?')}** の構造と設定をこのサーバーに移しました。",
            discord.Color.green(),
        )
        result.add_field(
            name="① サーバー構造",
            value=f"ロール **{cstats.get('roles',0)}** / カテゴリ **{cstats.get('categories',0)}** / "
                  f"チャンネル **{cstats.get('channels',0)}**\n"
                  f"権限上書き **{cstats.get('overwrites',0)}** / 絵文字 **{cstats.get('emojis',0)}** / "
                  f"スタンプ **{cstats.get('stickers',0)}**\n"
                  f"サーバー設定 **{cstats.get('settings',0)}** 項目"
                  + (f"\n⚠️ エラー {cstats['errors']} 件" if cstats.get("errors") else ""),
            inline=False,
        )
        labels = astats.get("extra_labels") or []
        result.add_field(
            name="② Akril の設定",
            value=f"トグル **{astats.get('toggles',0)}** / チャンネル **{astats.get('channels',0)}** / "
                  f"ロール **{astats.get('roles',0)}**\n"
                  f"警告 **{astats.get('warn',0)}**人分 / 自動BAN **{astats.get('ban',0)}**件 / "
                  f"追加設定 **{astats.get('extra',0)}**種"
                  + (f"\n　{', '.join(labels[:10])}" if labels else ""),
            inline=False,
        )
        um_ch = astats.get("unmatched_ch", 0)
        um_rl = astats.get("unmatched_role", 0)
        if um_ch or um_rl:
            result.add_field(
                name="⚠️ 紐付かなかったもの",
                value=f"チャンネル {um_ch} / ロール {um_rl}\n"
                      "①で作れなかったもの（Akrilより上位のロール等）が原因です。\n"
                      "`!settings` と `!setup` で確認してください。",
                inline=False,
            )
        else:
            result.add_field(
                name="🎉 紐付け",
                value="すべてのチャンネル・ロールが正しく紐付きました。",
                inline=False,
            )
        result.add_field(
            name="手動で有効化が必要なもの",
            value="Bump通知 → `!bump on`\n人数制限 → `!limit on`\n"
                  "ダッシュボード → `!dashboard setup`",
            inline=False,
        )
        result.set_footer(text=f"{_now()} JST  |  Akril サーバー丸ごと引っ越し")
        await status.edit(embed=result)

    @migrate.command(name="delete", brief="保存した引っ越しデータを削除")
    @creator_only()
    async def migrate_delete(self, ctx: commands.Context, gid: int) -> None:
        """指定したIDの引っ越しデータを削除します。"""
        p = _path(gid)
        if not os.path.exists(p):
            await ctx.send(embed=create_embed(
                "❌ 見つかりません", f"ID `{gid}` のデータはありません。", discord.Color.red()))
            return
        try:
            os.remove(p)
        except OSError as e:
            await ctx.send(embed=create_embed("❌ 削除に失敗", f"```{e}```", discord.Color.red()))
            return
        await ctx.send(embed=create_embed(
            "🗑️ 削除しました", f"ID `{gid}` の引っ越しデータを削除しました。",
            discord.Color.green()))

    @migrate.error
    async def migrate_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=create_embed(
                "❌ 引数エラー",
                "IDは数字で指定してください。\n```\n!migrate import 123456789012345678\n```\n"
                "`!migrate list` で保存済みのIDを確認できます。",
                discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FullMigrate(bot))
    print("[FullMigrate] サーバー丸ごと引っ越し (!migrate) を読み込みました")
