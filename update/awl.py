"""
Akril — AkrilWarningMemberLog (!awl)

セキュリティ関連の「警告・処罰・その回数」を一箇所に記録する台帳。

なぜ独立したモジュールにしたか:
  警告は warn_records.json、NSFW 違反は nsfw_config.json、
  監査イベントは audit_timeline.json と、記録先がばらばらだった。
  「この人は過去に何回やらかしたか」を出すのに3ファイルを突き合わせる必要があり、
  自動処罰の判断材料としても使えなかった。ここに集約する。

audit_log.py との違い:
  audit_log … サーバーで起きた出来事すべての時系列（誰が何をしたか）
  awl       … Akril がメンバーに対して下した処分と、その累積回数

他モジュールからの使い方:
    from update.awl import record_action, ACT_TIMEOUT
    record_action(guild.id, member, ACT_TIMEOUT,
                  reason="チャンネル大量削除", duration="7日",
                  source="security_suite")

コマンド:
  !awl                  — 概要とヘルプ
  !awl user <@ユーザー>  — その人の処分履歴と回数
  !awl list [ページ]     — サーバー全体の直近ログ
  !awl stats            — 処分の種類別集計
  !awl top              — 処分回数の多い順
  !awl search <語>      — 理由・詳細の全文検索
  !awl clear <@ユーザー> — その人の記録を消す（確認あり）
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord.ext import commands, tasks

from utils import create_embed, load_json, save_json

BASE_DIR  = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE_DIR, "awl_log.json")
JST       = timezone(timedelta(hours=9))

# ── 処分の種類 ────────────────────────────────────────────────────
ACT_BAN      = "ban"
ACT_KICK     = "kick"
ACT_TIMEOUT  = "timeout"
ACT_DELETE   = "delete"
ACT_WARN     = "warn"
ACT_FREEZE   = "freeze"
ACT_DETECT   = "detect"     # 検知したが処分はしていない
ACT_FAILED   = "failed"     # 処分しようとしたが権限不足などで失敗

ACT_META: dict[str, dict[str, Any]] = {
    ACT_BAN:     {"label": "BAN",        "icon": "⛔", "weight": 100},
    ACT_KICK:    {"label": "キック",      "icon": "👢", "weight": 60},
    ACT_TIMEOUT: {"label": "タイムアウト", "icon": "🔇", "weight": 40},
    ACT_FREEZE:  {"label": "権限凍結",    "icon": "🧊", "weight": 40},
    ACT_WARN:    {"label": "警告",        "icon": "⚠️", "weight": 20},
    ACT_DELETE:  {"label": "メッセージ削除", "icon": "🗑️", "weight": 5},
    ACT_DETECT:  {"label": "検知のみ",    "icon": "👁️", "weight": 1},
    ACT_FAILED:  {"label": "処分失敗",    "icon": "❗", "weight": 0},
}
ACT_ORDER = [ACT_BAN, ACT_KICK, ACT_TIMEOUT, ACT_FREEZE, ACT_WARN,
             ACT_DELETE, ACT_DETECT, ACT_FAILED]

# 台帳の上限。counts（累積回数）は消さないので、
# 履歴が流れても「何回やったか」は残り続ける。
MAX_EVENTS     = 5000
RETENTION_DAYS = 180
FLUSH_SEC      = 30
PAGE_SIZE      = 8

# ── 保存領域 ──────────────────────────────────────────────────────
_store: dict[str, dict[str, Any]] = load_json(DATA_PATH, {})
_dirty = False


def _guild(gid: int | str) -> dict[str, Any]:
    g = _store.setdefault(str(gid), {})
    g.setdefault("events", [])
    g.setdefault("counts", {})   # user_id -> {action: n}
    g.setdefault("seeded", False)
    return g


def flush(force: bool = False) -> None:
    global _dirty
    if _dirty or force:
        save_json(DATA_PATH, _store)
        _dirty = False


def _touch() -> None:
    global _dirty
    _dirty = True


def _ident(obj: Any) -> tuple[int | None, str]:
    if obj is None:
        return None, "不明"
    uid = getattr(obj, "id", None)
    name = getattr(obj, "display_name", None) or getattr(obj, "name", None) or str(obj)
    return uid, str(name)


# ══════════════════════════════════════════════════════════════════
# 公開 API
# ══════════════════════════════════════════════════════════════════
def record_action(
    guild_id: int,
    target: Any,
    action: str,
    *,
    reason: str = "",
    detail: str = "",
    source: str = "",
    duration: str | None = None,
    moderator: Any = None,
    channel: Any = None,
) -> int:
    """処分を1件記録し、そのユーザーのその処分の累積回数を返す。

    他モジュールから呼ばれる想定。例外を投げないこと（呼び出し側の処分処理を
    ここで止めてしまわないため）。
    """
    try:
        g = _guild(guild_id)
        uid, uname = _ident(target)
        mid, mname = _ident(moderator) if moderator is not None else (None, "")

        ev = {
            "ts":       int(time.time()),
            "action":   action,
            "user_id":  uid,
            "user_name": uname,
            "reason":   reason[:300],
            "detail":   detail[:500],
            "source":   source,
            "duration": duration,
            "mod_id":   mid,
            "mod_name": mname,
            "channel_id": getattr(channel, "id", None),
            "channel_name": getattr(channel, "name", None),
        }
        g["events"].append(ev)

        n = 0
        if uid is not None:
            c = g["counts"].setdefault(str(uid), {})
            c[action] = c.get(action, 0) + 1
            c["_last"] = ev["ts"]
            c["_name"] = uname
            n = c[action]

        _prune(g)
        _touch()
        # 重い処分は即保存する。取りこぼすと再発時の判断材料が消えるため。
        if action in (ACT_BAN, ACT_KICK, ACT_TIMEOUT, ACT_FREEZE):
            flush(force=True)
        return n
    except Exception:  # noqa: BLE001 — 記録の失敗で処分を止めない
        return 0


def count_of(guild_id: int, user_id: int, action: str | None = None) -> int:
    """そのユーザーの処分回数。action 未指定なら検知・削除を除く合計。"""
    c = _guild(guild_id)["counts"].get(str(user_id), {})
    if action:
        return int(c.get(action, 0))
    return sum(
        int(v) for k, v in c.items()
        if not k.startswith("_") and k not in (ACT_DETECT, ACT_DELETE)
    )


def get_events(
    guild_id: int,
    *,
    user_id: int | None = None,
    action: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """新しい順に取り出す。"""
    evs = _guild(guild_id)["events"]
    out = []
    for ev in reversed(evs):
        if user_id is not None and ev.get("user_id") != user_id:
            continue
        if action and ev.get("action") != action:
            continue
        out.append(ev)
        if len(out) >= limit:
            break
    return out


def summary_line(guild_id: int, user_id: int) -> str:
    """「BAN 0 / キック 1 / タイムアウト 3」形式の1行。処分ゼロなら空文字。"""
    c = _guild(guild_id)["counts"].get(str(user_id), {})
    parts = [
        f"{ACT_META[a]['label']} {c[a]}"
        for a in ACT_ORDER
        if c.get(a) and a not in (ACT_DETECT,)
    ]
    return " / ".join(parts)


def _prune(g: dict) -> None:
    cutoff = int(time.time()) - RETENTION_DAYS * 86400
    evs = g["events"]
    if len(evs) > MAX_EVENTS or (evs and evs[0]["ts"] < cutoff):
        g["events"] = [e for e in evs if e["ts"] >= cutoff][-MAX_EVENTS:]


# ══════════════════════════════════════════════════════════════════
# 既存データの取り込み（初回のみ）
# ══════════════════════════════════════════════════════════════════
def _seed_from_existing(guild_id: int) -> int:
    """warn_records.json と nsfw_config.json から過去の処分を1回だけ取り込む。

    !awl を新設しただけでは過去が空になってしまうため、
    すでに他ファイルに残っている履歴を初回アクセス時に引き継ぐ。
    """
    g = _guild(guild_id)
    if g.get("seeded"):
        return 0
    g["seeded"] = True
    added = 0

    # ── 警告システム ──
    try:
        warns = load_json(os.path.join(BASE_DIR, "warn_records.json"), {})
        users = warns.get(str(guild_id), {}).get("users", {})
        for uid, rec in users.items():
            for h in rec.get("history", []):
                punish = str(h.get("punishment", "警告"))
                if punish.startswith("BAN"):
                    act = ACT_BAN
                elif punish.startswith("タイムアウト"):
                    act = ACT_TIMEOUT
                else:
                    act = ACT_WARN
                ts = _parse_ts(h.get("timestamp"))
                g["events"].append({
                    "ts": ts, "action": act,
                    "user_id": int(uid) if str(uid).isdigit() else None,
                    "user_name": h.get("warned_user_name", "不明"),
                    "reason": str(h.get("reason", ""))[:300],
                    "detail": f"警告 {h.get('warn_count_at_issue', '?')} 回目",
                    "source": "warn_system(取り込み)",
                    "duration": punish if act == ACT_TIMEOUT else None,
                    "mod_id": h.get("warned_by_id"),
                    "mod_name": h.get("warned_by_name", ""),
                    "channel_id": None, "channel_name": None,
                })
                c = g["counts"].setdefault(str(uid), {})
                c[act] = c.get(act, 0) + 1
                c["_name"] = h.get("warned_user_name", "不明")
                c["_last"] = ts
                added += 1
    except Exception:  # noqa: BLE001
        pass

    # ── NSFW フィルターの違反回数 ──
    try:
        nsfw = load_json(os.path.join(BASE_DIR, "nsfw_config.json"), {})
        viol = nsfw.get(str(guild_id), {}).get("violations", {})
        for uid, n in viol.items():
            c = g["counts"].setdefault(str(uid), {})
            c[ACT_DELETE] = c.get(ACT_DELETE, 0) + int(n)
            c.setdefault("_name", "不明")
            added += int(n)
    except Exception:  # noqa: BLE001
        pass

    g["events"].sort(key=lambda e: e["ts"])
    _prune(g)
    _touch()
    return added


def _parse_ts(s: Any) -> int:
    if not s:
        return int(time.time())
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return int(datetime.strptime(str(s), fmt).replace(tzinfo=JST).timestamp())
        except ValueError:
            continue
    return int(time.time())


# ══════════════════════════════════════════════════════════════════
# 表示
# ══════════════════════════════════════════════════════════════════
def _fmt_ev(ev: dict, *, with_user: bool = True) -> str:
    meta = ACT_META.get(ev["action"], {"icon": "•", "label": ev["action"]})
    when = f"<t:{ev['ts']}:R>"
    head = f"{meta['icon']} **{meta['label']}**"
    if ev.get("duration"):
        head += f"（{ev['duration']}）"
    who = f" — {ev.get('user_name', '不明')}" if with_user else ""
    body = ev.get("reason") or ev.get("detail") or "理由なし"
    src = f"`{ev['source']}`" if ev.get("source") else ""
    return f"{head}{who}\n　{when}　{body}\n　{src}".rstrip()


class LogPager(discord.ui.View):
    def __init__(self, pages: list[discord.Embed], author_id: int) -> None:
        super().__init__(timeout=180)
        self.pages = pages
        self.index = 0
        self.author_id = author_id
        self._refresh()

    def _refresh(self) -> None:
        self.prev_btn.disabled = self.index == 0
        self.next_btn.disabled = self.index >= len(self.pages) - 1
        self.page_btn.label = f"{self.index + 1} / {len(self.pages)}"

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message("操作できません。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.index = max(0, self.index - 1)
        self._refresh()
        await i.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.primary, disabled=True)
    async def page_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        pass

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.index = min(len(self.pages) - 1, self.index + 1)
        self._refresh()
        await i.response.edit_message(embed=self.pages[self.index], view=self)

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True


def _paginate(evs: list[dict], title: str, color: discord.Color,
              *, with_user: bool = True, foot: str = "") -> list[discord.Embed]:
    if not evs:
        return [create_embed(title, "記録はありません。", discord.Color.dark_gray())]
    pages = []
    for i in range(0, len(evs), PAGE_SIZE):
        chunk = evs[i:i + PAGE_SIZE]
        e = discord.Embed(
            title=title,
            description="\n\n".join(_fmt_ev(ev, with_user=with_user) for ev in chunk),
            color=color,
        )
        e.set_footer(text=foot or f"全 {len(evs)} 件")
        pages.append(e)
    return pages


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class AkrilWarningMemberLog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.flusher.start()

    def cog_unload(self) -> None:
        self.flusher.cancel()
        flush(force=True)

    @tasks.loop(seconds=FLUSH_SEC)
    async def flusher(self) -> None:
        flush()

    @flusher.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    # ── !awl ──────────────────────────────────────────────────────
    @commands.group(name="awl", aliases=["warnlog"], invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def awl(self, ctx: commands.Context) -> None:
        n = _seed_from_existing(ctx.guild.id)
        g = _guild(ctx.guild.id)
        total = len(g["events"])
        people = len([k for k in g["counts"] if k.isdigit()])

        by_act = {}
        for ev in g["events"]:
            by_act[ev["action"]] = by_act.get(ev["action"], 0) + 1
        lines = [
            f"{ACT_META[a]['icon']} {ACT_META[a]['label']}　**{by_act.get(a, 0)}** 件"
            for a in ACT_ORDER if by_act.get(a)
        ] or ["まだ記録がありません。"]

        embed = discord.Embed(
            title="📒 AkrilWarningMemberLog",
            description=(
                "Akril がこのサーバーで下した処分の台帳です。\n"
                "自動処罰・手動処罰の両方がここに集まります。"
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(name="記録件数", value=f"**{total}** 件 / 対象 **{people}** 人", inline=True)
        embed.add_field(name="保持期間", value=f"{RETENTION_DAYS} 日", inline=True)
        embed.add_field(name="内訳", value="\n".join(lines), inline=False)
        embed.add_field(
            name="使い方",
            value=(
                "`!awl user <@ユーザー>` — その人の履歴と回数\n"
                "`!awl list [ページ]` — 直近のログ\n"
                "`!awl stats` — 種類別の集計\n"
                "`!awl top` — 処分回数の多い順\n"
                "`!awl search <語>` — 理由を全文検索\n"
                "`!awl clear <@ユーザー>` — 記録を消す"
            ),
            inline=False,
        )
        if n:
            embed.set_footer(text=f"既存の警告記録から {n} 件を取り込みました")
        await ctx.send(embed=embed)

    @awl.command(name="user", aliases=["u", "member"])
    @commands.has_permissions(administrator=True)
    async def awl_user(self, ctx: commands.Context,
                       member: discord.Member | discord.User) -> None:
        _seed_from_existing(ctx.guild.id)
        evs = get_events(ctx.guild.id, user_id=member.id, limit=200)
        c = _guild(ctx.guild.id)["counts"].get(str(member.id), {})

        counts = "\n".join(
            f"{ACT_META[a]['icon']} {ACT_META[a]['label']}　**{c[a]}** 回"
            for a in ACT_ORDER if c.get(a)
        ) or "処分の記録はありません。"

        risk = sum(ACT_META.get(a, {}).get("weight", 0) * int(v)
                   for a, v in c.items() if not a.startswith("_"))
        if risk >= 100:
            level, color = "🔴 要注意", discord.Color.red()
        elif risk >= 40:
            level, color = "🟠 経過観察", discord.Color.orange()
        elif risk > 0:
            level, color = "🟡 軽微", discord.Color.gold()
        else:
            level, color = "🟢 記録なし", discord.Color.green()

        head = discord.Embed(
            title=f"📒 {member.display_name} の処分履歴",
            description=f"<@{member.id}>　`{member.id}`",
            color=color,
        )
        head.add_field(name="累積", value=counts, inline=False)
        head.add_field(name="評価", value=f"{level}（スコア {risk}）", inline=True)
        if c.get("_last"):
            head.add_field(name="最終", value=f"<t:{int(c['_last'])}:R>", inline=True)
        head.set_thumbnail(url=member.display_avatar.url if member.display_avatar else None)

        pages = [head]
        if evs:
            pages += _paginate(
                evs, f"📒 {member.display_name} の記録", color, with_user=False
            )
        if len(pages) == 1:
            await ctx.send(embed=pages[0])
        else:
            view = LogPager(pages, ctx.author.id)
            await ctx.send(embed=pages[0], view=view)

    @awl.command(name="list", aliases=["ls", "log"])
    @commands.has_permissions(administrator=True)
    async def awl_list(self, ctx: commands.Context, page: int = 1) -> None:
        _seed_from_existing(ctx.guild.id)
        evs = get_events(ctx.guild.id, limit=300)
        pages = _paginate(evs, "📒 処分ログ（新しい順）", discord.Color.blurple())
        idx = max(0, min(len(pages) - 1, page - 1))
        if len(pages) == 1:
            await ctx.send(embed=pages[0])
            return
        view = LogPager(pages, ctx.author.id)
        view.index = idx
        view._refresh()
        await ctx.send(embed=pages[idx], view=view)

    @awl.command(name="stats", aliases=["stat"])
    @commands.has_permissions(administrator=True)
    async def awl_stats(self, ctx: commands.Context) -> None:
        _seed_from_existing(ctx.guild.id)
        g = _guild(ctx.guild.id)
        now = int(time.time())
        spans = {"24時間": 86400, "7日": 604800, "30日": 2592000, "全期間": 10**12}

        rows = []
        for label, sec in spans.items():
            cnt = {}
            for ev in g["events"]:
                if now - ev["ts"] <= sec:
                    cnt[ev["action"]] = cnt.get(ev["action"], 0) + 1
            body = " / ".join(
                f"{ACT_META[a]['label']} {cnt[a]}" for a in ACT_ORDER if cnt.get(a)
            ) or "なし"
            rows.append(f"**{label}**　{body}")

        by_src = {}
        for ev in g["events"]:
            s = ev.get("source") or "不明"
            by_src[s] = by_src.get(s, 0) + 1
        src = "\n".join(
            f"`{k}` — {v} 件"
            for k, v in sorted(by_src.items(), key=lambda x: -x[1])[:10]
        ) or "なし"

        embed = discord.Embed(title="📊 処分の集計", color=discord.Color.blurple())
        embed.add_field(name="期間別", value="\n".join(rows), inline=False)
        embed.add_field(name="発生元", value=src, inline=False)
        await ctx.send(embed=embed)

    @awl.command(name="top")
    @commands.has_permissions(administrator=True)
    async def awl_top(self, ctx: commands.Context) -> None:
        _seed_from_existing(ctx.guild.id)
        g = _guild(ctx.guild.id)
        scored = []
        for uid, c in g["counts"].items():
            if not uid.isdigit():
                continue
            risk = sum(ACT_META.get(a, {}).get("weight", 0) * int(v)
                       for a, v in c.items() if not a.startswith("_"))
            if risk:
                scored.append((risk, uid, c))
        scored.sort(reverse=True)

        if not scored:
            await ctx.send(embed=create_embed(
                "📒 処分ランキング", "記録はありません。", discord.Color.green()))
            return

        lines = []
        for i, (risk, uid, c) in enumerate(scored[:15], 1):
            detail = " / ".join(
                f"{ACT_META[a]['label']}{c[a]}" for a in ACT_ORDER if c.get(a)
            )
            lines.append(f"**{i}.** <@{uid}>　スコア **{risk}**\n　{detail}")

        await ctx.send(embed=create_embed(
            "📒 処分スコアの高い順", "\n".join(lines), discord.Color.orange()))

    @awl.command(name="search", aliases=["find"])
    @commands.has_permissions(administrator=True)
    async def awl_search(self, ctx: commands.Context, *, query: str) -> None:
        _seed_from_existing(ctx.guild.id)
        q = query.lower()
        hits = [
            ev for ev in get_events(ctx.guild.id, limit=5000)
            if q in (ev.get("reason", "") + ev.get("detail", "")
                     + ev.get("source", "") + ev.get("user_name", "")).lower()
        ]
        pages = _paginate(hits, f"🔍 「{query}」の検索結果", discord.Color.blurple())
        if len(pages) == 1:
            await ctx.send(embed=pages[0])
        else:
            await ctx.send(embed=pages[0], view=LogPager(pages, ctx.author.id))

    @awl.command(name="clear")
    @commands.has_permissions(administrator=True)
    async def awl_clear(self, ctx: commands.Context,
                        member: discord.Member | discord.User) -> None:
        g = _guild(ctx.guild.id)
        before = len(g["events"])
        g["events"] = [e for e in g["events"] if e.get("user_id") != member.id]
        g["counts"].pop(str(member.id), None)
        removed = before - len(g["events"])
        flush(force=True)
        await ctx.send(embed=create_embed(
            "🧹 記録を削除しました",
            f"{member.mention} の記録 **{removed} 件** と累積回数を消去しました。",
            discord.Color.orange(),
        ))

    @awl.error
    async def awl_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドは管理者のみ実行できます。", discord.Color.red()))
        elif isinstance(error, (commands.MemberNotFound, commands.UserNotFound)):
            await ctx.send(embed=create_embed(
                "❌ 見つかりません", "ユーザーを特定できませんでした。", discord.Color.red()))
        elif isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(embed=create_embed(
                "❌ 引数が足りません", f"`!awl {ctx.invoked_with}` の使い方は `!awl` で確認できます。",
                discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AkrilWarningMemberLog(bot))
    print("[Security] AkrilWarningMemberLog(!awl) を読み込みました")
