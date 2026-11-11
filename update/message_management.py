"""
Akril — メッセージ管理システム
特定ユーザーのメッセージを削除する。

使い方:
  !purge_user @user              ← 現在のchで直近100件を対象に削除
  !purge_user @user 50           ← 現在のchで直近50件を対象に削除
  !purge_user @user 50 #ch       ← 指定chで直近50件を対象に削除
  !purge_user @user 50 all       ← 全chで直近50件/chを対象に削除

対応メッセージ種別:
  通常テキスト / 埋め込み（embed）/ 添付ファイル / スタンプ / リアクション付き
"""
from __future__ import annotations

import asyncio
from datetime import timedelta, timezone

import discord
from discord.ext import commands

from utils import create_embed

JST = timezone(timedelta(hours=9))


class MessageManagement(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    @commands.command(name="purge_user")
    @commands.has_permissions(manage_messages=True)
    async def purge_user(
        self,
        ctx:        commands.Context,
        user_input: str,
        limit:      int = 100,
        *,
        target: str | None = None,
    ) -> None:
        """
        特定ユーザーのメッセージを削除する（埋め込みメッセージ含む全種別対応）。
        @メンション・ユーザーID・ユーザー名 のいずれかで指定可能。
        """
        if limit < 1 or limit > 10000:
            await ctx.send(embed=self._e(
                "❌ 無効な件数",
                "1〜10000 の範囲で指定してください。",
                discord.Color.red(),
            ))
            return

        # ── ユーザー解決（メンション / ID / 名前）────────────────────
        target_id: int | None = None
        display_name = user_input

        # メンション形式 <@123> または <@!123>
        if user_input.startswith("<@") and user_input.endswith(">"):
            try:
                target_id = int(user_input[2:-1].lstrip("!"))
            except ValueError:
                pass
        # 数字のみ → ユーザーID直接指定
        elif user_input.isdigit():
            target_id = int(user_input)

        if target_id:
            # サーバー内で検索
            member = ctx.guild.get_member(target_id)
            if member:
                display_name = member.display_name
            else:
                # 退出済みでもIDは有効 → fetch_user で名前だけ取得
                try:
                    fetched = await self.bot.fetch_user(target_id)
                    display_name = fetched.name
                except (discord.NotFound, discord.HTTPException):
                    display_name = f"ID:{target_id}"
        else:
            # 名前でサーバー内を検索
            found = discord.utils.find(
                lambda m: m.name.lower() == user_input.lower()
                or m.display_name.lower() == user_input.lower(),
                ctx.guild.members,
            )
            if not found:
                await ctx.send(embed=self._e(
                    "❌ ユーザーが見つかりません",
                    "以下のいずれかで指定してください：\n"
                    "・`@メンション`\n"
                    "・`ユーザーID`（例: `123456789012345678`）\n"
                    "・`ユーザー名`",
                    discord.Color.red(),
                ))
                return
            target_id    = found.id
            display_name = found.display_name

        # ── ターゲットチャンネルの解決 ──────────────────────────────
        channels: list[discord.TextChannel] = []

        if target is None:
            channels  = [ctx.channel]
            scope_str = ctx.channel.mention

        elif target.strip().lower() == "all":
            channels  = [
                ch for ch in ctx.guild.channels
                if isinstance(ch, discord.TextChannel)
            ]
            scope_str = f"全チャンネル（{len(channels)}ch）"

        else:
            ch_resolved: discord.TextChannel | None = None
            raw = target.strip()
            if raw.startswith("<#") and raw.endswith(">"):
                try:
                    ch_resolved = ctx.guild.get_channel(int(raw[2:-1]))
                except ValueError:
                    pass
            else:
                ch_resolved = discord.utils.get(ctx.guild.text_channels, name=raw.lstrip("#"))

            if not ch_resolved:
                await ctx.send(embed=self._e(
                    "❌ チャンネルが見つかりません",
                    f"`{target}` というチャンネルは存在しません。\n"
                    "`#チャンネル名` または `all` を指定してください。",
                    discord.Color.red(),
                ))
                return

            channels  = [ch_resolved]
            scope_str = ch_resolved.mention

        if not channels:
            await ctx.send(embed=self._e("❌ チャンネルなし", "削除対象のチャンネルがありません。", discord.Color.red()))
            return

        # ── 確認プログレス表示 ───────────────────────────────────────
        prog = await ctx.send(embed=discord.Embed(
            title="🗑️ 削除中...",
            description=(
                f"**{display_name}** のメッセージを削除しています...\n"
                f"対象: {scope_str}\n"
                f"検索件数: 各ch {limit}件"
            ),
            color=discord.Color.orange(),
        ))

        # ── 削除フィルター（全種別対応）──────────────────────────────
        def is_target(m: discord.Message) -> bool:
            return m.author.id == target_id

        # ── 各チャンネルで削除実行 ───────────────────────────────────
        total_deleted = 0
        ch_results:   list[tuple[discord.TextChannel, int]] = []
        errors:       list[str] = []

        for i, ch in enumerate(channels, 1):
            if len(channels) > 1 and i % 5 == 0:
                try:
                    await prog.edit(embed=discord.Embed(
                        title="🗑️ 削除中...",
                        description=(
                            f"**{display_name}** のメッセージを削除しています...\n"
                            f"進捗: {i}/{len(channels)} チャンネル完了\n"
                            f"削除済み: {total_deleted}件"
                        ),
                        color=discord.Color.orange(),
                    ))
                except discord.HTTPException:
                    pass

            try:
                deleted = await ch.purge(
                    limit=limit,
                    check=is_target,
                    bulk=True,
                    oldest_first=False,
                )
                count = len(deleted)
                total_deleted += count
                if count > 0:
                    ch_results.append((ch, count))

            except discord.Forbidden:
                errors.append(f"{ch.mention}: 権限不足")
            except discord.HTTPException as e:
                errors.append(f"{ch.mention}: {e}")

            if len(channels) > 1:
                await asyncio.sleep(0.5)

        # ── 結果レポート ─────────────────────────────────────────────
        result_embed = discord.Embed(
            title="✅ 削除完了",
            color=discord.Color.green() if total_deleted > 0 else discord.Color.dark_gray(),
        )
        result_embed.add_field(
            name="対象ユーザー",
            value=f"**{display_name}**\nID: `{target_id}`",
            inline=True,
        )
        result_embed.add_field(name="削除件数", value=f"**{total_deleted}件**", inline=True)
        result_embed.add_field(name="対象範囲", value=scope_str, inline=True)

        if ch_results:
            lines = [f"{ch.mention}: {cnt}件" for ch, cnt in ch_results[:10]]
            if len(ch_results) > 10:
                lines.append(f"...他 {len(ch_results)-10} チャンネル")
            result_embed.add_field(name="チャンネル別", value="\n".join(lines), inline=False)

        if errors:
            result_embed.add_field(name="⚠️ エラー", value="\n".join(errors[:5]), inline=False)

        result_embed.set_footer(text="※ 14日以上前のメッセージはDiscordの仕様で削除できません")
        await prog.edit(embed=result_embed)

    @purge_user.error
    async def purge_user_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e(
                "🔒 権限エラー",
                "このコマンドには **メッセージ管理** 権限が必要です。",
                discord.Color.red(),
            ))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e(
                "❌ 引数エラー",
                "使い方: `!purge_user <@メンション|ユーザーID|名前> [件数] [#ch | all]`\n"
                "例: `!purge_user 123456789012345678 500 all`",
                discord.Color.red(),
            ))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MessageManagement(bot))
    print("[MessageManagement] メッセージ管理システムを読み込みました")