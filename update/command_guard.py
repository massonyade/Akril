"""
Akril — 破壊的コマンドの実行前確認 (A-3)   [v4]

`!eco reset` `!clone restore` `!wn clear` などの取り返しがつかないコマンドに、
実行前のボタン確認を差し込む。

仕組み:
  bot.add_check() でグローバルチェックを登録し、コマンド実行の直前に割り込む。
  対象コマンドなら確認 Embed を出して待ち、承認されたら同じメッセージを
  もう一度 invoke して本来の処理を走らせる。
  → 既存 Cog（economy.py / server_clone.py など）を一切書き換えずに確認を追加できる。
     security_suite.py:setup が同じく bot.add_check を使っており、その方式に倣っている。

コマンド:
  !guard              — 現在の状態と保護対象の一覧
  !guard on / off     — このサーバーでの有効/無効（管理者）
  !guard list         — 保護対象コマンドを危険度つきで一覧
"""
from __future__ import annotations

import os

import discord
from discord.ext import commands

from utils import create_embed, load_json, save_json
from update._guard import (
    DESTRUCTIVE,
    LV_CAUTION,
    LV_DANGER,
    LV_LABEL,
    LV_SEVERE,
    LV_TIMEOUT,
    ConfirmView,
    build_confirm_embed,
    resolve,
)

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guard_config.json")

_LV_ORDER = {LV_SEVERE: 0, LV_DANGER: 1, LV_CAUTION: 2}


class CommandGuard(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._cfg: dict = load_json(CONFIG_PATH, {})
        # 確認済みメッセージ ID。再 invoke 時にチェックを素通しさせるための印。
        self._confirmed: set[int] = set()

    # ── 設定 ────────────────────────────────────────────────────
    def _enabled(self, guild_id: int) -> bool:
        return self._cfg.get(str(guild_id), {}).get("enabled", True)

    def _set_enabled(self, guild_id: int, value: bool) -> None:
        self._cfg.setdefault(str(guild_id), {})["enabled"] = value
        save_json(CONFIG_PATH, self._cfg)

    def mark_confirmed(self, message_id: int) -> None:
        """他 Cog（ai_action など）が既にユーザー承認を取った場合に二重確認を防ぐ。"""
        self._confirmed.add(message_id)

    def unmark_confirmed(self, message_id: int) -> None:
        self._confirmed.discard(message_id)

    # ── グローバルチェック本体 ──────────────────────────────────
    async def guard_check(self, ctx: commands.Context) -> bool:
        if not ctx.guild or ctx.command is None:
            return True
        if ctx.message.id in self._confirmed:
            return True
        if not self._enabled(ctx.guild.id):
            return True

        resolved = resolve(ctx)
        if not resolved:
            return True
        level, impact = resolved

        view = ConfirmView(ctx.author.id, timeout=LV_TIMEOUT[level])
        try:
            prompt = await ctx.send(
                embed=build_confirm_embed(ctx, level, impact), view=view
            )
        except discord.HTTPException:
            # 確認を出せないなら安全側に倒して実行しない
            return False

        await view.wait()

        if view.confirmed is not True:
            if view.confirmed is None:
                try:
                    await prompt.edit(
                        embed=create_embed(
                            "⌛ タイムアウト",
                            "確認されなかったため実行を中止しました。",
                            discord.Color.dark_gray(),
                        ),
                        view=None,
                    )
                except discord.HTTPException:
                    pass
            return False

        # 承認された → 同じメッセージをもう一度実行する
        self._confirmed.add(ctx.message.id)
        try:
            new_ctx = await self.bot.get_context(ctx.message)
            await self.bot.invoke(new_ctx)
        finally:
            self._confirmed.discard(ctx.message.id)

        # 元の呼び出しは止める（再 invoke 側で完了済みのため）
        return False

    # ── コマンド ────────────────────────────────────────────────
    @commands.group(name="guard", invoke_without_command=True, brief="破壊的コマンドの実行前確認の設定")
    @commands.has_permissions(administrator=True)
    async def guard_cmd(self, ctx: commands.Context) -> None:
        state = "🟢 有効" if self._enabled(ctx.guild.id) else "🔴 無効"
        counts = {LV_SEVERE: 0, LV_DANGER: 0, LV_CAUTION: 0}
        for entry in DESTRUCTIVE.values():
            lv = entry["level"]
            if callable(lv):
                lv = LV_SEVERE  # 可変のものは最も重い側で数える
            counts[lv] = counts.get(lv, 0) + 1

        embed = create_embed(
            "🛡️ 破壊的コマンドガード",
            f"状態: **{state}**\n\n"
            "取り返しのつかないコマンドの実行前に、ボタン確認を挟みます。",
            discord.Color.blurple(),
        )
        embed.add_field(
            name="保護対象",
            value=(
                f"{LV_LABEL[LV_SEVERE]} … {counts[LV_SEVERE]} 件\n"
                f"{LV_LABEL[LV_DANGER]} … {counts[LV_DANGER]} 件\n"
                f"{LV_LABEL[LV_CAUTION]} … {counts[LV_CAUTION]} 件\n"
                f"合計 **{len(DESTRUCTIVE)}** コマンド"
            ),
            inline=False,
        )
        embed.add_field(
            name="コマンド",
            value="`!guard on` / `!guard off` / `!guard list`",
            inline=False,
        )
        await ctx.send(embed=embed)

    @guard_cmd.command(name="on", brief="実行前確認を有効化")
    @commands.has_permissions(administrator=True)
    async def guard_on(self, ctx: commands.Context) -> None:
        self._set_enabled(ctx.guild.id, True)
        await ctx.send(embed=create_embed(
            "🟢 有効化", "破壊的コマンドの実行前確認を有効にしました。", discord.Color.green(),
        ))

    @guard_cmd.command(name="off", brief="実行前確認を無効化")
    @commands.has_permissions(administrator=True)
    async def guard_off(self, ctx: commands.Context) -> None:
        self._set_enabled(ctx.guild.id, False)
        await ctx.send(embed=create_embed(
            "🔴 無効化",
            "破壊的コマンドの実行前確認を無効にしました。\n"
            "`!eco reset` などが確認なしで即実行されます。",
            discord.Color.orange(),
        ))

    @guard_cmd.command(name="list", brief="確認が入るコマンドを危険度別に一覧")
    @commands.has_permissions(administrator=True)
    async def guard_list(self, ctx: commands.Context) -> None:
        rows: list[tuple[str, str]] = []
        for name, entry in DESTRUCTIVE.items():
            lv = entry["level"]
            if callable(lv):
                lv = LV_SEVERE
            rows.append((lv, name))
        rows.sort(key=lambda r: (_LV_ORDER.get(r[0], 9), r[1]))

        embed = create_embed(
            "🛡️ 保護対象コマンド一覧",
            "実行前にボタン確認が入るコマンドです。",
            discord.Color.blurple(),
        )
        for lv in (LV_SEVERE, LV_DANGER, LV_CAUTION):
            names = [f"`!{n}`" for l, n in rows if l == lv]
            if names:
                embed.add_field(
                    name=f"{LV_LABEL[lv]}（{len(names)}件）",
                    value=" / ".join(names),
                    inline=False,
                )
        embed.set_footer(text="対象は引数によって危険度が変わるものもあります")
        await ctx.send(embed=embed)

    @guard_cmd.error
    async def guard_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red(),
            ))


async def setup(bot: commands.Bot) -> None:
    cog = CommandGuard(bot)
    await bot.add_cog(cog)
    bot.add_check(cog.guard_check)
    print(f"[Guard] 破壊的コマンドガードを読み込みました（保護対象 {len(DESTRUCTIVE)} 件）")
