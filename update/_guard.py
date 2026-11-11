"""
Akril — 破壊的コマンド共通ガード（ライブラリ）

`_` 始まりのため bot.py の setup_hook では Cog としてロードされない。
実際にグローバルチェックを仕掛けるのは command_guard.py。

提供するもの:
  ConfirmView        — 実行/キャンセルのボタン（server_clone.py の実装を共通化）
  UndoView           — 実行後 N 秒だけ出る取り消しボタン
  DESTRUCTIVE        — 確認を要求するコマンドのレジストリ
  describe_impact()  — 実行前に「何が起きるか」を組み立てる

レジストリ方式にした理由:
  economy.py / blackjack.py など既存 Cog は書き換え禁止のため、
  各コマンドにデコレータを付けて回ることができない。
  グローバルチェックで qualified_name を見て横から差し込む形にすれば
  既存ファイルを一切触らずに確認ダイアログを追加できる。
"""
from __future__ import annotations

import re
from typing import Any, Callable

import discord
from discord.ext import commands

from utils import create_embed

# ── 危険度 ────────────────────────────────────────────────────────
LV_CAUTION = "caution"   # 元に戻せる / 影響が限定的
LV_DANGER  = "danger"    # データが消える
LV_SEVERE  = "severe"    # 大量に消える・サーバー全体に影響

LV_COLOR = {
    LV_CAUTION: discord.Color.gold(),
    LV_DANGER:  discord.Color.orange(),
    LV_SEVERE:  discord.Color.red(),
}
LV_LABEL = {
    LV_CAUTION: "⚠️ 注意",
    LV_DANGER:  "🔴 危険",
    LV_SEVERE:  "💀 重大",
}
LV_TIMEOUT = {
    LV_CAUTION: 30,
    LV_DANGER:  30,
    LV_SEVERE:  45,
}

_MENTION_RE = re.compile(r"<@!?\d+>")


def _has_target(ctx: commands.Context) -> bool:
    """コマンド本文にユーザー指定があるか（= 対象が1人に限定されているか）。

    グローバルチェックは discord.py の引数パース前に走るため
    ctx.args / ctx.kwargs はまだ空。生の本文を見て判定する。
    """
    body = ctx.message.content[len(ctx.prefix or "") :]
    body = body[len(ctx.invoked_with or "") :]
    return bool(_MENTION_RE.search(body)) or bool(re.search(r"\b\d{17,20}\b", body))


# ── 確認を要求するコマンド ────────────────────────────────────────
# level: 固定の危険度、または ctx を受け取って危険度を返す関数
# impact: 実行すると何が起きるかの説明（ctx を受け取る関数も可）
DESTRUCTIVE: dict[str, dict[str, Any]] = {
    # ── 経済・ミニゲーム ──
    "eco reset": {
        "level":  lambda ctx: LV_DANGER if _has_target(ctx) else LV_SEVERE,
        "impact": lambda ctx: (
            "指定ユーザーの経済データ（残高・統計・取引履歴）を初期化します。"
            if _has_target(ctx) else
            "**このサーバーの全メンバーの経済データを一括で初期化します。**\n"
            "残高・累計損益・取引回数がすべて消え、元に戻せません。"
        ),
    },
    "bj reset": {
        "level":  lambda ctx: LV_DANGER if _has_target(ctx) else LV_SEVERE,
        "impact": lambda ctx: (
            "指定ユーザーのブラックジャック統計を初期化します。"
            if _has_target(ctx) else
            "**全プレイヤーの対戦成績とアクティビティログを完全に消去します。**"
        ),
    },
    "farm reset": {
        "level":  lambda ctx: LV_DANGER if _has_target(ctx) else LV_SEVERE,
        "impact": lambda ctx: (
            "指定ユーザーの畑データ（植えている作物を含む）を消去します。"
            if _has_target(ctx) else
            "**全メンバーの畑データを消去します。** 育成中の作物もすべて失われます。"
        ),
    },
    "ach reset": {
        "level":  lambda ctx: LV_DANGER if _has_target(ctx) else LV_SEVERE,
        "impact": lambda ctx: (
            "指定ユーザーの実績解除状況をリセットします。"
            if _has_target(ctx) else
            "**全メンバーの実績解除状況をリセットします。** 獲得済みの実績が全て消えます。"
        ),
    },
    "kuzi reset": {
        "level":  LV_CAUTION,
        "impact": "本日のおみくじ回数をリセットします。運勢の履歴は消えません。",
    },
    "eco take": {
        "level":  LV_CAUTION,
        "impact": "指定ユーザーからコインを没収します。",
    },

    # ── ロール・ショップ ──
    "shop remove": {
        "level":  LV_DANGER,
        "impact": "出品を取り下げます。購入済みユーザーのロールはそのまま残ります。",
    },

    # ── モデレーション ──
    "wn clear": {
        "level":  LV_SEVERE,
        "impact": "**警告記録を完全に消去します。**（`!wn reset` と違い履歴も残りません）",
    },
    "wn reset": {
        "level":  LV_DANGER,
        "impact": "警告カウントをリセットします。履歴自体は保持されます。",
    },
    "purge_user": {
        "level":  LV_DANGER,
        "impact": "指定ユーザーのメッセージを一括削除します。削除したメッセージは復元できません。",
    },
    "ban": {
        "level":  LV_SEVERE,
        "impact": "**指定ユーザーをBANします。** そのサーバーに二度と参加できなくなります。\n"
                  "`--days N` を付けた場合は、そのユーザーの直近N日のメッセージも削除されます。\n"
                  "解除は `!unban <ユーザーID>` ですが、削除したメッセージは戻りません。",
    },
    "kick": {
        "level":  LV_DANGER,
        "impact": "指定ユーザーをサーバーから退出させます。\n"
                  "BANとは違い、招待リンクがあれば再参加できます。",
    },
    "autoban remove": {
        "level":  LV_CAUTION,
        "impact": "自動BANリストから対象を外します。以後そのユーザーは参加できるようになります。",
    },
    "awl clear": {
        "level":  LV_DANGER,
        "impact": "**指定ユーザーの処分履歴と累積回数を完全に消去します。**\n"
                  "過去に何回処分されたかが分からなくなり、再発時の判断材料が失われます。",
    },

    # ── サーバー構造 ──
    "clone restore": {
        "level":  LV_SEVERE,
        "impact": "**このサーバーの構造をバックアップで上書きします。**\n"
                  "既存のチャンネル・ロールが削除される場合があります。",
    },
    "clone flatten": {
        "level":  LV_SEVERE,
        "impact": "**カテゴリ構造を破棄してチャンネルを平坦化します。**",
    },
    "clone delete": {
        "level":  LV_DANGER,
        "impact": "保存済みバックアップを削除します。復元できなくなります。",
    },
    "clone sync": {
        "level":  LV_SEVERE,
        "impact": "**バックアップの内容に合わせてサーバー構造を同期します。**\n"
                  "バックアップに無いチャンネル・ロールは削除される可能性があります。",
    },
    "akrilmove import": {
        "level":  LV_SEVERE,
        "impact": "**別サーバーの設定でこのサーバーの設定を上書きします。**",
    },
    "migrate import": {
        "level":  LV_SEVERE,
        "impact": "**別サーバーの構造と設定をこのサーバーに流し込みます。**\n"
                  "チャンネル・ロール・絵文字が大量に作成され、サーバー設定も上書きされます。\n"
                  "そのあと Akril の設定（経済・警告・自動BAN等）も引き継がれます。\n"
                  "**元に戻すことはできません。**",
    },
    "migrate delete": {
        "level":  LV_DANGER,
        "impact": "保存した引っ越しデータを削除します。再度 `!migrate export` が必要になります。",
    },
    "akrilmove delete": {
        "level":  LV_DANGER,
        "impact": "保存済みの引き継ぎデータを削除します。",
    },

    # ── セキュリティ ──
    "sec lockdown": {
        "level":  LV_SEVERE,
        "impact": "**全テキストチャンネルで @everyone の送信を禁止します。**\n"
                  "解除は `!sec unlock`。",
    },

    # ── ストック ──
    "stock delete": {
        "level":  LV_SEVERE,
        "impact": "**銘柄を上場廃止します。** 保有者の株式は失われます。",
    },

    # ── 宝くじ ──
    "lottery remove": {
        "level":  LV_DANGER,
        "impact": "宝くじチケットを削除します。",
    },
}


def resolve(ctx: commands.Context) -> tuple[str, str] | None:
    """このコマンドが確認対象なら (危険度, 影響の説明) を返す。対象外なら None。"""
    entry = DESTRUCTIVE.get(ctx.command.qualified_name if ctx.command else "")
    if not entry:
        return None

    level = entry["level"]
    if callable(level):
        level = level(ctx)

    impact = entry["impact"]
    if callable(impact):
        impact = impact(ctx)

    return level, impact


# ── 確認ビュー ────────────────────────────────────────────────────
class ConfirmView(discord.ui.View):
    """実行 / キャンセルのボタン。server_clone.py:159 の実装を共通化したもの。"""

    def __init__(self, author_id: int, *, label: str = "✅ 実行", timeout: float = 30) -> None:
        super().__init__(timeout=timeout)
        self.confirmed: bool | None = None
        self.author_id = author_id
        self.exec_btn.label = label

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message(
                "この確認はあなた宛てではありません。", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="✅ 実行", style=discord.ButtonStyle.danger)
    async def exec_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = True
        for c in self.children:
            c.disabled = True
        await i.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="❌ キャンセル", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = False
        for c in self.children:
            c.disabled = True
        await i.response.edit_message(
            embed=create_embed(
                "↩️ キャンセル", "操作をキャンセルしました。", discord.Color.dark_gray()
            ),
            view=self,
        )
        self.stop()

    async def on_timeout(self) -> None:
        self.confirmed = False
        for c in self.children:
            c.disabled = True
        self.stop()


class UndoView(discord.ui.View):
    """実行後 N 秒だけ出す取り消しボタン。undo_fn は awaitable を返す関数。"""

    def __init__(
        self,
        author_id: int,
        undo_fn: Callable[[], Any],
        *,
        timeout: float = 30,
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.undo_fn = undo_fn
        self.undone = False

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message("操作できません。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="↩️ 元に戻す", style=discord.ButtonStyle.primary)
    async def undo_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        for c in self.children:
            c.disabled = True
        await i.response.edit_message(view=self)
        try:
            await self.undo_fn()
            self.undone = True
            await i.followup.send(
                embed=create_embed("↩️ 取り消し完了", "操作を元に戻しました。", discord.Color.green()),
                ephemeral=True,
            )
        except Exception as e:  # noqa: BLE001 — Undo 失敗は握りつぶさず通知する
            await i.followup.send(
                embed=create_embed("❌ 取り消し失敗", f"```{e}```", discord.Color.red()),
                ephemeral=True,
            )
        self.stop()

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True
        self.stop()


def build_confirm_embed(
    ctx: commands.Context, level: str, impact: str
) -> discord.Embed:
    embed = discord.Embed(
        title=f"{LV_LABEL[level]} 実行前の確認",
        description=impact,
        color=LV_COLOR[level],
    )
    embed.add_field(
        name="実行しようとしているコマンド",
        value=f"```\n{ctx.message.content[:300]}\n```",
        inline=False,
    )
    embed.add_field(name="実行者", value=ctx.author.mention, inline=True)
    embed.add_field(
        name="制限時間", value=f"{LV_TIMEOUT[level]} 秒", inline=True
    )
    embed.set_footer(text="内容を確認して「実行」を押してください")
    return embed
