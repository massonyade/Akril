from __future__ import annotations

import discord
from discord.ext import commands
from typing import Union

# 共通ユーティリティから create_embed をインポート
from utils import create_embed

class UserIcon(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="uicon")
    async def uicon(self, ctx: commands.Context, user: Union[discord.Member, discord.User] = None) -> None:
        """指定されたユーザー（または自分）のアイコンを拡大表示します。"""
        
        # ユーザーが指定されなかった場合は、コマンド実行者を対象とする
        if user is None:
            user = ctx.author

        # display_avatar を使用し、最大サイズ(4096)のURLを取得する
        avatar_url = user.display_avatar.replace(size=4096).url

        # utils.py の create_embed を利用。description は必須のため空文字を渡す
        embed = create_embed(
            title=f"{user.display_name} のアイコン",
            description=""
        )
        
        # 取得した最大サイズの画像を埋め込みにセット
        embed.set_image(url=avatar_url)

        # 応答はすべて埋め込み(embed)で行う方針に従って送信
        await ctx.send(embed=embed)


# 拡張機能として読み込ませるためのsetup関数
async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UserIcon(bot))
    print("[UserIcon] ユーザーアイコン表示コマンドを読み込みました")