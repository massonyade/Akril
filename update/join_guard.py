"""
Akril — 参加時ガード (S-4)   [v4]

参加してきたメンバーを、複数の手がかりから点数化して評価する。

── 役割分担（重要）────────────────────────────────────────────────
  auto_ban.py … ban_list.json との照合と即BAN。**こちらは既存機能。触らない。**
                ban_list には荒らしだけでなく「管理者一同が苦手な人」も含まれるため、
                ヒットしたら理由を問わず即BAN、という運用になっている。
  join_guard  … ban_list に載っていない相手の評価。
                ① 作成直後のアカウントを即キック
                ② 高リスク（既定61点以上）は3日間タイムアウト
                ③ 残りをスコアリングして管理者へ通知

  ban_list にヒットした相手はこのモジュールでは**一切処理しない**。
  auto_ban が BAN する相手をこちらがキックすると二重処理になるため。

── 認証について ──────────────────────────────────────────────────
  このサーバーの認証（auth_button.py）は**全員が対象**という運用のため、
  「怪しい人だけ隔離して認証させる」という仕組みは入れていない。
  join_guard の役目は「入れるかどうか」と「管理者への情報提供」に絞る。

コマンド（管理者）:
  !join                    — 現在の設定と直近の判定
  !join on / off           — 有効・無効
  !join newage <時間>      — 作成から何時間未満を即キックするか（0で無効）
  !join threshold <点数>   — 管理者へ通知する点数の下限
  !join timeout <日数>     — 高リスク判定時のタイムアウト日数（0で無効）
  !join weights            — 点数の内訳一覧
  !join test @user         — そのユーザーが今参加したら何点になるかを試算
  !join log                — 直近20件の判定履歴
"""
from __future__ import annotations

import os
import re
import time
from datetime import timedelta

import discord
from discord.ext import commands

from utils import create_embed, load_json, save_json
from update._enforce import apply_timeout
from update.audit_log import record
from update.awl import ACT_DETECT, ACT_KICK, record_action
from update.auto_ban import _entries as _ban_entries
from update.auto_ban import _find_entry as _find_ban_entry
from update.auto_ban import _load as _load_ban_list

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "join_guard_config.json")

# 直前の参加を数えて「同時流入」を判定する窓
BURST_WINDOW_SEC = 60
LOG_KEEP = 20

# 自動生成されがちな名前（user1234 / abc12345 など）
AUTOGEN_RE = re.compile(r"^[a-z]{0,10}[._-]?\d{4,}$", re.I)

# ── 点数の内訳 ────────────────────────────────────────────────────
WEIGHTS: dict[str, dict] = {
    "age_1d":     {"points": 40, "label": "アカウント作成から1日未満"},
    "age_7d":     {"points": 20, "label": "アカウント作成から7日未満"},
    "age_30d":    {"points": 10, "label": "アカウント作成から30日未満"},
    "no_avatar":  {"points": 15, "label": "アイコンが未設定"},
    "autogen":    {"points": 20, "label": "自動生成されたような名前"},
    "burst":      {"points": 25, "label": "同時流入（直前60秒に他の参加者）"},
    "no_global":  {"points": 10, "label": "表示名が未設定"},
}

LV_SAFE  = "safe"
LV_WATCH = "watch"
LV_HIGH  = "high"

LV_LABEL = {
    LV_SAFE:  "🟢 通常",
    LV_WATCH: "🟡 要注意",
    LV_HIGH:  "🔴 高リスク",
}
LV_COLOR = {
    LV_SAFE:  discord.Color.green(),
    LV_WATCH: discord.Color.gold(),
    LV_HIGH:  discord.Color.red(),
}

DEFAULT_CONFIG = {
    "enabled":        True,
    "kick_hours":     24,    # 作成からこの時間未満なら即キック（0で無効）
    "notify_min":     31,    # この点数以上で管理者へ通知
    "high_min":       61,    # この点数以上を「高リスク」として扱う
    "high_timeout_days": 3,  # 高リスク判定でのタイムアウト日数（0で無効）
    "dm_before_kick": True,  # キック前に本人へ理由をDMする
    "log":            [],    # 直近の判定履歴
}


def _level(score: int, cfg: dict) -> str:
    if score >= cfg["high_min"]:
        return LV_HIGH
    if score >= cfg["notify_min"]:
        return LV_WATCH
    return LV_SAFE


class JoinGuard(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._cfg: dict = load_json(CONFIG_PATH, {})
        self._recent: dict[int, list[float]] = {}   # guild_id -> 参加時刻

    def cfg(self, guild_id: int) -> dict:
        cur = self._cfg.setdefault(str(guild_id), {})
        for k, v in DEFAULT_CONFIG.items():
            if k not in cur:
                cur[k] = list(v) if isinstance(v, list) else v
        return cur

    def _save(self) -> None:
        save_json(CONFIG_PATH, self._cfg)

    # ── スコア算出 ──────────────────────────────────────────────
    def score_member(self, member: discord.Member, *, count_burst: bool = True) -> tuple[int, list[str]]:
        """(合計点, 加点理由のリスト) を返す。"""
        score = 0
        hits: list[str] = []
        age = discord.utils.utcnow() - member.created_at

        if age < timedelta(days=1):
            score += WEIGHTS["age_1d"]["points"]
            hits.append(WEIGHTS["age_1d"]["label"])
        elif age < timedelta(days=7):
            score += WEIGHTS["age_7d"]["points"]
            hits.append(WEIGHTS["age_7d"]["label"])
        elif age < timedelta(days=30):
            score += WEIGHTS["age_30d"]["points"]
            hits.append(WEIGHTS["age_30d"]["label"])

        if member.avatar is None:
            score += WEIGHTS["no_avatar"]["points"]
            hits.append(WEIGHTS["no_avatar"]["label"])

        if AUTOGEN_RE.match(member.name or ""):
            score += WEIGHTS["autogen"]["points"]
            hits.append(WEIGHTS["autogen"]["label"])

        if not getattr(member, "global_name", None):
            score += WEIGHTS["no_global"]["points"]
            hits.append(WEIGHTS["no_global"]["label"])

        if count_burst:
            bucket = self._recent.get(member.guild.id, [])
            recent = [t for t in bucket if time.time() - t <= BURST_WINDOW_SEC]
            if len(recent) >= 2:
                score += WEIGHTS["burst"]["points"]
                hits.append(f"{WEIGHTS['burst']['label']}（{len(recent)}人）")

        return score, hits

    # ── 参加時の処理 ────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        cfg = self.cfg(member.guild.id)
        if not cfg["enabled"]:
            return

        # ── ban_list にヒットする相手は auto_ban に任せる ──
        try:
            entries = _ban_entries(_load_ban_list(), member.guild.id)
            if _find_ban_entry(entries, member):
                return
        except Exception:
            pass  # 照合に失敗しても join_guard 側の処理は続ける

        # 同時流入の記録
        bucket = self._recent.setdefault(member.guild.id, [])
        bucket.append(time.time())
        self._recent[member.guild.id] = [
            t for t in bucket if time.time() - t <= BURST_WINDOW_SEC
        ]

        score, hits = self.score_member(member)
        level = _level(score, cfg)

        # ── ① 作成直後のアカウントは即キック ──
        kicked = False
        kick_hours = int(cfg["kick_hours"])
        age = discord.utils.utcnow() - member.created_at
        if kick_hours > 0 and age < timedelta(hours=kick_hours):
            kicked = await self._kick_new(member, kick_hours, age)

        # ── ② 高リスク判定はタイムアウト（2026-09-10 追加）──
        # キック済みの相手には何もしない。すでにサーバーにいないため。
        # 追い出すのではなく黙らせるのは、誤検知だったときに
        # 管理者が解除するだけで済むようにするため。
        punished = ""
        if not kicked and level == LV_HIGH and cfg.get("high_timeout_days", 3) > 0:
            days = int(cfg["high_timeout_days"])
            ok, punished = await apply_timeout(
                self.bot, member, timedelta(days=days),
                reason=f"参加時の高リスク判定（{score}点）",
                source="join_guard",
                detail=" / ".join(hits)[:400],
            )

        # ── ③ 記録と通知 ──
        self._push_log(cfg, member, score, level, kicked, hits)
        self._save()

        record(
            member.guild.id, "member_join", target=member,
            detail=f"リスク {score}点 / {LV_LABEL[level]}"
                   + ("　→ 新規アカウントのため自動キック" if kicked else "")
                   + (f"　→ {punished}" if punished else ""),
        )
        if kicked:
            record_action(member.guild.id, member, ACT_KICK,
                          reason=f"作成から{kick_hours}時間未満の新規アカウント",
                          detail=f"リスク {score}点 / " + " / ".join(hits)[:300],
                          source="join_guard")
        elif level != LV_HIGH and score >= cfg["notify_min"]:
            record_action(member.guild.id, member, ACT_DETECT,
                          reason=f"参加時の要注意判定（{score}点）",
                          detail=" / ".join(hits)[:300], source="join_guard")

        if kicked or score >= cfg["notify_min"]:
            await self._notify(member, score, level, hits, kicked, kick_hours,
                               punished=punished)

    async def _kick_new(self, member: discord.Member, hours: int, age: timedelta) -> bool:
        cfg = self.cfg(member.guild.id)
        if cfg.get("dm_before_kick", True):
            try:
                await member.send(embed=create_embed(
                    "🚪 参加できませんでした",
                    f"**{member.guild.name}** では、作成直後のアカウントからの参加を制限しています。\n\n"
                    f"あなたのアカウントは作成から **{int(age.total_seconds() // 3600)} 時間** です。\n"
                    f"作成から **{hours} 時間** 以上経過してから、もう一度お試しください。",
                    discord.Color.orange(),
                ))
            except (discord.Forbidden, discord.HTTPException):
                pass
        try:
            await member.kick(reason=f"[Akril JoinGuard] 作成から{hours}時間未満の新規アカウント")
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    def _push_log(self, cfg: dict, member: discord.Member, score: int,
                  level: str, kicked: bool, hits: list[str]) -> None:
        cfg["log"].append({
            "t": int(time.time()), "id": member.id, "name": member.display_name,
            "score": score, "level": level, "kicked": kicked, "hits": hits,
        })
        cfg["log"] = cfg["log"][-LOG_KEEP:]

    async def _notify(self, member: discord.Member, score: int, level: str,
                      hits: list[str], kicked: bool, kick_hours: int,
                      *, punished: str = "") -> None:
        """gatekeeper チャンネルへ管理者向けの評価を送る。"""
        data_store = load_json("data.json", {})
        g = data_store.get(str(member.guild.id), {})
        ch_id = g.get("channels", {}).get("gatekeeper")
        if not ch_id:
            return
        ch = member.guild.get_channel(ch_id)
        if not isinstance(ch, discord.TextChannel):
            return

        bar_len = min(score // 10, 10)
        bar = "█" * bar_len + "░" * (10 - bar_len)

        embed = discord.Embed(
            title=f"{LV_LABEL[level]} — 参加者の評価",
            description=f"**{member.display_name}** (<@{member.id}>)\n`{member.id}`",
            color=LV_COLOR[level],
        )
        embed.set_thumbnail(url=member.display_avatar.url if member.display_avatar else None)
        embed.add_field(name="リスクスコア", value=f"`[{bar}]` **{score}** 点", inline=False)
        embed.add_field(
            name="加点された項目",
            value="\n".join(f"・{h}" for h in hits) if hits else "なし",
            inline=False,
        )
        embed.add_field(
            name="アカウント作成",
            value=f"<t:{int(member.created_at.timestamp())}:R>",
            inline=True,
        )
        if kicked:
            taken = (f"🚪 **自動キックしました**\n"
                     f"（作成から {kick_hours} 時間未満のため）")
        elif punished:
            taken = f"🔇 **{punished}**\n（高リスク判定のため）"
        else:
            taken = "通知のみ（この点数では自動処理していません）"
        embed.add_field(name="Akril の対応", value=taken, inline=False)
        embed.set_footer(text="点数の内訳は !join weights ・設定は !join")
        try:
            await ch.send(embed=embed)
        except discord.HTTPException:
            pass

    # ══════════════════════════════════════════════════════════════
    # コマンド
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="join", invoke_without_command=True,
                    brief="参加時のリスク評価と新規アカウントの自動キック設定")
    @commands.has_permissions(administrator=True)
    async def join_cmd(self, ctx: commands.Context) -> None:
        """参加してきたメンバーのリスク評価と、新規アカウントの自動キック設定。"""
        cfg = self.cfg(ctx.guild.id)
        kick = (f"作成から **{cfg['kick_hours']} 時間** 未満を即キック"
                if cfg["kick_hours"] > 0 else "🔴 無効（キックしない）")
        recent = cfg["log"][-5:]
        recent_txt = "\n".join(
            f"{LV_LABEL[r['level']]} **{r['name']}** — {r['score']}点"
            + ("　🚪キック" if r["kicked"] else "")
            for r in reversed(recent)
        ) or "まだ記録がありません"

        embed = create_embed(
            "🚪 参加時ガード",
            f"状態: **{'🟢 有効' if cfg['enabled'] else '🔴 無効'}**",
            discord.Color.blurple(),
        )
        embed.add_field(name="新規アカウントの自動キック", value=kick, inline=False)
        embed.add_field(name="通知する点数", value=f"**{cfg['notify_min']}** 点以上", inline=True)
        embed.add_field(name="高リスク判定", value=f"**{cfg['high_min']}** 点以上", inline=True)
        td = int(cfg.get("high_timeout_days", 3))
        embed.add_field(
            name="高リスク時の自動処罰",
            value=(f"🔇 **{td} 日間** のタイムアウト" if td else "🔴 無効（通知のみ）"),
            inline=True,
        )
        embed.add_field(name="直近の判定", value=recent_txt, inline=False)
        embed.add_field(
            name="ban_list について",
            value="BANリストに載っている相手は `auto_ban` が**即BAN**します。\n"
                  "参加時ガードでは処理しません（二重処理を防ぐため）。",
            inline=False,
        )
        embed.add_field(
            name="コマンド",
            value="`!join on/off` `!join newage <時間>` `!join threshold <点数>`\n"
                  "`!join timeout <日数>` `!join weights` `!join test @user` `!join log`",
            inline=False,
        )
        embed.set_footer(text="通知先は !setchannel gatekeeper #ch で設定したチャンネルです")
        await ctx.send(embed=embed)

    @join_cmd.command(name="on", brief="参加時ガードを有効化")
    @commands.has_permissions(administrator=True)
    async def join_on(self, ctx: commands.Context) -> None:
        """参加時ガードを有効にします。"""
        self.cfg(ctx.guild.id)["enabled"] = True
        self._save()
        await ctx.send(embed=create_embed("🟢 有効化", "参加時ガードを有効にしました。", discord.Color.green()))

    @join_cmd.command(name="off", brief="参加時ガードを無効化")
    @commands.has_permissions(administrator=True)
    async def join_off(self, ctx: commands.Context) -> None:
        """参加時ガードを無効にします。"""
        self.cfg(ctx.guild.id)["enabled"] = False
        self._save()
        await ctx.send(embed=create_embed("🔴 無効化", "参加時ガードを無効にしました。", discord.Color.orange()))

    @join_cmd.command(name="newage", brief="新規アカウントを何時間未満でキックするか設定")
    @commands.has_permissions(administrator=True)
    async def join_newage(self, ctx: commands.Context, hours: int) -> None:
        """作成から指定時間未満のアカウントを自動キックします（0で無効）。"""
        if not (0 <= hours <= 720):
            await ctx.send(embed=create_embed(
                "❌ 範囲エラー", "0〜720 の範囲で指定してください（0で無効）。", discord.Color.red()))
            return
        self.cfg(ctx.guild.id)["kick_hours"] = hours
        self._save()
        msg = (f"作成から **{hours} 時間** 未満のアカウントを自動キックします。"
               if hours else "新規アカウントの自動キックを**無効**にしました。")
        await ctx.send(embed=create_embed("⚙️ 設定変更", msg, discord.Color.green()))

    @join_cmd.command(name="threshold", brief="管理者へ通知する点数の下限を設定")
    @commands.has_permissions(administrator=True)
    async def join_threshold(self, ctx: commands.Context, points: int, high: int = 0) -> None:
        """通知する点数と、高リスク扱いにする点数を設定します。"""
        cfg = self.cfg(ctx.guild.id)
        if not (0 <= points <= 200):
            await ctx.send(embed=create_embed("❌ 範囲エラー", "0〜200 で指定してください。", discord.Color.red()))
            return
        cfg["notify_min"] = points
        if high:
            cfg["high_min"] = max(high, points)
        self._save()
        await ctx.send(embed=create_embed(
            "⚙️ 閾値変更",
            f"通知: **{cfg['notify_min']}** 点以上　/　高リスク: **{cfg['high_min']}** 点以上",
            discord.Color.green(),
        ))

    @join_cmd.command(name="timeout", brief="高リスク判定時のタイムアウト日数を設定")
    @commands.has_permissions(administrator=True)
    async def join_timeout(self, ctx: commands.Context, days: int) -> None:
        """高リスク判定を受けた参加者を何日タイムアウトするかを設定します（0で無効）。"""
        cfg = self.cfg(ctx.guild.id)
        if not (0 <= days <= 28):
            await ctx.send(embed=create_embed(
                "❌ 範囲エラー",
                "0〜28 で指定してください。（Discord のタイムアウト上限が28日のため）",
                discord.Color.red()))
            return
        cfg["high_timeout_days"] = days
        self._save()
        body = (f"高リスク（**{cfg['high_min']}** 点以上）の参加者を "
                f"**{days} 日間** タイムアウトします。"
                if days else
                "高リスク判定でのタイムアウトを**無効**にしました。通知のみになります。")
        await ctx.send(embed=create_embed("⚙️ 自動処罰の変更", body, discord.Color.green()))

    @join_cmd.command(name="weights", brief="リスク点数の内訳を表示")
    @commands.has_permissions(administrator=True)
    async def join_weights(self, ctx: commands.Context) -> None:
        """どの条件で何点加算されるかの一覧です。"""
        cfg = self.cfg(ctx.guild.id)
        body = "\n".join(f"**+{v['points']}** … {v['label']}" for v in WEIGHTS.values())
        embed = create_embed("📊 リスク点数の内訳", body, discord.Color.blurple())
        embed.add_field(
            name="判定",
            value=f"🟢 通常 … {cfg['notify_min'] - 1}点以下\n"
                  f"🟡 要注意 … {cfg['notify_min']}〜{cfg['high_min'] - 1}点\n"
                  f"🔴 高リスク … {cfg['high_min']}点以上",
            inline=False,
        )
        embed.set_footer(text="アカウント年齢は最も重いものだけが加算されます")
        await ctx.send(embed=embed)

    @join_cmd.command(name="test", brief="指定ユーザーのリスク点数を試算")
    @commands.has_permissions(administrator=True)
    async def join_test(self, ctx: commands.Context, member: discord.Member) -> None:
        """そのユーザーが今参加してきたら何点になるかを試算します。"""
        cfg = self.cfg(ctx.guild.id)
        score, hits = self.score_member(member, count_burst=False)
        level = _level(score, cfg)
        would_kick = (cfg["kick_hours"] > 0 and
                      (discord.utils.utcnow() - member.created_at) < timedelta(hours=cfg["kick_hours"]))
        bar_len = min(score // 10, 10)
        embed = create_embed(
            f"{LV_LABEL[level]} — 試算結果",
            f"**{member.display_name}** の評価\n\n"
            f"`[{'█' * bar_len}{'░' * (10 - bar_len)}]` **{score}** 点",
            LV_COLOR[level],
        )
        embed.add_field(name="加点項目", value="\n".join(f"・{h}" for h in hits) or "なし", inline=False)
        embed.add_field(
            name="今参加したら",
            value="🚪 **自動キックされます**" if would_kick else
                  ("📢 管理者へ通知されます" if score >= cfg["notify_min"] else "✅ そのまま通ります"),
            inline=False,
        )
        embed.set_footer(text="※同時流入の加点は試算に含まれません")
        await ctx.send(embed=embed)

    @join_cmd.command(name="log", brief="直近の参加者判定の履歴")
    @commands.has_permissions(administrator=True)
    async def join_log(self, ctx: commands.Context) -> None:
        """直近20件の参加者評価の履歴です。"""
        cfg = self.cfg(ctx.guild.id)
        if not cfg["log"]:
            await ctx.send(embed=create_embed(
                "📋 判定履歴", "まだ記録がありません。", discord.Color.dark_gray()))
            return
        lines = []
        for r in reversed(cfg["log"]):
            mark = "　🚪 キック" if r["kicked"] else ""
            lines.append(
                f"{LV_LABEL[r['level']]} **{r['name']}** — {r['score']}点{mark}　<t:{r['t']}:R>"
                + (f"\n　└ {', '.join(r['hits'][:3])}" if r["hits"] else "")
            )
        await ctx.send(embed=create_embed(
            "📋 参加者の判定履歴", "\n".join(lines)[:4000], discord.Color.blurple()))

    @join_cmd.error
    async def join_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=create_embed(
                "🔒 権限エラー", "このコマンドには **管理者** 権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=create_embed(
                "❌ 引数エラー",
                "`!join newage 24` / `!join threshold 31` / `!join test @user`",
                discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(JoinGuard(bot))
    print("[JoinGuard] 参加時ガードを読み込みました")
