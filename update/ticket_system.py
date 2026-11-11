"""
Akril — チケット（整理券）システム

サポート用のフォーラムで、1人につき1枚のチケットを発行して対応する仕組み。

考え方:
  ・1枚のチケット = 1つの会話スペース（フォーラムのスレッド1つ）
  ・持てるのは常に1枚だけ。使い終わるまで次は発行できない
  ・**失効**すると、そのスレッドは閉じるが残る。もう一度発行できる
    → 2枚目を取ると、1枚目を含めて会話スペースが2つになる
    → 3枚目なら3つ。何度でも取り直せる
  ・**廃棄**は「チケットを受け取る権利」ごと取り上げる。以後は発行できない
    （取り消しもできるようにしてある）

データは毎回ディスクから読む。
コントロールパネルが JSON を書き換えた瞬間に反映させるため、
メモリに抱え込まない（他の Cog で問題になった作りを避けている）。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

import discord
from discord.ext import commands

from utils import create_embed

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
TICKET_PATH = os.path.join(BASE_DIR, "ticket_data.json")

BUTTON_ID = "akril_ticket_request"      # 常設ボタンの目印

DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled":         False,
    "forum_id":        None,   # チケットを立てるフォーラム
    "support_role_id": None,   # 対応する人のロール（スレッドに呼ぶ）
    "max_tickets":     0,      # 1人が取れる上限。0 は無制限
    "lock_on_expire":  True,   # 失効したスレッドを閉じるか
    "greeting":        "",     # スレッドの最初に添える案内文
    "panel_channel_id": None,
    "panel_message_id": None,
}

# 状態
ST_OPEN    = "open"
ST_EXPIRED = "expired"


# ══════════════════════════════════════════════════════════════════
# データ（パネルからも使う）
# ══════════════════════════════════════════════════════════════════
def load_data() -> dict:
    if not os.path.exists(TICKET_PATH):
        return {}
    try:
        with open(TICKET_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_data(data: dict) -> None:
    tmp = TICKET_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, TICKET_PATH)


def guild_block(data: dict, guild_id: int) -> dict:
    g = data.setdefault(str(guild_id), {})
    s = g.setdefault("settings", {})
    for k, v in DEFAULT_SETTINGS.items():
        s.setdefault(k, v)
    g.setdefault("tickets", {})
    g.setdefault("seq", 0)
    return g


def user_block(g: dict, user_id: int) -> dict:
    u = g["tickets"].setdefault(str(user_id), {})
    u.setdefault("revoked", False)
    u.setdefault("threads", [])
    return u


def settings_of(guild_id: int) -> dict:
    return dict(guild_block(load_data(), guild_id)["settings"])


def open_ticket_of(u: dict) -> dict | None:
    """今使えるチケット（開いているもの）。"""
    for t in u["threads"]:
        if t.get("status") == ST_OPEN:
            return t
    return None


# ══════════════════════════════════════════════════════════════════
# 発行・失効・廃棄（パネルと Discord の両方から呼ぶ）
# ══════════════════════════════════════════════════════════════════
class TicketError(Exception):
    """利用者にそのまま見せてよい理由つきのエラー。"""


async def issue_ticket(guild: discord.Guild, member: discord.Member,
                       *, by: str = "本人") -> dict:
    """チケットを1枚発行し、会話スペース（スレッド）を作る。"""
    data = load_data()
    g = guild_block(data, guild.id)
    s = g["settings"]
    u = user_block(g, member.id)

    if not s["enabled"]:
        raise TicketError("チケットの受付は今は止まっています。")
    if u["revoked"]:
        raise TicketError("チケットを受け取る権限がありません。")
    if open_ticket_of(u):
        raise TicketError("すでにチケットを1枚持っています。"
                          "今のものが終わってから次を受け取れます。")
    if s["max_tickets"] and len(u["threads"]) >= int(s["max_tickets"]):
        raise TicketError(f"受け取れる上限（{s['max_tickets']}枚）に達しています。")

    forum = guild.get_channel(int(s["forum_id"])) if s["forum_id"] else None
    if not isinstance(forum, discord.ForumChannel):
        raise TicketError("チケット用のフォーラムが設定されていません。")

    g["seq"] = int(g.get("seq", 0)) + 1
    number = g["seq"]
    nth = len(u["threads"]) + 1

    body = [f"{member.mention} さんのチケットです。",
            f"整理番号 **#{number:04d}**（この方の **{nth}** 枚目）"]
    if s["support_role_id"]:
        body.append(f"<@&{int(s['support_role_id'])}> 対応をお願いします。")
    if s["greeting"]:
        body.append("")
        body.append(str(s["greeting"]))

    try:
        created = await forum.create_thread(
            name=f"#{number:04d} {member.display_name}",
            content="\n".join(body),
            reason=f"[Akril] チケット発行（{by}）",
        )
        thread = created.thread
    except discord.Forbidden:
        raise TicketError("Akril にフォーラムへ投稿する権限がありません。")
    except discord.HTTPException as e:
        raise TicketError(f"スレッドを作れませんでした: {e}")

    rec = {
        "n": nth,
        "number": number,
        "thread_id": str(thread.id),
        "opened_at": int(time.time()),
        "status": ST_OPEN,
        "closed_at": None,
        "issued_by": by,
    }
    u["threads"].append(rec)
    save_data(data)
    return rec


async def expire_ticket(guild: discord.Guild, user_id: int,
                        *, by: str = "管理者") -> dict:
    """今のチケットを失効させる。スレッドは残したまま閉じる。

    失効しても権限は残るので、本人はもう一度受け取れる。
    そのとき会話スペースは1つ増える。
    """
    data = load_data()
    g = guild_block(data, guild.id)
    u = user_block(g, user_id)
    cur = open_ticket_of(u)
    if cur is None:
        raise TicketError("使用中のチケットがありません。")

    cur["status"] = ST_EXPIRED
    cur["closed_at"] = int(time.time())
    save_data(data)

    if g["settings"]["lock_on_expire"]:
        await _close_thread(guild, cur, f"[Akril] チケット失効（{by}）")
    return cur


async def revoke_ticket(guild: discord.Guild, user_id: int,
                        *, by: str = "管理者") -> dict:
    """廃棄。チケットを受け取る権限ごと取り上げる。

    今あるスレッドはすべて閉じ、以後は発行できなくなる。
    （restore_ticket で戻せる）
    """
    data = load_data()
    g = guild_block(data, guild.id)
    u = user_block(g, user_id)

    closed = 0
    for t in u["threads"]:
        if t.get("status") == ST_OPEN:
            t["status"] = ST_EXPIRED
            t["closed_at"] = int(time.time())
        closed += 1
    u["revoked"] = True
    u["revoked_at"] = int(time.time())
    save_data(data)

    for t in u["threads"]:
        await _close_thread(guild, t, f"[Akril] チケット廃棄（{by}）")
    return {"threads": closed}


def restore_ticket(guild_id: int, user_id: int) -> None:
    """廃棄を取り消して、また受け取れるようにする。"""
    data = load_data()
    g = guild_block(data, guild_id)
    u = user_block(g, user_id)
    if not u["revoked"]:
        raise TicketError("この人は廃棄されていません。")
    u["revoked"] = False
    u.pop("revoked_at", None)
    save_data(data)


async def _close_thread(guild: discord.Guild, rec: dict, reason: str) -> bool:
    """スレッドを閉じる。消しはしない（会話は残す）。

    型そのものではなく `archived` を持つかで判定する。
    discord.py が部分的なオブジェクトを返すことがあり、
    isinstance で縛ると黙って何もしないまま通り過ぎてしまうため。
    """
    tid = rec.get("thread_id")
    if not tid:
        return False
    try:
        th = guild.get_thread(int(tid))
        if th is None:
            th = await guild.fetch_channel(int(tid))
        if th is None or not hasattr(th, "archived"):
            return False          # スレッドではない／もう無い
        if getattr(th, "archived", False):
            return True           # すでに閉じている
        await th.edit(archived=True, locked=True, reason=reason)
        return True
    except Exception:
        return False      # 消えている・権限が無いなどは進行を止めない


# ══════════════════════════════════════════════════════════════════
# 受付ボタン
# ══════════════════════════════════════════════════════════════════
class TicketPanel(discord.ui.View):
    """再起動しても効くように timeout=None + 固定 custom_id。"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(label="チケットを受け取る", emoji="🎫",
                       style=discord.ButtonStyle.primary,
                       custom_id=BUTTON_ID)
    async def take(self, interaction: discord.Interaction,
                   button: discord.ui.Button) -> None:
        if interaction.guild is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            rec = await issue_ticket(interaction.guild, interaction.user)
        except TicketError as e:
            await interaction.followup.send(
                embed=create_embed("チケットを受け取れません", str(e),
                                   discord.Color.orange()),
                ephemeral=True)
            return
        await interaction.followup.send(
            embed=create_embed(
                "🎫 チケットを発行しました",
                f"整理番号 **#{rec['number']:04d}**\n"
                f"<#{rec['thread_id']}> でご相談ください。",
                discord.Color.green()),
            ephemeral=True)


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class TicketSystem(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        # 再起動後もパネルのボタンが押せるようにする
        self.bot.add_view(TicketPanel())

    # ── 一般向け ────────────────────────────────────────────────
    @commands.group(name="ticket", aliases=["tk"], invoke_without_command=True,
                    brief="チケットを受け取る")
    async def ticket(self, ctx: commands.Context) -> None:
        """サポート用のチケット（整理券）を1枚受け取ります。"""
        try:
            rec = await issue_ticket(ctx.guild, ctx.author)
        except TicketError as e:
            await ctx.send(embed=create_embed("チケットを受け取れません", str(e),
                                              discord.Color.orange()))
            return
        await ctx.send(embed=create_embed(
            "🎫 チケットを発行しました",
            f"整理番号 **#{rec['number']:04d}**\n<#{rec['thread_id']}> をご覧ください。",
            discord.Color.green()))

    @ticket.command(name="status", brief="自分のチケットの状態を見る")
    async def ticket_status(self, ctx: commands.Context) -> None:
        """自分が今チケットを持っているかを確認します。"""
        g = guild_block(load_data(), ctx.guild.id)
        u = user_block(g, ctx.author.id)
        if u["revoked"]:
            await ctx.send(embed=create_embed(
                "🎫 チケットの状態",
                "チケットを受け取る権限がありません。", discord.Color.red()))
            return
        cur = open_ticket_of(u)
        lines = [f"これまでの発行: **{len(u['threads'])}** 枚"]
        if cur:
            lines.append(f"使用中: **#{cur['number']:04d}** → <#{cur['thread_id']}>")
        else:
            lines.append("使用中のチケットはありません。")
        await ctx.send(embed=create_embed("🎫 チケットの状態", "\n".join(lines)))

    # ── 管理者向け ──────────────────────────────────────────────
    @ticket.command(name="panel", brief="受付ボタンを設置する")
    @commands.has_permissions(administrator=True)
    async def ticket_panel(self, ctx: commands.Context) -> None:
        """このチャンネルにチケットの受付ボタンを置きます。"""
        msg = await ctx.send(
            embed=create_embed(
                "🎫 サポートチケット",
                "下のボタンから整理券を受け取れます。\n"
                "1人につき1枚まで。対応が終わったらまた受け取れます。",
                discord.Color.blurple()),
            view=TicketPanel())
        data = load_data()
        s = guild_block(data, ctx.guild.id)["settings"]
        s["panel_channel_id"] = ctx.channel.id
        s["panel_message_id"] = msg.id
        save_data(data)

    @ticket.command(name="on", brief="チケット受付を開始する")
    @commands.has_permissions(administrator=True)
    async def ticket_on(self, ctx: commands.Context) -> None:
        """チケットの受付を始めます。"""
        self._set(ctx.guild.id, "enabled", True)
        await ctx.send(embed=create_embed("🎫 受付開始",
                                          "チケットの受付を始めました。",
                                          discord.Color.green()))

    @ticket.command(name="off", brief="チケット受付を止める")
    @commands.has_permissions(administrator=True)
    async def ticket_off(self, ctx: commands.Context) -> None:
        """チケットの受付を止めます。"""
        self._set(ctx.guild.id, "enabled", False)
        await ctx.send(embed=create_embed("🎫 受付停止",
                                          "チケットの受付を止めました。",
                                          discord.Color.orange()))

    @ticket.command(name="forum", brief="チケット用フォーラムを設定")
    @commands.has_permissions(administrator=True)
    async def ticket_forum(self, ctx: commands.Context,
                           channel: discord.ForumChannel) -> None:
        """チケットのスレッドを立てるフォーラムを指定します。"""
        self._set(ctx.guild.id, "forum_id", channel.id)
        await ctx.send(embed=create_embed(
            "🎫 設定しました", f"チケットは {channel.mention} に作られます。",
            discord.Color.green()))

    @ticket.command(name="role", brief="対応担当のロールを設定")
    @commands.has_permissions(administrator=True)
    async def ticket_role(self, ctx: commands.Context,
                          role: discord.Role) -> None:
        """チケットのスレッドで呼び出す担当ロールを指定します。"""
        self._set(ctx.guild.id, "support_role_id", role.id)
        await ctx.send(embed=create_embed(
            "🎫 設定しました", f"担当は {role.mention} になりました。",
            discord.Color.green()))

    @ticket.command(name="max", brief="1人が取れる上限を設定")
    @commands.has_permissions(administrator=True)
    async def ticket_max(self, ctx: commands.Context, count: int) -> None:
        """1人が受け取れる合計枚数の上限。0 で無制限です。"""
        self._set(ctx.guild.id, "max_tickets", max(0, count))
        await ctx.send(embed=create_embed(
            "🎫 設定しました",
            "上限なしにしました。" if count <= 0 else f"1人あたり最大 {count} 枚です。",
            discord.Color.green()))

    @ticket.command(name="expire", brief="チケットを失効させる")
    @commands.has_permissions(administrator=True)
    async def ticket_expire(self, ctx: commands.Context,
                            member: discord.Member) -> None:
        """使用中のチケットを失効させます（本人はまた受け取れます）。"""
        try:
            rec = await expire_ticket(ctx.guild, member.id,
                                      by=str(ctx.author))
        except TicketError as e:
            await ctx.send(embed=create_embed("できません", str(e),
                                              discord.Color.orange()))
            return
        await ctx.send(embed=create_embed(
            "🎫 失効しました",
            f"**{member.display_name}** のチケット **#{rec['number']:04d}** を失効しました。\n"
            "本人はもう一度受け取れます。", discord.Color.orange()))

    @ticket.command(name="revoke", brief="チケットの権限ごと廃棄する")
    @commands.has_permissions(administrator=True)
    async def ticket_revoke(self, ctx: commands.Context,
                            member: discord.Member) -> None:
        """チケットを受け取る権限ごと取り上げます（`restore` で戻せます）。"""
        await revoke_ticket(ctx.guild, member.id, by=str(ctx.author))
        await ctx.send(embed=create_embed(
            "🎫 廃棄しました",
            f"**{member.display_name}** はチケットを受け取れなくなりました。",
            discord.Color.red()))

    @ticket.command(name="restore", brief="廃棄を取り消す")
    @commands.has_permissions(administrator=True)
    async def ticket_restore(self, ctx: commands.Context,
                             member: discord.Member) -> None:
        """廃棄を取り消して、また受け取れるようにします。"""
        try:
            restore_ticket(ctx.guild.id, member.id)
        except TicketError as e:
            await ctx.send(embed=create_embed("できません", str(e),
                                              discord.Color.orange()))
            return
        await ctx.send(embed=create_embed(
            "🎫 戻しました",
            f"**{member.display_name}** はまたチケットを受け取れます。",
            discord.Color.green()))

    @ticket.command(name="list", brief="発行状況の一覧")
    @commands.has_permissions(administrator=True)
    async def ticket_list(self, ctx: commands.Context) -> None:
        """誰が何枚持っているかを一覧します。"""
        g = guild_block(load_data(), ctx.guild.id)
        rows = []
        for uid, u in g["tickets"].items():
            m = ctx.guild.get_member(int(uid)) if uid.isdigit() else None
            name = m.display_name if m else f"退出済み ({uid})"
            cur = open_ticket_of(u)
            mark = "🚫 廃棄" if u["revoked"] else (
                f"🎫 #{cur['number']:04d} 使用中" if cur else "— なし")
            rows.append(f"**{name}** … {len(u['threads'])}枚 / {mark}")
        if not rows:
            rows = ["まだ誰も受け取っていません。"]
        await ctx.send(embed=create_embed(
            "🎫 チケットの発行状況", "\n".join(rows[:30])))

    @ticket.command(name="status_all", aliases=["setting"],
                    brief="チケットの設定を表示")
    @commands.has_permissions(administrator=True)
    async def ticket_setting(self, ctx: commands.Context) -> None:
        """今のチケット設定を表示します。"""
        s = settings_of(ctx.guild.id)
        forum = ctx.guild.get_channel(int(s["forum_id"])) if s["forum_id"] else None
        role = ctx.guild.get_role(int(s["support_role_id"])) if s["support_role_id"] else None
        await ctx.send(embed=create_embed("🎫 チケットの設定", "\n".join([
            f"**受付:** {'🟢 開始中' if s['enabled'] else '🔴 停止中'}",
            f"**フォーラム:** {forum.mention if forum else '未設定'}",
            f"**担当ロール:** {role.mention if role else '未設定'}",
            f"**1人の上限:** {'無制限' if not s['max_tickets'] else str(s['max_tickets']) + ' 枚'}",
            f"**失効時に閉じる:** {'はい' if s['lock_on_expire'] else 'いいえ'}",
        ])))

    # ── 小道具 ──────────────────────────────────────────────────
    def _set(self, guild_id: int, key: str, value: Any) -> None:
        data = load_data()
        guild_block(data, guild_id)["settings"][key] = value
        save_data(data)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TicketSystem(bot))
