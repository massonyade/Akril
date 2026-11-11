"""
Akril — リアクションロール拡張
既存パネルへのロール追加・削除コマンド
bot.py の on_raw_reaction_add/remove がそのまま機能します
"""
from __future__ import annotations

import discord
from discord.ext import commands

from update._lib import get_main_module
from utils import save_json

# !roll コマンドと同じ絵文字シーケンス
EMOJI_SEQUENCE = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]


def _get_data_store() -> dict:
    main = get_main_module()
    return getattr(main, "data_store", {})


def _make_panel_embed(
    emoji_map: dict[str, int],
    guild: discord.Guild,
    title: str = "🎭 ロールパネル",
) -> discord.Embed:
    """emoji_map から最新のパネル埋め込みを生成"""
    lines = []
    for emoji, role_id in emoji_map.items():
        role = guild.get_role(role_id)
        role_str = role.mention if role else f"削除済みロール(`{role_id}`)"
        lines.append(f"{emoji} → {role_str}")
    embed = discord.Embed(
        title=title,
        description="\n".join(lines) if lines else "ロールが登録されていません",
        color=discord.Color.teal(),
    )
    embed.set_footer(text="絵文字をクリックしてロールを取得・解除できます")
    return embed


class ReactionRoleExt(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _embed(self, title: str, desc: str, color: discord.Color) -> discord.Embed:
        return discord.Embed(title=title, description=desc, color=color)

    async def _fetch_panel(
        self, ctx: commands.Context, message_id: int
    ) -> tuple[dict, dict, discord.Message] | None:
        """パネル情報を取得。失敗時は None を返してエラー通知済み。"""
        data_store = _get_data_store()
        gid = str(ctx.guild.id)
        panels: dict = data_store.get(gid, {}).get("reaction_panels", {})
        mid_str = str(message_id)

        if mid_str not in panels:
            await ctx.send(
                embed=self._embed(
                    "❌ パネルが見つかりません",
                    f"メッセージID `{message_id}` のロールパネルは登録されていません。\n"
                    "`!roll` で作成されたパネルのメッセージIDを指定してください。",
                    discord.Color.red(),
                )
            )
            return None

        panel = panels[mid_str]
        channel = ctx.guild.get_channel(panel["channel_id"])
        if not channel:
            await ctx.send(
                embed=self._embed(
                    "❌ チャンネルが見つかりません",
                    "パネルのチャンネルが削除された可能性があります。",
                    discord.Color.red(),
                )
            )
            return None

        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            await ctx.send(
                embed=self._embed(
                    "❌ メッセージが見つかりません",
                    "パネルのメッセージが削除された可能性があります。",
                    discord.Color.red(),
                )
            )
            return None

        return panel, panels, message

    # ── !rolladd ──────────────────────────────────────────────────
    @commands.command(name="rolladd")
    @commands.has_permissions(administrator=True)
    async def rolladd(
        self,
        ctx: commands.Context,
        message_id: int,
        role: discord.Role,
    ) -> None:
        """
        既存のロールパネルにロールを追加します。
        使い方: !rolladd <メッセージID> @ロール
        """
        result = await self._fetch_panel(ctx, message_id)
        if result is None:
            return
        panel, panels, message = result

        emoji_map: dict[str, int] = panel.get("emoji_map", {})

        # すでに登録済みか確認
        if role.id in emoji_map.values():
            await ctx.send(
                embed=self._embed(
                    "⚠️ 登録済み",
                    f"{role.mention} はすでにこのパネルに登録されています。",
                    discord.Color.orange(),
                )
            )
            return

        # 次の絵文字を決定
        used_emojis = set(emoji_map.keys())
        next_emoji = next(
            (e for e in EMOJI_SEQUENCE if e not in used_emojis), None
        )
        if next_emoji is None:
            await ctx.send(
                embed=self._embed(
                    "❌ 上限到達",
                    f"1パネルに登録できるロールは最大 **{len(EMOJI_SEQUENCE)}個** です。",
                    discord.Color.red(),
                )
            )
            return

        # data_store を更新
        data_store = _get_data_store()
        emoji_map[next_emoji] = role.id
        panel["emoji_map"] = emoji_map
        panels[str(message_id)] = panel
        data_store[str(ctx.guild.id)]["reaction_panels"] = panels
        save_json("data.json", data_store)

        # メッセージにリアクションを追加
        try:
            await message.add_reaction(next_emoji)
        except discord.Forbidden:
            await ctx.send(
                embed=self._embed(
                    "⚠️ リアクション追加失敗",
                    "data.json は更新しましたが、リアクションの追加に必要な権限がありません。",
                    discord.Color.orange(),
                )
            )
            return

        # パネル埋め込みを最新状態に更新
        try:
            await message.edit(embed=_make_panel_embed(emoji_map, ctx.guild))
        except (discord.Forbidden, discord.HTTPException):
            pass  # 編集失敗は無視（リアクションは追加済み）

        await ctx.send(
            embed=self._embed(
                "✅ ロールを追加しました",
                f"{next_emoji} → {role.mention}\n"
                f"パネルID: `{message_id}`\n"
                f"現在の登録数: **{len(emoji_map)} / {len(EMOJI_SEQUENCE)}**",
                discord.Color.green(),
            )
        )

    # ── !rollremove ───────────────────────────────────────────────
    @commands.command(name="rollremove")
    @commands.has_permissions(administrator=True)
    async def rollremove(
        self,
        ctx: commands.Context,
        message_id: int,
        role: discord.Role,
    ) -> None:
        """
        ロールパネルからロールを削除します。
        使い方: !rollremove <メッセージID> @ロール
        """
        result = await self._fetch_panel(ctx, message_id)
        if result is None:
            return
        panel, panels, message = result

        emoji_map: dict[str, int] = panel.get("emoji_map", {})

        # 対象ロールの絵文字を探す
        target_emoji = next(
            (e for e, rid in emoji_map.items() if rid == role.id), None
        )
        if target_emoji is None:
            await ctx.send(
                embed=self._embed(
                    "❌ 未登録",
                    f"{role.mention} はこのパネルに登録されていません。",
                    discord.Color.red(),
                )
            )
            return

        # data_store を更新
        data_store = _get_data_store()
        del emoji_map[target_emoji]
        panel["emoji_map"] = emoji_map
        panels[str(message_id)] = panel
        data_store[str(ctx.guild.id)]["reaction_panels"] = panels
        save_json("data.json", data_store)

        # リアクションを削除（bot のリアクション）
        try:
            await message.clear_reaction(target_emoji)
        except discord.Forbidden:
            pass

        # パネル埋め込みを最新状態に更新
        try:
            await message.edit(embed=_make_panel_embed(emoji_map, ctx.guild))
        except (discord.Forbidden, discord.HTTPException):
            pass

        await ctx.send(
            embed=self._embed(
                "✅ ロールを削除しました",
                f"{target_emoji} → {role.mention} を削除しました。\n"
                f"パネルID: `{message_id}`\n"
                f"残り登録数: **{len(emoji_map)} / {len(EMOJI_SEQUENCE)}**",
                discord.Color.green(),
            )
        )

    # ── !rolllist ─────────────────────────────────────────────────
    @commands.command(name="rolllist")
    @commands.has_permissions(administrator=True)
    async def rolllist(self, ctx: commands.Context, message_id: int) -> None:
        """
        パネルの現在の登録状況を確認します。
        使い方: !rolllist <メッセージID>
        """
        result = await self._fetch_panel(ctx, message_id)
        if result is None:
            return
        panel, _, _ = result
        emoji_map: dict[str, int] = panel.get("emoji_map", {})

        embed = _make_panel_embed(emoji_map, ctx.guild, title="📋 パネル登録状況")
        embed.description = (
            f"パネルID: `{message_id}`\n"
            f"登録数: **{len(emoji_map)} / {len(EMOJI_SEQUENCE)}**\n\n"
            + (embed.description or "")
        )
        await ctx.send(embed=embed)

    # ── エラーハンドラ ────────────────────────────────────────────
    async def _common_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(
                embed=self._embed("🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red())
            )
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            cmd = ctx.command.name if ctx.command else "?"
            usage = {
                "rolladd":    "!rolladd <メッセージID> @ロール",
                "rollremove": "!rollremove <メッセージID> @ロール",
                "rolllist":   "!rolllist <メッセージID>",
            }
            await ctx.send(
                embed=self._embed(
                    "❌ 引数エラー",
                    f"使い方: `{usage.get(cmd, '?')}`",
                    discord.Color.red(),
                )
            )

    @rolladd.error
    async def rolladd_error(self, ctx, e): await self._common_error(ctx, e)

    @rollremove.error
    async def rollremove_error(self, ctx, e): await self._common_error(ctx, e)

    @rolllist.error
    async def rolllist_error(self, ctx, e): await self._common_error(ctx, e)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ReactionRoleExt(bot))
    print("[RollExt] ロールパネル拡張コマンドを読み込みました")