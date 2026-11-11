"""
Akril — しりとり (!sr)

コイン経済に接続した、会話が生まれるタイプのミニゲーム。
既存のミニゲーム（BJ・宝くじ・株）はすべて運まかせで1人で完結するため、
「他の人と喋らないと成立しない遊び」を1つ足す狙い。

報酬:
  つながった1語につき **30コイン**（サーバーごとに変更可）。
  ただし **直前の回答が自分だった場合は報酬なし**。
  1人で延々と続けてコインを刷るのを防ぐため。ゲーム自体は続行できる。
  さらに1日あたりの獲得回数に上限を設けている（既定20回 = 600コイン）。

判定について:
  辞書は持たないので「実在する単語か」は判定しない。
  漢字は読みが分からないため **ひらがな・カタカナのみ** を受け付ける。
  この方式は辞書なしのしりとりBotでは一般的で、
  誤判定で場が止まるより、人間同士で突っ込み合うほうが盛り上がる。

ルール:
  ・2〜32文字のひらがな／カタカナ
  ・前の語の最後の文字から始める（濁点の有無はどちらでもよい）
  ・「ん」で終わったら負け
  ・既に出た語は使えない
  ・2人以上いるときは連続で答えられない

コマンド:
  !sr              — 状態とヘルプ
  !sr start        — このチャンネルで開始
  !sr end          — 終了
  !sr rank         — 通算成績のランキング
  !sr rule         — ルールの説明
  !sr reward <額>  — 1語あたりの報酬（管理者）
  !sr cap <回数>   — 1日の報酬上限（管理者）
"""
from __future__ import annotations

import os
import random
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from update.economy import eco_add
from utils import create_embed, load_config, load_json, save_json

BASE_DIR  = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(BASE_DIR, "shiritori_data.json")
JST       = timezone(timedelta(hours=9))

IDLE_END_SEC   = 900     # この秒数だけ発言が無ければ自動終了
MIN_LEN        = 2
# 上限を決めておく理由: Discord のメッセージは最大 4000 文字ある。
# 2000 文字のひらがなを1語として通すと、
#   ・終了時の「最後の流れ」がフィールド上限 1024 文字を超えて送信に失敗する
#   ・used 集合と保存 JSON が無駄に膨らむ
# 実在する日本語の単語はこの長さに収まる。
MAX_LEN        = 32
DEFAULT_REWARD = 30
DEFAULT_CAP    = 20      # 1日に報酬をもらえる回数

# ── かな処理 ──────────────────────────────────────────────────────
_ROWS = {
    "あいうえお": "あいうえお",
    "かきくけこ": "あいうえお",
    "がぎぐげご": "あいうえお",
    "さしすせそ": "あいうえお",
    "ざじずぜぞ": "あいうえお",
    "たちつてと": "あいうえお",
    "だぢづでど": "あいうえお",
    "なにぬねの": "あいうえお",
    "はひふへほ": "あいうえお",
    "ばびぶべぼ": "あいうえお",
    "ぱぴぷぺぽ": "あいうえお",
    "まみむめも": "あいうえお",
    "らりるれろ": "あいうえお",
}
VOWEL: dict[str, str] = {}
for _kana, _v in _ROWS.items():
    for _i, _c in enumerate(_kana):
        VOWEL[_c] = _v[_i]
VOWEL.update({"や": "あ", "ゆ": "う", "よ": "お", "わ": "あ", "を": "お"})

SMALL = {
    "ぁ": "あ", "ぃ": "い", "ぅ": "う", "ぇ": "え", "ぉ": "お",
    "ゃ": "や", "ゅ": "ゆ", "ょ": "よ", "っ": "つ", "ゎ": "わ",
}
# 濁点・半濁点を外した形。しりとりでは「が」で終わったら「か」から始めてもよい。
BASE = {
    "が": "か", "ぎ": "き", "ぐ": "く", "げ": "け", "ご": "こ",
    "ざ": "さ", "じ": "し", "ず": "す", "ぜ": "せ", "ぞ": "そ",
    "だ": "た", "ぢ": "ち", "づ": "つ", "で": "て", "ど": "と",
    "ば": "は", "び": "ひ", "ぶ": "ふ", "べ": "へ", "ぼ": "ほ",
    "ぱ": "は", "ぴ": "ひ", "ぷ": "ふ", "ぺ": "へ", "ぽ": "ほ",
}
KANA_RE = re.compile(r"^[ぁ-んー]+$")


def to_hira(s: str) -> str:
    """カタカナをひらがなに寄せ、全角半角を揃える。"""
    s = unicodedata.normalize("NFKC", s or "").strip()
    out = []
    for ch in s:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:      # カタカナ
            out.append(chr(code - 0x60))
        elif ch in ("ｰ", "—", "–", "‐", "−", "-"):
            out.append("ー")
        else:
            out.append(ch)
    return "".join(out)


def is_word(s: str) -> bool:
    return bool(KANA_RE.match(s)) and MIN_LEN <= len(s) <= MAX_LEN


def tail_kana(word: str) -> str:
    """しりとりで「次につながる文字」を1つ返す。"""
    w = word
    # 末尾の長音は直前の母音に置き換える
    while w and w[-1] == "ー":
        w = w[:-1]
        if not w:
            return ""
        v = VOWEL.get(SMALL.get(w[-1], w[-1]))
        if v:
            return v
    if not w:
        return ""
    last = w[-1]
    return SMALL.get(last, last)


def head_kana(word: str) -> str:
    first = word[0] if word else ""
    return SMALL.get(first, first)


def accepts(tail: str) -> set[str]:
    """その文字で終わったとき、次の語の頭として認める文字の集合。"""
    if not tail:
        return set()
    s = {tail}
    if tail in BASE:
        s.add(BASE[tail])
    for dak, base in BASE.items():
        if base == tail:
            s.add(dak)
    return s


async def _react(message: discord.Message, emoji: str) -> None:
    """リアクション権限が無くても進行を止めない。"""
    try:
        await message.add_reaction(emoji)
    except (discord.Forbidden, discord.HTTPException):
        pass


# ── セッション ────────────────────────────────────────────────────
class Session:
    def __init__(self, channel_id: int, starter_id: int, first_word: str) -> None:
        self.channel_id = channel_id
        self.starter_id = starter_id
        self.words: list[tuple[int, str]] = [(0, first_word)]  # (発言者ID, 語)
        self.used: set[str] = {first_word}
        self.last_author: int | None = None
        self.participants: set[int] = set()
        self.started_at = time.time()
        self.touched_at = time.time()

    @property
    def last_word(self) -> str:
        return self.words[-1][1]

    @property
    def chain(self) -> int:
        return len(self.words) - 1


START_WORDS = [
    "しりとり", "あかり", "さくら", "みかん", "たいよう", "ひまわり",
    "そらいろ", "こもれび", "なつやすみ", "ゆきだるま", "きらきら", "つきあかり",
]


class Shiritori(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._data: dict = load_json(DATA_PATH, {})
        self._sessions: dict[int, Session] = {}
        self._dirty = False
        try:
            self._prefix = str(load_config().get("prefix", "!"))
        except Exception:  # noqa: BLE001
            self._prefix = "!"
        self.reaper.start()

    def cog_unload(self) -> None:
        self.reaper.cancel()
        self._save(force=True)

    # ── 保存 ──────────────────────────────────────────────────────
    def g(self, guild_id: int) -> dict:
        cur = self._data.setdefault(str(guild_id), {})
        st = cur.setdefault("settings", {})
        st.setdefault("reward", DEFAULT_REWARD)
        st.setdefault("daily_cap", DEFAULT_CAP)
        st.setdefault("enabled", True)
        cur.setdefault("stats", {})
        cur.setdefault("daily", {"date": "", "counts": {}})
        return cur

    def _save(self, force: bool = False) -> None:
        if self._dirty or force:
            save_json(DATA_PATH, self._data)
            self._dirty = False

    def stat(self, guild_id: int, user_id: int) -> dict:
        s = self.g(guild_id)["stats"].setdefault(str(user_id), {})
        for k in ("words", "earned", "best_chain", "losses"):
            s.setdefault(k, 0)
        return s

    def _daily_used(self, guild_id: int, user_id: int) -> int:
        d = self.g(guild_id)["daily"]
        today = datetime.now(JST).strftime("%Y-%m-%d")
        if d.get("date") != today:
            d["date"] = today
            d["counts"] = {}
            self._dirty = True
        return int(d["counts"].get(str(user_id), 0))

    def _daily_bump(self, guild_id: int, user_id: int) -> None:
        d = self.g(guild_id)["daily"]
        d["counts"][str(user_id)] = self._daily_used(guild_id, user_id) + 1
        self._dirty = True

    # ── 放置セッションの片付け ────────────────────────────────────
    @tasks.loop(minutes=2)
    async def reaper(self) -> None:
        now = time.time()
        for cid, s in list(self._sessions.items()):
            if now - s.touched_at < IDLE_END_SEC:
                continue
            self._sessions.pop(cid, None)
            ch = self.bot.get_channel(cid)
            if isinstance(ch, discord.TextChannel):
                try:
                    await ch.send(embed=create_embed(
                        "🕛 しりとりを終了しました",
                        f"しばらく発言が無かったため終了しました。\n"
                        f"続いた語数: **{s.chain}**　`!sr start` でまた始められます。",
                        discord.Color.dark_gray(),
                    ))
                except discord.HTTPException:
                    pass
        self._save()

    @reaper.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()

    # ── 進行 ──────────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return
        s = self._sessions.get(message.channel.id)
        if not s:
            return
        raw = (message.content or "").strip()
        if not raw or raw.startswith(self._prefix):
            return   # コマンドはしりとりの回答として扱わない

        word = to_hira(raw)
        if not is_word(word):
            return   # ひらがな・カタカナ以外は普通の会話として無視する

        try:
            await self._judge(message, s, word)
        except discord.HTTPException:
            pass   # 元メッセージが消された場合など。ゲームは続行する

    async def _judge(self, message: discord.Message, s: Session, word: str) -> None:
        gid, uid = message.guild.id, message.author.id
        cfg = self.g(gid)["settings"]

        # 連続回答の禁止（2人以上で遊んでいるときのみ）
        if s.last_author == uid and len(s.participants | {uid}) >= 2:
            await message.reply(embed=create_embed(
                "🙅 連続では答えられません",
                "ほかの人の番です。少し待ってください。",
                discord.Color.orange(),
            ), delete_after=8, mention_author=False)
            return

        ok_heads = accepts(tail_kana(s.last_word))
        if ok_heads and head_kana(word) not in ok_heads:
            await _react(message, "❌")
            await message.reply(embed=create_embed(
                "❌ つながっていません",
                f"直前の語は **{s.last_word}**。\n"
                f"**「{'」か「'.join(sorted(ok_heads))}」** から始めてください。",
                discord.Color.red(),
            ), delete_after=10, mention_author=False)
            return

        if word in s.used:
            await _react(message, "♻️")
            await message.reply(embed=create_embed(
                "♻️ もう出ています",
                f"**{word}** はすでに使われました。別の語をどうぞ。",
                discord.Color.orange(),
            ), delete_after=10, mention_author=False)
            return

        # 「ん」で終わったら負け
        if word.rstrip("ー").endswith("ん"):
            await self._lose(message, s, word)
            return

        # ── 成立 ──
        s.words.append((uid, word))
        s.used.add(word)
        prev_author = s.last_author
        s.last_author = uid
        s.participants.add(uid)
        s.touched_at = time.time()

        st = self.stat(gid, uid)
        st["words"] += 1
        st["best_chain"] = max(st["best_chain"], s.chain)
        self._dirty = True

        # 報酬。自分の直後に自分が答えた場合は出さない（1人で刷れないように）
        reward = int(cfg.get("reward", DEFAULT_REWARD))
        cap = int(cfg.get("daily_cap", DEFAULT_CAP))
        used = self._daily_used(gid, uid)
        note = ""
        if prev_author is not None and prev_author != uid and reward > 0:
            if used < cap:
                eco_add(gid, uid, reward)
                st["earned"] += reward
                self._daily_bump(gid, uid)
                note = f"　**+{reward}コイン**"
            else:
                note = f"　（本日の報酬上限 {cap} 回に達しています）"

        await _react(message, "✅")
        nxt = tail_kana(word)
        await message.channel.send(
            f"✅ **{word}**{note}　→ 次は **「{nxt}」** から　"
            f"（{s.chain} 語目）",
            delete_after=None if s.chain % 10 == 0 else 25,
        )

    async def _lose(self, message: discord.Message, s: Session, word: str) -> None:
        gid, uid = message.guild.id, message.author.id
        st = self.stat(gid, uid)
        st["losses"] += 1
        self._dirty = True
        self._sessions.pop(s.channel_id, None)
        self._save(force=True)

        await _react(message, "💥")
        embed = create_embed(
            "💥 「ん」で終わりました",
            f"{message.author.mention} が **{word}** と答えたため終了です。",
            discord.Color.red(),
        )
        embed.add_field(name="続いた語数", value=f"**{s.chain}** 語", inline=True)
        embed.add_field(name="参加人数", value=f"**{len(s.participants)}** 人", inline=True)
        if s.chain:
            trail = " → ".join(w for _u, w in s.words[-8:])
            embed.add_field(name="最後の流れ", value=trail[:1000], inline=False)
        embed.set_footer(text="!sr start でもう一度")
        await message.channel.send(embed=embed)

    # ── コマンド ──────────────────────────────────────────────────
    @commands.group(name="sr", aliases=["shiritori", "しりとり"],
                    invoke_without_command=True,
                    brief="しりとりで遊ぶ（1語ごとにコイン）")
    async def sr(self, ctx: commands.Context) -> None:
        """しりとりの状態を表示します。開始は `!sr start`。"""
        cfg = self.g(ctx.guild.id)["settings"]
        s = self._sessions.get(ctx.channel.id)
        if s:
            body = (f"**進行中**　{s.chain} 語目\n"
                    f"直前の語: **{s.last_word}**\n"
                    f"次は **「{tail_kana(s.last_word)}」** から")
            color = discord.Color.green()
        else:
            body = "このチャンネルでは開催していません。`!sr start` で始められます。"
            color = discord.Color.blurple()

        embed = create_embed("🔤 しりとり", body, color)
        embed.add_field(
            name="報酬",
            value=(f"つながった1語につき **{cfg['reward']}コイン**\n"
                   f"1日 **{cfg['daily_cap']}回** まで"),
            inline=True,
        )
        embed.add_field(
            name="使い方",
            value="`!sr start` `!sr end` `!sr rank` `!sr rule`",
            inline=False,
        )
        embed.set_footer(text="ひらがな・カタカナのみ受け付けます")
        await ctx.send(embed=embed)

    @sr.command(name="start", aliases=["s", "開始"], brief="しりとりを開始")
    async def sr_start(self, ctx: commands.Context, *, first: str | None = None) -> None:
        """このチャンネルでしりとりを開始します。最初の語は指定もできます。"""
        if not self.g(ctx.guild.id)["settings"].get("enabled", True):
            await ctx.send(embed=create_embed(
                "🔴 無効です", "このサーバーではしりとりが無効になっています。",
                discord.Color.dark_gray()))
            return
        if ctx.channel.id in self._sessions:
            s = self._sessions[ctx.channel.id]
            await ctx.send(embed=create_embed(
                "⚠️ すでに進行中です",
                f"直前の語は **{s.last_word}**。次は **「{tail_kana(s.last_word)}」** から。",
                discord.Color.orange()))
            return

        if first:
            word = to_hira(first)
            if not is_word(word):
                await ctx.send(embed=create_embed(
                    "❌ 使えない語です",
                    f"最初の語は {MIN_LEN}〜{MAX_LEN} 文字の"
                    "ひらがな・カタカナで指定してください。",
                    discord.Color.red()))
                return
            if word.rstrip("ー").endswith("ん"):
                await ctx.send(embed=create_embed(
                    "❌ 「ん」で終わっています",
                    "最初の語は「ん」で終わらないものにしてください。",
                    discord.Color.red()))
                return
        else:
            word = random.choice(START_WORDS)

        self._sessions[ctx.channel.id] = Session(ctx.channel.id, ctx.author.id, word)
        cfg = self.g(ctx.guild.id)["settings"]
        embed = create_embed(
            "🔤 しりとり、はじめます",
            f"最初の語は **{word}**\n次は **「{tail_kana(word)}」** から始まる語をどうぞ。",
            discord.Color.green(),
        )
        embed.add_field(
            name="ルール",
            value=(f"・{MIN_LEN}〜{MAX_LEN}文字のひらがな／カタカナ\n"
                   "・「ん」で終わったら負け\n"
                   "・同じ語は使えません\n"
                   "・2人以上のときは連続で答えられません"),
            inline=False,
        )
        embed.add_field(
            name="報酬",
            value=(f"つながるごとに **{cfg['reward']}コイン**\n"
                   "※ 自分の直後に自分が答えた場合はもらえません"),
            inline=False,
        )
        embed.set_footer(text=f"{IDLE_END_SEC // 60} 分発言が無いと自動で終了します")
        await ctx.send(embed=embed)

    @sr.command(name="end", aliases=["stop", "終了"], brief="しりとりを終了")
    async def sr_end(self, ctx: commands.Context) -> None:
        """しりとりを終了します。開始した人か管理者が実行できます。"""
        s = self._sessions.get(ctx.channel.id)
        if not s:
            await ctx.send(embed=create_embed(
                "❓ 開催していません", "このチャンネルでは進行中のゲームがありません。",
                discord.Color.dark_gray()))
            return
        if ctx.author.id != s.starter_id and not ctx.author.guild_permissions.administrator:
            await ctx.send(embed=create_embed(
                "🔒 終了できません",
                "開始した人か管理者だけが終了できます。",
                discord.Color.red()))
            return
        self._sessions.pop(ctx.channel.id, None)
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "🔚 しりとりを終了しました",
            f"続いた語数: **{s.chain}**　参加 **{len(s.participants)}** 人",
            discord.Color.dark_gray()))

    @sr.command(name="rank", aliases=["top", "ランキング"], brief="しりとりの成績ランキング")
    async def sr_rank(self, ctx: commands.Context) -> None:
        """しりとりの通算成績を表示します。"""
        stats = self.g(ctx.guild.id)["stats"]
        rows = sorted(
            ((int(u), v) for u, v in stats.items() if v.get("words")),
            key=lambda kv: -kv[1].get("words", 0),
        )[:15]
        if not rows:
            await ctx.send(embed=create_embed(
                "🔤 しりとり成績", "まだ記録がありません。`!sr start` で遊んでみてください。",
                discord.Color.dark_gray()))
            return
        lines = [
            f"**{i}.** <@{uid}>　**{v['words']:,}** 語　"
            f"獲得 {v.get('earned', 0):,}コイン　最長 {v.get('best_chain', 0)}　"
            f"💥{v.get('losses', 0)}"
            for i, (uid, v) in enumerate(rows, 1)
        ]
        await ctx.send(embed=create_embed(
            "🔤 しりとり成績ランキング", "\n".join(lines), discord.Color.blurple()))

    @sr.command(name="rule", aliases=["rules", "ルール"], brief="しりとりのルール")
    async def sr_rule(self, ctx: commands.Context) -> None:
        """しりとりのルールと報酬の条件を説明します。"""
        cfg = self.g(ctx.guild.id)["settings"]
        embed = create_embed(
            "📖 しりとりのルール",
            "`!sr start` のあと、チャンネルにそのまま語を書くだけで参加できます。",
            discord.Color.blurple(),
        )
        embed.add_field(
            name="基本ルール",
            value=(f"・{MIN_LEN}〜{MAX_LEN}文字の**ひらがな・カタカナ**のみ\n"
                   "・前の語の最後の文字から始める\n"
                   "・**「ん」で終わったら負け**\n"
                   "・すでに出た語は使えません\n"
                   "・2人以上のときは連続で答えられません"),
            inline=False,
        )
        embed.add_field(
            name="文字の扱い",
            value=("・長音「ー」は直前の母音として扱います（コーヒー → 「い」）\n"
                   "・小さい「ゃゅょっ」は大きい文字として扱います\n"
                   "・濁点はどちらでも構いません（「が」→「か」でも「が」でもOK）"),
            inline=False,
        )
        embed.add_field(
            name="報酬",
            value=(f"つながった1語につき **{cfg['reward']}コイン**\n"
                   f"1日 **{cfg['daily_cap']}回** まで\n"
                   "**自分の直後に自分が答えた場合はもらえません。**\n"
                   "1人でコインを稼げてしまうためです。"),
            inline=False,
        )
        embed.add_field(
            name="判定しないこと",
            value=("Akril は辞書を持っていないため、実在する語かどうかは判定しません。\n"
                   "漢字は読みが分からないので受け付けません。"),
            inline=False,
        )
        await ctx.send(embed=embed)

    @sr.command(name="reward", brief="1語あたりの報酬を設定")
    @commands.has_permissions(administrator=True)
    async def sr_reward(self, ctx: commands.Context, amount: int) -> None:
        """しりとり1語あたりの報酬コインを設定します（0で報酬なし）。"""
        if not (0 <= amount <= 10000):
            await ctx.send(embed=create_embed(
                "❌ 範囲エラー", "0〜10,000 で指定してください。", discord.Color.red()))
            return
        self.g(ctx.guild.id)["settings"]["reward"] = amount
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "⚙️ 報酬を変更しました",
            f"つながった1語につき **{amount:,}コイン** になりました。",
            discord.Color.green()))

    @sr.command(name="cap", brief="1日の報酬回数の上限を設定")
    @commands.has_permissions(administrator=True)
    async def sr_cap(self, ctx: commands.Context, count: int) -> None:
        """1人あたり1日に報酬をもらえる回数の上限を設定します。"""
        if not (0 <= count <= 1000):
            await ctx.send(embed=create_embed(
                "❌ 範囲エラー", "0〜1,000 で指定してください。", discord.Color.red()))
            return
        self.g(ctx.guild.id)["settings"]["daily_cap"] = count
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "⚙️ 上限を変更しました",
            f"1日 **{count} 回** まで報酬が出ます。",
            discord.Color.green()))

    @sr.command(name="off", brief="しりとりを無効化")
    @commands.has_permissions(administrator=True)
    async def sr_off(self, ctx: commands.Context) -> None:
        """このサーバーでしりとりを使えなくします。"""
        self.g(ctx.guild.id)["settings"]["enabled"] = False
        for cid in [c.id for c in ctx.guild.channels if c.id in self._sessions]:
            self._sessions.pop(cid, None)
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "🔴 無効にしました", "`!sr on` で戻せます。", discord.Color.dark_gray()))

    @sr.command(name="on", brief="しりとりを有効化")
    @commands.has_permissions(administrator=True)
    async def sr_on(self, ctx: commands.Context) -> None:
        """このサーバーでしりとりを使えるようにします。"""
        self.g(ctx.guild.id)["settings"]["enabled"] = True
        self._save(force=True)
        await ctx.send(embed=create_embed(
            "🟢 有効にしました", "`!sr start` で遊べます。", discord.Color.green()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Shiritori(bot))
    print("[Feature] しりとり(!sr) を読み込みました")
