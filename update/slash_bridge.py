"""
Akril — スラッシュコマンド化の橋渡し (slash_bridge)

既存の `!` コマンドを**書き換えずに**、同じ中身を `/` からも使えるようにする。

── なぜ橋渡しなのか ──────────────────────────────────────────────
Akril には 369 個のコマンドがあり、そのすべてが `!` 前提で書かれている。
これを `/` 用に書き直すと**同じ処理が2つ存在する**ことになり、
片方だけ直して食い違う事故が必ず起きる。

そこで discord.py の `HybridCommand` を使い、
**起動時に既存のコマンドを「両対応版」に作り直す**。
中身（コールバック）は同じものを指したままなので、
  ・`!` の挙動は一切変わらない
  ・既存の権限チェックがそのまま `/` にも効く
  ・rate_guard / command_guard / security_suite の全体チェックも通る
新しいコマンドを足しても、次の起動で自動的に `/` 側へ反映される。

── 隠す と 断る ──────────────────────────────────────────────────
Discord の仕組みは2つに分かれている。
  隠す … `default_member_permissions`。Discord 側が一覧から消す。
         **トップレベルにしか効かない**（サブコマンドには項目自体が送られない）。
         しかもサーバー管理者が連携設定から上書きできる「ヒント」に過ぎない。
  断る … Bot 側のチェック。こちらはサブコマンドにも効き、上書きもされない。

Akril の既存コマンドには `@commands.has_permissions(administrator=True)` が
すでに付いているので、**「断る」側は作り直しただけで自動的に引き継がれる**。
この橋渡しでは「隠す」側だけを足している。

── 対象にしないもの ──────────────────────────────────────────────
① 権限が混在しているグループ
   例: `!stock` はメンバー13個と管理者11個が同居している。
   隠すのはグループ単位でしかできないので、
   隠せば一般メンバーが株を買えなくなり、出せば `!stock delete` まで見える。
   ここは「一覧には出るが実行すると断られる」形になるため、既定では対象外。
   `!slash enable stock` で明示的に有効化できる（断る側は効く）。

② メッセージ本体が要るコマンド
   `/` の実行では**添付ファイルも返信先も渡ってこない**。
   `!ups`（添付が要る）・`!sticker`（返信が要る）・`!do`（返信で対象を決める）は
   スラッシュ化すると必ず失敗するので、恒久的に除外する。
   これらは user_app.py の `/upscale` や右クリックメニューが代わりになる。

── 安全のための作り ──────────────────────────────────────────────
**`!slash sync` を実行するまで Discord へは何も送らない。**
作り直しは Bot の内部だけで完結するので、試して気に入らなければ
`!slash off` で戻して再起動すれば元どおりになる。

コマンド（制作者専用）:
  !slash                — 状態と対象の一覧
  !slash list [ページ]   — グループごとの判定理由
  !slash enable <名前>   — 対象に追加
  !slash disable <名前>  — 対象から外す
  !slash sync           — Discord へ登録（反映に最大1時間）
  !slash on / off       — 橋渡し自体の有効・無効（再起動で反映）
"""
from __future__ import annotations

import inspect
import os
import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic, is_owner_id

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "slash_bridge_config.json")

# 持ち主の判定は config.json の owner_ids を使う

# Discord の制限
MAX_DESC        = 100    # 説明文
MAX_SUBCOMMANDS = 25     # 1グループあたり
MAX_TOPLEVEL    = 100    # アプリ全体

# メッセージ本体（添付・返信）が要るため、スラッシュにできないもの。
# 設定では変えられない。変えても動かないため。
NEVER: frozenset[str] = frozenset({
    "ups",       # 添付画像が必要 → /upscale が代わり
    "sticker",   # 返信先のメッセージが必要 → 右クリックメニューが代わり
    "do",        # 返信で対象を決める作りなので、返信が無いと誤爆する
})

# user_app.py が同じ名前の `/` を既に持っているもの。二重登録を避ける。
ALREADY_SLASH: frozenset[str] = frozenset({
    "emoji", "kuzi", "uicon",
})

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled":    True,
    "groups":     {},      # 名前 -> True/False（未登録なら自動判定）
    "last_sync":  0,
    "converted":  [],      # 直近の起動で実際に変換できたもの
}

_cfg: dict[str, Any] = read_json_or_bak(CONFIG_PATH, {})
for _k, _v in DEFAULT_CONFIG.items():
    if _k not in _cfg:
        _cfg[_k] = (list(_v) if isinstance(_v, list)
                    else dict(_v) if isinstance(_v, dict) else _v)


def _save() -> None:
    write_json_atomic(CONFIG_PATH, _cfg, indent=2)


def creator_only():
    """制作者以外にはコマンドが存在しないように見せる。

    内部関数名を is_owner_creator にしているのは意図的。
    dynamic_help._inspect_checks() が __qualname__ の "is_owner" で
    owner 権限を判定しているため、普通の名前だと `!help` が
    このコマンド群をメンバー用に分類して露出してしまう。
    """
    async def is_owner_creator(ctx: commands.Context) -> bool:
        if not is_owner_id(ctx.author.id):
            raise commands.CommandNotFound()
        return True
    return commands.check(is_owner_creator)


# ══════════════════════════════════════════════════════════════════
# 説明文の整形
# ══════════════════════════════════════════════════════════════════
_CODE_RE = re.compile(r"`+")


def _describe(cmd: commands.Command, fallback: str) -> str:
    """Discord へ送る説明文。必須かつ 100 文字以内。

    dynamic_help の説明を最優先にする。`!help` と `/`の説明が
    食い違うと、同じ機能が2通りに見えてしまうため。
    """
    from update.dynamic_help import CMD_DESCRIPTIONS
    text = (CMD_DESCRIPTIONS.get(cmd.qualified_name)
            or cmd.brief
            or (cmd.help or "").strip().split("\n")[0]
            or fallback
            or cmd.name)
    text = _CODE_RE.sub("", text).replace("\n", " ").strip()
    if len(text) > MAX_DESC:
        text = text[:MAX_DESC - 1] + "…"
    return text or cmd.name


# ══════════════════════════════════════════════════════════════════
# 変換できるかの判定
# ══════════════════════════════════════════════════════════════════
def _params_ok(cmd: commands.Command) -> tuple[bool, str]:
    """discord.py が引数をスラッシュ用に変換できるか、実際に試す。

    自前の型表で判定すると Optional[Member] などを取りこぼすので、
    本体の変換器をそのまま呼んで確かめる。
    """
    try:
        from discord.ext.commands.hybrid import replace_parameters
        sig = inspect.signature(cmd.callback)
        # *args / **kwargs はスラッシュの引数に落とせない。
        # replace_parameters は素通しし、HybridCommand を組む段階で
        # TypeError になるので、ここで先に弾いておく。
        for p in cmd.params.values():
            if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                return False, f"可変長引数 *{p.name} はスラッシュにできません"
        replace_parameters(cmd.params, cmd.callback, sig)
        return True, ""
    except Exception as e:  # noqa: BLE001 — 変換不能の理由を持ち帰る
        return False, f"{type(e).__name__}: {e}"


def _is_secret(cmd: commands.Command) -> bool:
    """`extras={"secret": True}` のコマンドは Discord に登録しない。

    default_permissions はトップレベルにしか付けられないので、
    秘匿したいサブコマンドは**そもそも送らない**のが唯一確実な手段。
    """
    try:
        from update.dynamic_help import is_secret
        return is_secret(cmd)
    except Exception:  # noqa: BLE001
        return bool(getattr(cmd, "extras", None) and cmd.extras.get("secret"))


def _levels_of(group_name: str, levels: dict[str, str]) -> set[str]:
    return {lv for name, lv in levels.items()
            if name == group_name or name.startswith(group_name + " ")}


def judge(bot: commands.Bot, cmd: commands.Command,
          levels: dict[str, str]) -> tuple[bool, str, set[str]]:
    """このグループを橋渡しの対象にしてよいか。(可否, 理由, 権限の集合)"""
    name = cmd.name
    lv = _levels_of(name, levels) or {"member"}

    if _is_secret(cmd):
        return False, "秘匿指定のため対象外", lv
    if name in NEVER:
        return False, "メッセージ本体（添付・返信）が必要なため不可", lv
    if name in ALREADY_SLASH:
        return False, "user_app.py に同名の / が既にある", lv

    members = [cmd] + (list(cmd.walk_commands())
                       if isinstance(cmd, commands.Group) else [])
    subs = [c for c in members if c is not cmd]
    if len(subs) > MAX_SUBCOMMANDS:
        return False, f"サブコマンドが {len(subs)} 個（上限 {MAX_SUBCOMMANDS}）", lv
    for c in members:
        if len(c.qualified_name.split()) > 3:
            return False, "入れ子が3段を超えている", lv
        ok, why = _params_ok(c)
        if not ok:
            return False, f"引数を変換できない（{c.qualified_name}: {why[:60]}）", lv

    if len(lv) > 1:
        order = {"member": 0, "admin": 1, "owner": 2}
        srt = sorted(lv, key=lambda x: order.get(x, 0))
        return False, f"権限が混在（{' と '.join(srt)}）", lv

    return True, "そのまま移せる", lv


# ══════════════════════════════════════════════════════════════════
# 作り直し
# ══════════════════════════════════════════════════════════════════
def _rebuild(cmd: commands.Command, *, top: bool = True,
             level: str = "member") -> commands.Command:
    """Command / Group を Hybrid 版に作り直す。

    コールバックは同じものを渡すので `!` の挙動は変わらない。
    checks もそのまま引き継ぐので、**断る側の判定は自動的に効く**。
    """
    kw: dict[str, Any] = dict(
        name=cmd.name,
        aliases=list(cmd.aliases),
        brief=cmd.brief,
        help=cmd.help,
        description=_describe(cmd, cmd.short_doc or ""),
        enabled=cmd.enabled,
        hidden=cmd.hidden,
        checks=list(cmd.checks),
        extras=dict(cmd.extras),
    )

    if isinstance(cmd, commands.Group):
        new: commands.Command = commands.HybridGroup(
            cmd.callback,
            invoke_without_command=cmd.invoke_without_command,
            fallback=None,          # `/sec` 単体は呼べない。`!sec` を使う
            **kw,
        )
        for sub in list(cmd.commands):
            if _is_secret(sub):
                continue      # 秘匿サブコマンドは / 側に作らない
            new.add_command(_rebuild(sub, top=False, level=level))
    else:
        new = commands.HybridCommand(cmd.callback, **kw)

    new.cog = cmd.cog

    # 「隠す」側はトップレベルにしか効かない。
    # サブコマンドに付けても Discord へ項目が送られないので付けない。
    if top:
        app = getattr(new, "app_command", None)
        if app is not None:
            if level == "member":
                pass                                   # 全員に見せる
            elif level == "admin":
                app.default_permissions = discord.Permissions(administrator=True)
            else:                                      # owner
                # 制作者専用。Discord には「管理者だけ」までしか伝えられないので、
                # 一般メンバーからは隠れる。制作者以外の管理者が押しても
                # 既存の creator_only() が CommandNotFound を投げて断る。
                app.default_permissions = discord.Permissions(administrator=True)
    return new


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class SlashBridge(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._done = False
        self._report: list[dict[str, Any]] = []

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── 起動時に一度だけ作り直す ──────────────────────────────────
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._done:
            return
        self._done = True
        if not _cfg.get("enabled", True):
            print("[SlashBridge] 無効化されているため変換しません")
            return
        self.convert_all()

    def convert_all(self) -> None:
        """対象のコマンドを Hybrid 版に作り直して tree に載せる。"""
        from update.dynamic_help import scan_all_commands
        cats = scan_all_commands(self.bot)
        levels = {c["name"]: c["level"] for v in cats.values() for c in v}

        self._report = []
        done = failed = 0
        for cmd in list(self.bot.commands):
            ok, why, lv = judge(self.bot, cmd, levels)
            chosen = _cfg["groups"].get(cmd.name)
            use = ok if chosen is None else bool(chosen)
            level = sorted(lv, key=lambda x: {"member": 0, "admin": 1, "owner": 2}
                           .get(x, 0))[-1] if lv else "member"

            row = {"name": cmd.name, "ok": ok, "why": why,
                   "levels": sorted(lv), "use": use, "converted": False,
                   "n": 1 + (len(list(cmd.walk_commands()))
                             if isinstance(cmd, commands.Group) else 0)}

            if use and cmd.name not in NEVER and cmd.name not in ALREADY_SLASH:
                try:
                    new = _rebuild(cmd, level=level)
                    self.bot.remove_command(cmd.name)
                    self.bot.add_command(new)
                    row["converted"] = True
                    done += 1
                except Exception as e:  # noqa: BLE001 — 1件の失敗で全体を止めない
                    row["why"] = f"変換に失敗: {type(e).__name__}: {e}"[:150]
                    row["converted"] = False
                    failed += 1
                    # 取り外していたら戻す
                    if self.bot.get_command(cmd.name) is None:
                        try:
                            self.bot.add_command(cmd)
                        except Exception:
                            pass
            self._report.append(row)

        _cfg["converted"] = [r["name"] for r in self._report if r["converted"]]
        _save()

        top = len(self.bot.tree.get_commands())
        total = sum(r["n"] for r in self._report if r["converted"])
        print(f"[SlashBridge] {done} グループ / {total} コマンドを / に対応させました"
              + (f"（失敗 {failed}）" if failed else "")
              + f" — トップレベル {top}/{MAX_TOPLEVEL}")

    # ══════════════════════════════════════════════════════════════
    # 管理（制作者専用）
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="slash", invoke_without_command=True,
                    brief="スラッシュ対応の状態と同期（制作者専用）")
    @creator_only()
    async def slash(self, ctx: commands.Context) -> None:
        """どのコマンドが `/` から使えるようになっているかを表示します。"""
        conv = [r for r in self._report if r["converted"]]
        mixed = [r for r in self._report if not r["ok"] and "混在" in r["why"]]
        never = [r for r in self._report if r["name"] in NEVER]
        top = len(self.bot.tree.get_commands())
        last = int(_cfg.get("last_sync", 0))

        embed = self._e(
            "⌨️ スラッシュコマンド対応",
            f"**状態:** {'🟢 有効' if _cfg.get('enabled', True) else '🔴 無効'}\n"
            f"**トップレベル:** {top} / {MAX_TOPLEVEL}",
            discord.Color.blurple())
        embed.add_field(
            name="✅ / から使える",
            value=f"**{len(conv)}** グループ / "
                  f"**{sum(r['n'] for r in conv)}** コマンド",
            inline=True)
        embed.add_field(
            name="⚠️ 権限が混在",
            value=f"**{len(mixed)}** グループ / "
                  f"**{sum(r['n'] for r in mixed)}** コマンド",
            inline=True)
        embed.add_field(
            name="🚫 対応できない",
            value=f"**{len(never)}** 件\n"
                  + "、".join(f"`!{r['name']}`" for r in never),
            inline=False)
        embed.add_field(
            name="最終同期",
            value=(f"<t:{last}:R>" if last else "**まだ同期していません**\n"
                   "`!slash sync` を実行するまで Discord には反映されません。"),
            inline=False)
        embed.add_field(
            name="コマンド",
            value=("`!slash list` — グループごとの判定理由\n"
                   "`!slash enable <名前>` / `!slash disable <名前>`\n"
                   "`!slash sync` — Discord へ登録（反映に最大1時間）\n"
                   "`!slash on` / `!slash off` — 橋渡し自体（再起動で反映）"),
            inline=False)
        await ctx.send(embed=embed)

    @slash.command(name="list", aliases=["ls"], brief="グループごとの判定理由")
    @creator_only()
    async def slash_list(self, ctx: commands.Context, page: int = 1) -> None:
        """どのグループがなぜ対象になった／ならなかったかを表示します。"""
        rows = sorted(self._report,
                      key=lambda r: (not r["converted"], r["name"]))
        per = 15
        pages = max(1, (len(rows) + per - 1) // per)
        page = max(1, min(pages, page))
        chunk = rows[(page - 1) * per: page * per]

        lines = []
        for r in chunk:
            mark = "✅" if r["converted"] else ("🚫" if r["name"] in NEVER else "⚠️")
            lines.append(f"{mark} `!{r['name']}` ({r['n']}件 / "
                         f"{'/'.join(r['levels'])})\n　　{r['why']}")
        embed = self._e("⌨️ 判定の内訳", "\n".join(lines) or "なし",
                        discord.Color.blurple())
        embed.set_footer(text=f"{page} / {pages} ページ　全 {len(rows)} グループ"
                              "　✅=対応済 ⚠️=対象外 🚫=不可")
        await ctx.send(embed=embed)

    @slash.command(name="enable", brief="グループを対象に加える")
    @creator_only()
    async def slash_enable(self, ctx: commands.Context, name: str) -> None:
        """判定で外れたグループを、あえて対象に加えます。"""
        name = name.lstrip("!").split()[0]
        if name in NEVER:
            await ctx.send(embed=self._e(
                "🚫 加えられません",
                f"`!{name}` はメッセージの添付や返信を使うため、\n"
                "スラッシュからは必ず失敗します。",
                discord.Color.red()))
            return
        if self.bot.get_command(name) is None:
            await ctx.send(embed=self._e(
                "❌ 見つかりません", f"`!{name}` というコマンドはありません。",
                discord.Color.red()))
            return
        _cfg["groups"][name] = True
        _save()
        row = next((r for r in self._report if r["name"] == name), None)
        warn = ""
        if row and not row["ok"] and "混在" in row["why"]:
            warn = ("\n\n⚠️ このグループは権限が混在しています。\n"
                    "**一覧には全員に見えますが、権限が無い人が実行すると断られます。**")
        await ctx.send(embed=self._e(
            "✅ 対象に加えました",
            f"`!{name}` を次回の起動から `/` に対応させます。\n"
            f"反映するには **再起動 → `!slash sync`** が必要です。{warn}",
            discord.Color.green()))

    @slash.command(name="disable", brief="グループを対象から外す")
    @creator_only()
    async def slash_disable(self, ctx: commands.Context, name: str) -> None:
        """自動判定で入ったグループを対象から外します。"""
        name = name.lstrip("!").split()[0]
        _cfg["groups"][name] = False
        _save()
        await ctx.send(embed=self._e(
            "↩️ 対象から外しました",
            f"`!{name}` を次回の起動から `/` に出しません。\n"
            "反映するには **再起動 → `!slash sync`** が必要です。",
            discord.Color.orange()))

    @slash.command(name="sync", brief="Discord へ登録")
    @creator_only()
    async def slash_sync(self, ctx: commands.Context) -> None:
        """スラッシュコマンドを Discord へ登録します。反映まで最大1時間。"""
        top = len(self.bot.tree.get_commands())
        if top > MAX_TOPLEVEL:
            await ctx.send(embed=self._e(
                "❌ 上限を超えています",
                f"トップレベルが **{top}** 件あり、Discord の上限 "
                f"{MAX_TOPLEVEL} を超えています。\n"
                "`!slash disable <名前>` で減らしてください。",
                discord.Color.red()))
            return

        msg = await ctx.send(embed=self._e(
            "⏳ 同期中...", f"{top} 件を Discord へ登録しています。",
            discord.Color.blurple()))
        try:
            synced = await self.bot.tree.sync()
        except discord.HTTPException as e:
            await msg.edit(embed=self._e(
                "❌ 同期に失敗しました", f"```{e}```", discord.Color.red()))
            return

        _cfg["last_sync"] = int(time.time())
        _save()
        await msg.edit(embed=self._e(
            "✅ 同期しました",
            f"**{len(synced)} 件**を登録しました。\n"
            "**反映まで最大1時間かかります。**\n\n"
            "権限が混在しているグループは一覧に出ますが、\n"
            "権限が足りない人が実行すると断られます。",
            discord.Color.green()))

    @slash.command(name="on", brief="橋渡しを有効にする")
    @creator_only()
    async def slash_on(self, ctx: commands.Context) -> None:
        """次回の起動から `/` 対応を行います。"""
        _cfg["enabled"] = True
        _save()
        await ctx.send(embed=self._e(
            "🟢 有効にしました",
            "**再起動**すると `/` 対応が行われます。\n"
            "そのあと `!slash sync` で Discord に反映してください。",
            discord.Color.green()))

    @slash.command(name="off", brief="橋渡しを無効にする")
    @creator_only()
    async def slash_off(self, ctx: commands.Context) -> None:
        """次回の起動から `/` 対応をやめ、`!` だけに戻します。"""
        _cfg["enabled"] = False
        _save()
        await ctx.send(embed=self._e(
            "🔴 無効にしました",
            "**再起動**すると `!` だけの状態に戻ります。\n"
            "Discord 側の登録を消すには、戻したあと `!slash sync` を実行してください。",
            discord.Color.dark_gray()))

    @slash.error
    async def slash_error(self, ctx: commands.Context,
                          error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=self._e(
                "❌ 引数が足りません", "`!slash` で使い方を確認してください。",
                discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SlashBridge(bot))
    print("[SlashBridge] スラッシュ橋渡しを読み込みました（変換は on_ready で実行）")
