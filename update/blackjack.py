from __future__ import annotations

import asyncio
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
import discord
from discord.ext import commands, tasks
from utils import create_embed, read_json_or_bak, write_json_atomic, owner_ids as _owner_ids
from update.economy import eco_get, eco_add, eco_remove, eco_has

class PVPGame:
    """PVP用: 同一デッキから両プレイヤーとディーラーにカードを配る"""
    def __init__(self, bet: int) -> None:
        self.bet          = bet
        self.deck         = _new_deck()
        self.p1_hand:     list = [self.deck.pop(), self.deck.pop()]
        self.p2_hand:     list = [self.deck.pop(), self.deck.pop()]
        self.dealer_hand: list = [self.deck.pop(), self.deck.pop()]
        self.p1_doubled   = False
        self.p2_doubled   = False

    def dealer_play(self) -> None:
        while _hand_value(self.dealer_hand) < 17:
            self.dealer_hand.append(self.deck.pop())

    def player_result(self, hand: list, doubled: bool) -> tuple[str, int]:
        """(結果, 払い出し額) を返す。ベット額は事前に残高から引かれている前提。"""
        pv  = _hand_value(hand)
        dv  = _hand_value(self.dealer_hand)
        bet = self.bet * 2 if doubled else self.bet

        if pv > 21:                                    return "bust",      0
        if _is_blackjack(hand):
            if _is_blackjack(self.dealer_hand):        return "push",      bet
            return "blackjack",                                bet + int(bet * 1.5)
        if dv > 21:                                    return "win",       bet * 2
        if pv > dv:                                    return "win",       bet * 2
        if pv < dv:                                    return "loss",      0
        return "push",                                         bet

    def pvp_winner(self, r1: str, r2: str) -> str:
        score = {"blackjack": 4, "win": 3, "push": 2, "loss": 1, "bust": 0}
        s1, s2 = score[r1], score[r2]
        if s1 != s2:
            return "p1" if s1 > s2 else "p2"
        # スコアで比較（バーストは0扱い）
        v1 = _hand_value(self.p1_hand) if _hand_value(self.p1_hand) <= 21 else 0
        v2 = _hand_value(self.p2_hand) if _hand_value(self.p2_hand) <= 21 else 0
        if v1 != v2:
            return "p1" if v1 > v2 else "p2"
        return "draw"


class PVPState:
    def __init__(self, guild_id: int) -> None:
        self.guild_id    = guild_id
        self.phase       = "setup"   # setup / playing / ended
        self.dealer_id:  int | None = None   # None = P1 がホスト
        self.p1_id:      int | None = None
        self.p2_id:      int | None = None
        self.bet         = 100
        # Discord オブジェクト（作成後に設定）
        self.p1_role:    discord.Role | None = None
        self.p2_role:    discord.Role | None = None
        self.spec_role:  discord.Role | None = None
        self.p1_channel: discord.TextChannel | None = None
        self.p2_channel: discord.TextChannel | None = None
        # ゲーム
        self.game:       PVPGame | None = None
        self.p1_done     = False
        self.p2_done     = False
        self.end_task:   asyncio.Task | None = None
        self.touched_at  = time.time()   # 放置検出用

    def touch(self) -> None:
        self.touched_at = time.time()

    def is_dealer_or_host(self, user_id: int) -> bool:
        if self.dealer_id and user_id == self.dealer_id:
            return True
        if not self.dealer_id and user_id == self.p1_id:
            return True
        return False


class PVPPlayerView(discord.ui.View):
    """PVP用: プレイヤー専用の Hit / Stand / Double ボタン"""
    def __init__(self, state: PVPState, player: int, cog: "BlackJack") -> None:
        super().__init__(timeout=300)
        self.state    = state
        self.player   = player   # 1 or 2
        self.cog      = cog

    @property
    def _hand(self) -> list:
        return self.state.game.p1_hand if self.player == 1 else self.state.game.p2_hand

    @property
    def _pid(self) -> int:
        return self.state.p1_id if self.player == 1 else self.state.p2_id

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self._pid:
            await i.response.send_message("このボタンはあなたのものではありません。", ephemeral=True)
            return False
        if self.state.phase != "playing":
            await i.response.send_message("ゲームが進行中ではありません。", ephemeral=True)
            return False
        return True

    def _disable_all(self) -> None:
        for c in self.children:
            c.disabled = True

    @discord.ui.button(label="Hit 🂠", style=discord.ButtonStyle.primary)
    async def hit_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()   # 即時応答
        self._hand.append(self.state.game.deck.pop())
        for c in self.children:
            if getattr(c, "label", "") == "Double Down":
                c.disabled = True
        pv = _hand_value(self._hand)
        if pv > 21:
            await self.cog.pvp_player_done(i, self.state, self.player, self, forced=True)
        else:
            embed = self.cog._pvp_hand_embed(self.state, self.player, i.user)
            await i.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Stand", style=discord.ButtonStyle.secondary, emoji="✋")
    async def stand_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()   # 即時応答
        await self.cog.pvp_player_done(i, self.state, self.player, self)

    @discord.ui.button(label="Double Down", style=discord.ButtonStyle.success, emoji="⚡")
    async def dbl_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()   # 即時応答
        data  = await _aload()
        gdata = _guild(data, self.state.guild_id)
        udata = _user(gdata, self._pid, gdata["settings"]["start_balance"])
        if not eco_has(self.state.guild_id, self._pid, self.state.bet):
            await i.followup.send("コインが足りないためダブルダウンできません。", ephemeral=True)
            return
        eco_remove(self.state.guild_id, self._pid, self.state.bet)
        await _asave(data)
        if self.player == 1:
            self.state.game.p1_doubled = True
        else:
            self.state.game.p2_doubled = True
        self._hand.append(self.state.game.deck.pop())
        await self.cog.pvp_player_done(i, self.state, self.player, self, forced=False)

    async def on_timeout(self) -> None:
        # タイムアウト時は自動スタンド
        if self.state.phase == "playing":
            if self.player == 1 and not self.state.p1_done:
                self.state.p1_done = True
            elif self.player == 2 and not self.state.p2_done:
                self.state.p2_done = True
            self._disable_all()
            if self.state.p1_done and self.state.p2_done:
                asyncio.ensure_future(self.cog.pvp_resolve(self.state))

    # ══════════════════════════════════════════════════════════════
    # PVP ヘルパーメソッド
    # ══════════════════════════════════════════════════════════════


"""
Akril — ブラックジャック

コマンド（!bj が基礎）:
  !bj                    — ヘルプ
  !bj bet <額>           — ゲーム開始
  !bj balance            — 所持コイン確認
  !bj bonus              — デイリーボーナス
  !bj stats [@user]      — 個人統計
  !bj top                — 所持金ランキング
  管理者のみ:
  !bj log [ページ]        — 直近アクティビティログ
  !bj give @user <額>    — コイン付与
  !bj take @user <額>    — コイン没収
  !bj reset [@user]      — データリセット
  !bj set <項目> <値>    — サーバー設定
"""




BJ_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blackjack_data.json")
JST     = timezone(timedelta(hours=9))

DEFAULT_SETTINGS = {
    "daily_bonus":   100,
    "min_bet":       10,
    "max_bet":       1000,
    "start_balance": 1000,
}
LOG_MAX  = 100   # アクティビティログ最大件数
LOG_PAGE = 10    # ログ1ページの件数


# ══════════════════════════════════════════════════════════════════
# カードシステム
# ══════════════════════════════════════════════════════════════════
SUITS = ["♠", "♥", "♦", "♣"]
RANKS = ["A","2","3","4","5","6","7","8","9","10","J","Q","K"]

def _new_deck() -> list[tuple[str,str]]:
    deck = [(s,r) for s in SUITS for r in RANKS]
    random.shuffle(deck)
    return deck

def _hand_value(hand: list[tuple[str,str]]) -> int:
    total, aces = 0, 0
    for _, r in hand:
        if r == "A":      aces += 1; total += 11
        elif r in ("J","Q","K"): total += 10
        else:              total += int(r)
    while total > 21 and aces:
        total -= 10; aces -= 1
    return total

def _hand_str(hand: list[tuple[str,str]], hide_first: bool = False) -> str:
    if hide_first:
        parts = ["`🂠`"] + [f"`{r}{s}`" for s,r in hand[1:]]
    else:
        parts = [f"`{r}{s}`" for s,r in hand]
    return "  ".join(parts)

def _is_blackjack(hand: list[tuple[str,str]]) -> bool:
    return len(hand) == 2 and _hand_value(hand) == 21


# ══════════════════════════════════════════════════════════════════
# データ読み書き
# ══════════════════════════════════════════════════════════════════
def _load() -> dict:
    return read_json_or_bak(BJ_PATH, {})

def _save(data: dict) -> None:
    write_json_atomic(BJ_PATH, data, indent=2)

def _guild(data: dict, gid: int) -> dict:
    g = str(gid)
    data.setdefault(g, {"settings": dict(DEFAULT_SETTINGS), "users": {}, "activity_log": []})
    data[g].setdefault("settings",     dict(DEFAULT_SETTINGS))
    data[g].setdefault("users",        {})
    data[g].setdefault("activity_log", [])
    return data[g]

def _user(gdata: dict, uid: int, *args) -> dict:
    """BJ統計のみ管理。残高は economy.py で一元管理する。"""
    u = str(uid)
    gdata["users"].setdefault(u, {
        "wins":          0,
        "losses":        0,
        "pushes":        0,
        "blackjacks":    0,
        "win_streak":    0,
        "current_streak":0,
        "biggest_win":   0,
        "total_wagered": 0,
        "total_won":     0,
    })
    return gdata["users"][u]

async def _aload() -> dict:
    """asyncio.to_thread で JSON をノンブロッキング読み込み"""
    return await asyncio.to_thread(_load)

async def _asave(data: dict) -> None:
    """asyncio.to_thread で JSON をノンブロッキング書き込み"""
    await asyncio.to_thread(_save, data)


def _log(gdata: dict, user: discord.Member, action: str, detail: str, balance_after: int) -> None:
    ts = datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")
    gdata["activity_log"].append({
        "ts":           ts,
        "user_id":      str(user.id),
        "user_name":    user.display_name,
        "action":       action,
        "detail":       detail,
        "balance_after":balance_after,
    })
    # 最大件数を超えたら古いものを削除
    if len(gdata["activity_log"]) > LOG_MAX:
        gdata["activity_log"] = gdata["activity_log"][-LOG_MAX:]

def _now_jst() -> str:
    return datetime.now(JST).strftime("%Y/%m/%d %H:%M:%S")


# ══════════════════════════════════════════════════════════════════
# ゲーム状態
# ══════════════════════════════════════════════════════════════════
class BJGame:
    def __init__(self, guild_id: int, user_id: int, bet: int) -> None:
        self.guild_id = guild_id
        self.user_id  = user_id
        self.bet      = bet
        self.deck     = _new_deck()
        self.player   = [self.deck.pop(), self.deck.pop()]
        self.dealer   = [self.deck.pop(), self.deck.pop()]
        self.doubled  = False
        self.done     = False

    def deal(self) -> tuple[str,str]:
        return self.deck.pop()

    def dealer_play(self) -> None:
        while _hand_value(self.dealer) < 17:
            self.dealer.append(self.deal())

    def result(self) -> str:
        pv = _hand_value(self.player)
        dv = _hand_value(self.dealer)
        if pv > 21:                            return "bust"
        if _is_blackjack(self.player):
            if _is_blackjack(self.dealer):     return "push"
            return "blackjack"
        if dv > 21:                            return "win"
        if pv > dv:                            return "win"
        if pv < dv:                            return "loss"
        return "push"

    def payout(self, res: str) -> int:
        """
        ゲーム開始時にベット額はすでに残高から引かれているため、
        返すコイン数（ベット返却を含む）を返す。
          勝利:       ベット × 2（返却 + 同額）
          BJ:         ベット + ベット × 1.5
          引き分け:   ベット（返却のみ）
          敗北/バースト: 0（没収 = 変化なし）
        """
        bet = self.bet
        if res == "blackjack": return bet + int(bet * 1.5)
        if res == "win":       return bet * 2
        if res == "push":      return bet
        return 0   # 敗北・バースト: ベット没収（変化なし）


# ══════════════════════════════════════════════════════════════════
# ゲーム中の Discord ボタン View
# ══════════════════════════════════════════════════════════════════
class BJView(discord.ui.View):
    def __init__(self, game: BJGame, cog: "BlackJack") -> None:
        super().__init__(timeout=120)
        self.game = game
        self.cog  = cog
        self.dbl_btn.disabled = False

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.game.user_id:
            await i.response.send_message("このゲームはあなたのものではありません。", ephemeral=True)
            return False
        if self.game.done:
            await i.response.send_message("このゲームはすでに終了しています。", ephemeral=True)
            return False
        return True

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.game.user_id:
            await i.response.send_message("これはあなたのゲームではありません。", ephemeral=True)
            return False
        return True

    # ── Hit ──────────────────────────────────────────────────────
    @discord.ui.button(label="Hit 🂠", style=discord.ButtonStyle.primary)
    async def hit_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()          # 即時応答で ... を防ぐ
        self.game.player.append(self.game.deal())
        self.dbl_btn.disabled = True
        pv = _hand_value(self.game.player)
        if pv >= 21:
            await self.cog.resolve(i, self.game, self)
        else:
            embed = self.cog.make_game_embed(self.game, i.user)
            await i.edit_original_response(embed=embed, view=self)

    # ── Stand ─────────────────────────────────────────────────────
    @discord.ui.button(label="Stand", style=discord.ButtonStyle.secondary, emoji="✋")
    async def stand_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()   # 即時応答
        self.game.dealer_play()
        await self.cog.resolve(i, self.game, self)

    # ── Double Down ───────────────────────────────────────────────
    @discord.ui.button(label="Double Down", style=discord.ButtonStyle.success, emoji="⚡")
    async def dbl_btn(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()   # 即時応答
        data   = await _aload()
        gdata  = _guild(data, self.game.guild_id)
        udata  = _user(gdata, self.game.user_id, gdata["settings"]["start_balance"])
        if not eco_has(self.game.guild_id, self.game.user_id, self.game.bet):
            await i.followup.send("コインが足りないためダブルダウンできません。", ephemeral=True)
            return
        eco_remove(self.game.guild_id, self.game.user_id, self.game.bet)
        await _asave(data)
        self.game.bet     *= 2
        self.game.doubled  = True
        self.game.player.append(self.game.deal())
        self.game.dealer_play()
        await self.cog.resolve(i, self.game, self)

    async def on_timeout(self) -> None:
        for c in self.children: c.disabled = True
        self.game.done = True
        self.cog._games.pop((self.game.guild_id, self.game.user_id), None)


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class BlackJack(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot    = bot
        self._games: dict[tuple[int,int], BJGame] = {}
        self._pvp:  dict[int, PVPState] = {}   # guild_id → PVPState
        self.pvp_reaper.start()

    def cog_unload(self) -> None:
        self.pvp_reaper.cancel()

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ══════════════════════════════════════════════════════════════
    # PVP の後始末
    #
    # !bj pvp setup は**メンバー権限**でロール3つとチャンネル2つを作る。
    # セッションは self._pvp（メモリ）にしか無いので、
    #   ・Bot を再起動した
    #   ・誰も !bj pvp end を実行せず放置した
    # のどちらでも、作られたチャンネルとロールが**永久に残る**。
    # 残ったまま再起動すると次のセットアップが通り、また5つ増える。
    # 起動時の掃除と放置タイムアウトの両方を入れて、溜まらないようにする。
    # ══════════════════════════════════════════════════════════════
    PVP_IDLE_SEC = 1800          # 30分触られなければ撤収
    PVP_ROLE_NAMES = ("🃏 BJ-Player1", "🃏 BJ-Player2", "👁️ BJ-Spectator")
    PVP_CH_NAMES   = ("🎰｜bj-player1", "🎰｜bj-player2")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self._sweep_orphans()

    async def _sweep_orphans(self) -> None:
        """前回の稼働で残ったPVP用のチャンネル・ロールを片付ける。"""
        removed = 0
        for guild in list(self.bot.guilds):
            if guild.id in self._pvp:
                continue      # 進行中のセッションは触らない
            for role in list(guild.roles):
                if role.name in self.PVP_ROLE_NAMES and not role.managed:
                    try:
                        await role.delete(reason="Akril: 前回のPVP BJ の残骸を削除")
                        removed += 1
                    except (discord.Forbidden, discord.HTTPException):
                        pass
            for ch in list(guild.text_channels):
                if ch.name in self.PVP_CH_NAMES:
                    try:
                        await ch.delete(reason="Akril: 前回のPVP BJ の残骸を削除")
                        removed += 1
                    except (discord.Forbidden, discord.HTTPException):
                        pass
        if removed:
            print(f"[BlackJack] 残っていたPVP用のロール・チャンネル {removed} 件を削除しました")

    @tasks.loop(minutes=5)
    async def pvp_reaper(self) -> None:
        """放置されたPVPセッションを閉じる。"""
        now = time.time()
        for gid, state in list(self._pvp.items()):
            if now - getattr(state, "touched_at", now) < self.PVP_IDLE_SEC:
                continue
            ch = state.p1_channel or state.p2_channel
            if isinstance(ch, discord.TextChannel):
                try:
                    await ch.send(embed=self._e(
                        "🕛 PVP を終了しました",
                        f"{self.PVP_IDLE_SEC // 60} 分操作が無かったため片付けます。",
                        discord.Color.dark_gray()))
                except discord.HTTPException:
                    pass
            await self.pvp_cleanup(state, delay=5)

    @pvp_reaper.before_loop
    async def _pvp_before(self) -> None:
        await self.bot.wait_until_ready()

    # ── ゲーム中のEmbed ────────────────────────────────────────────
    def make_game_embed(
        self, game: BJGame, user: discord.Member,
        hide_dealer: bool = True,
    ) -> discord.Embed:
        pv = _hand_value(game.player)
        embed = discord.Embed(title="🃏 ブラックジャック", color=discord.Color.gold())
        embed.add_field(
            name=f"👤 {user.display_name}",
            value=f"{_hand_str(game.player)}\n合計: **{pv}**",
            inline=False,
        )
        dv_str = "?" if hide_dealer else str(_hand_value(game.dealer))
        embed.add_field(
            name="🤖 ディーラー",
            value=f"{_hand_str(game.dealer, hide_first=hide_dealer)}\n合計: **{dv_str}**",
            inline=False,
        )
        embed.add_field(name="💰 ベット", value=f"**{game.bet}コイン**", inline=True)
        if game.doubled:
            embed.add_field(name="⚡", value="ダブルダウン中", inline=True)
        embed.set_footer(text="Hit / Stand / Double Down を選んでください")
        return embed

    # ── ゲーム解決 ─────────────────────────────────────────────────
    async def resolve(
        self, i: discord.Interaction, game: BJGame, view: BJView
    ) -> None:
        game.dealer_play() if not game.doubled else None
        game.done = True
        self._games.pop((game.guild_id, game.user_id), None)

        res     = game.result()
        payout  = game.payout(res)

        # データ更新
        data   = _load()
        gdata  = _guild(data, game.guild_id)
        udata  = _user(gdata, game.user_id, gdata["settings"]["start_balance"])

        net = payout - game.bet
        # eco でコインを更新（payout=0なら何もしない）
        if payout > 0:
            eco_add(game.guild_id, i.user.id, payout)
        udata["total_wagered"] += game.bet
        udata["total_won"]     += payout
        if res in ("win","blackjack"):
            udata["wins"]            += 1
            udata["current_streak"]   = max(0, udata["current_streak"]) + 1
            udata["win_streak"]       = max(udata["win_streak"], udata["current_streak"])
            udata["biggest_win"]      = max(udata["biggest_win"], payout)
            if res == "blackjack":
                udata["blackjacks"] += 1
        elif res == "loss" or res == "bust":
            udata["losses"]        += 1
            udata["current_streak"] = min(0, udata["current_streak"]) - 1
        elif res == "push":
            udata["pushes"] += 1

        # ログ
        action_jp = {"win":"勝利","blackjack":"ブラックジャック！","loss":"敗北",
                     "bust":"バースト","push":"引き分け"}[res]
        net_str = (f"+{net}" if net > 0 else (f"{net}" if net < 0 else "±0"))
        _log(gdata, i.user,
             f"{action_jp}",
             f"ベット: {game.bet}コイン  {net_str}コイン",
             eco_get(game.guild_id, i.user.id))
        await _asave(data)

        # ── 実績トリガー ──────────────────────────────────────────
        try:
            from update.achievement import trigger as _ach
            if res == "blackjack":
                await _ach(self.bot, game.guild_id, i.user.id, "blackjack_bj")
            if res in ("win", "blackjack"):
                await _ach(self.bot, game.guild_id, i.user.id, "blackjack_win")
            if res == "bust":
                await _ach(self.bot, game.guild_id, i.user.id, "blackjack_bust")
            # eco_balance チェック
            from update.economy import eco_get as _eget
            await _ach(self.bot, game.guild_id, i.user.id, "eco_balance",
                       {"balance": _eget(game.guild_id, i.user.id)})
        except Exception:
            pass

        # 結果Embed
        color = {
            "win":       discord.Color.green(),
            "blackjack": discord.Color.gold(),
            "loss":      discord.Color.red(),
            "bust":      discord.Color.dark_red(),
            "push":      discord.Color.blurple(),
        }[res]
        title = {
            "win":       "✅ 勝利！",
            "blackjack": "🎉 ブラックジャック！",
            "loss":      "❌ 敗北…",
            "bust":      "💥 バースト！",
            "push":      "🤝 引き分け",
        }[res]
        pv = _hand_value(game.player)
        dv = _hand_value(game.dealer)
        embed = discord.Embed(title=f"🃏 {title}", color=color)
        embed.add_field(
            name=f"👤 {i.user.display_name}",
            value=f"{_hand_str(game.player)}\n合計: **{pv}**",
            inline=True,
        )
        embed.add_field(
            name="🤖 ディーラー",
            value=f"{_hand_str(game.dealer)}\n合計: **{dv}**",
            inline=True,
        )
        embed.add_field(name="\u200b", value="\u200b", inline=False)
        sign    = "+" if net >= 0 else ""
        new_bal = eco_get(game.guild_id, i.user.id)
        embed.add_field(name="💰 損益",    value=f"**{sign}{net:,}コイン**",   inline=True)
        embed.add_field(name="💳 残高",    value=f"**{new_bal:,}コイン**",     inline=True)
        if game.doubled:
            embed.add_field(name="⚡ ダブルダウン", value="適用済み", inline=True)
        embed.set_footer(text=_now_jst() + " JST  |  Akril ブラックジャック")

        for c in view.children: c.disabled = True
        await i.edit_original_response(embed=embed, view=view)

    # ══════════════════════════════════════════════════════════════
    # コマンド群
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="bj", invoke_without_command=True)
    async def bj(self, ctx: commands.Context) -> None:
        """!bj 単体でヘルプを表示"""
        embed = discord.Embed(
            title="🃏 ブラックジャック — ヘルプ",
            description=(
                "ディーラーと対戦してコインを稼ごう！\n"
                "ブラックジャックは配られた2枚の合計が21の場合で、1.5倍払い。"
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="👥 全員使用可能",
            value=(
                "`!bj bet <額>` — ゲーム開始\n"
                "`!bj balance` — 所持コイン確認\n"
                "`!bj bonus` — デイリーボーナス受け取り\n"
                "`!bj stats [@user]` — 個人統計\n"
                "`!bj top` — 所持金ランキング"
            ),
            inline=False,
        )
        embed.add_field(
            name="🛡️ 管理者のみ",
            value=(
                "`!bj log [ページ]` — 直近アクティビティログ\n"
                "`!bj give @user <額>` — コイン付与\n"
                "`!bj take @user <額>` — コイン没収\n"
                "`!bj reset [@user]` — データリセット\n"
                "`!bj set <項目> <値>` — サーバー設定\n"
                "　項目: `bonus` / `min` / `max` / `start`"
            ),
            inline=False,
        )
        embed.add_field(
            name="🃏 ルール",
            value=(
                "・21に近い方が勝ち\n"
                "・ブラックジャック（2枚で21）→ 1.5倍\n"
                "・ダブルダウン（⚡）→ ベット2倍・1枚のみ追加\n"
                "・ディーラーは17以上でスタンド"
            ),
            inline=False,
        )

        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        s      = gdata["settings"]
        embed.add_field(
            name="⚙️ このサーバーの設定",
            value=(
                f"デイリーボーナス: **{s['daily_bonus']}コイン**\n"
                f"ベット範囲: **{s['min_bet']}〜{s['max_bet']}コイン**\n"
                f"初期残高: **{s['start_balance']}コイン**"
            ),
            inline=False,
        )
        embed.set_footer(text="Akril ブラックジャック")
        await ctx.send(embed=embed)

    # ── bet ───────────────────────────────────────────────────────
    @bj.command(name="bet")
    async def bj_bet(self, ctx: commands.Context, amount: int) -> None:
        """ゲームを開始する"""
        key  = (ctx.guild.id, ctx.author.id)
        if key in self._games:
            await ctx.send(embed=self._e("⚠️ ゲーム中",
                "すでにゲームが進行中です。先にそのゲームを終わらせてください。",
                discord.Color.orange()))
            return

        data   = await _aload()
        gdata  = _guild(data, ctx.guild.id)
        s      = gdata["settings"]
        udata  = _user(gdata, ctx.author.id)

        if amount < s["min_bet"] or amount > s["max_bet"]:
            await ctx.send(embed=self._e("❌ ベット額エラー",
                f"**{s['min_bet']}〜{s['max_bet']}コイン** の範囲で指定してください。",
                discord.Color.red()))
            return
        if not eco_has(ctx.guild.id, ctx.author.id, amount):
            bal = eco_get(ctx.guild.id, ctx.author.id)
            await ctx.send(embed=self._e("❌ コイン不足",
                f"所持コインが足りません。\n現在の残高: **{bal:,}コイン**",
                discord.Color.red()))
            return

        # ベット額を eco から引く
        eco_remove(ctx.guild.id, ctx.author.id, amount)

        game = BJGame(ctx.guild.id, ctx.author.id, amount)
        self._games[key] = game

        # ブラックジャックの即時判定
        if _is_blackjack(game.player):
            game.dealer_play()
            res    = game.result()
            payout = game.payout(res)
            udata  = _user(gdata, ctx.author.id, s["start_balance"])
            if payout > 0:
                eco_add(ctx.guild.id, ctx.author.id, payout)
            udata["total_wagered"] += amount
            udata["total_won"] += payout
            udata["wins"] += 1; udata["blackjacks"] += 1
            udata["win_streak"]     = max(udata["win_streak"], udata.get("current_streak",0)+1)
            udata["current_streak"] = udata.get("current_streak",0)+1
            udata["biggest_win"]    = max(udata["biggest_win"], payout)
            bj_net = payout - amount
            _log(gdata, ctx.author, "ブラックジャック！",
                 f"ベット: {amount}コイン  +{bj_net}コイン", eco_get(ctx.guild.id, ctx.author.id))
            _save(data)
            self._games.pop(key, None)
            embed = discord.Embed(title="🎉 ブラックジャック！", color=discord.Color.gold())
            embed.add_field(name=f"👤 {ctx.author.display_name}",
                value=f"{_hand_str(game.player)}\n合計: **21**", inline=True)
            embed.add_field(name="🤖 ディーラー",
                value=f"{_hand_str(game.dealer)}\n合計: **{_hand_value(game.dealer)}**", inline=True)
            embed.add_field(name="💰 獲得", value=f"**+{bj_net:,}コイン**", inline=True)
            embed.add_field(name="💳 残高", value=f"**{eco_get(ctx.guild.id, ctx.author.id):,}コイン**", inline=True)
            embed.set_footer(text=_now_jst() + " JST  |  Akril ブラックジャック")
            await ctx.send(embed=embed)
            return

        view  = BJView(game, self)
        embed = self.make_game_embed(game, ctx.author)
        await ctx.send(embed=embed, view=view)

    # ── balance ───────────────────────────────────────────────────
    @bj.command(name="balance", aliases=["bal"])
    async def bj_balance(self, ctx: commands.Context) -> None:
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        udata = _user(gdata, ctx.author.id)
        bal   = eco_get(ctx.guild.id, ctx.author.id)
        total = udata["wins"] + udata["losses"] + udata["pushes"]
        wr    = round(udata["wins"]/total*100, 1) if total else 0
        embed = discord.Embed(title="💳 所持コイン（共通通貨）", color=discord.Color.gold())
        embed.add_field(name=ctx.author.display_name,
            value=f"**{bal:,}コイン**", inline=True)
        embed.add_field(name="勝率",
            value=f"**{wr}%** ({udata['wins']}W/{udata['losses']}L/{udata['pushes']}D)",
            inline=True)
        embed.set_thumbnail(url=ctx.author.display_avatar.url)
        await ctx.send(embed=embed)

    # ── bonus ─────────────────────────────────────────────────────
    @bj.command(name="bonus")
    async def bj_bonus(self, ctx: commands.Context) -> None:
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        s      = gdata["settings"]
        udata  = _user(gdata, ctx.author.id, s["start_balance"])
        today  = datetime.now(JST).strftime("%Y-%m-%d")

        if udata["last_bonus"] == today:
            await ctx.send(embed=self._e("⏰ 受取済み",
                "今日のデイリーボーナスはすでに受け取り済みです。\n明日また来てください！",
                discord.Color.orange()))
            return

        bonus            = s["daily_bonus"]
        bonus = s["daily_bonus"]
        eco_add(ctx.guild.id, ctx.author.id, bonus)
        _save(data)
        embed = discord.Embed(
            title="🎁 デイリーボーナス受け取り！",
            description=f"**+{bonus:,}コイン** 獲得！\n残高: **{eco_get(ctx.guild.id, ctx.author.id):,}コイン**",
            color=discord.Color.green(),
        )
        embed.set_footer(text="明日また受け取れます  |  Akril ブラックジャック")
        await ctx.send(embed=embed)

    # ── stats ─────────────────────────────────────────────────────
    @bj.command(name="stats")
    async def bj_stats(self, ctx: commands.Context, member: discord.Member = None) -> None:
        target = member or ctx.author
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        udata  = _user(gdata, target.id, gdata["settings"]["start_balance"])
        total  = udata["wins"] + udata["losses"] + udata["pushes"]
        wr     = round(udata["wins"]/total*100, 1) if total else 0
        profit = udata["total_won"] - udata["total_wagered"]

        embed = discord.Embed(
            title=f"📊 {target.display_name} の統計",
            color=discord.Color.gold(),
        )
        embed.add_field(name="💳 所持コイン", value=f"**{eco_get(ctx.guild.id, target.id):,}コイン**", inline=True)
        embed.add_field(name="🏆 勝率",
            value=f"**{wr}%** ({total}戦)", inline=True)
        embed.add_field(name="\u200b", value="\u200b", inline=False)
        embed.add_field(name="✅ 勝利", value=f"**{udata['wins']}回**", inline=True)
        embed.add_field(name="❌ 敗北", value=f"**{udata['losses']}回**", inline=True)
        embed.add_field(name="🤝 引き分け", value=f"**{udata['pushes']}回**", inline=True)
        embed.add_field(name="🎉 BJ達成", value=f"**{udata['blackjacks']}回**", inline=True)
        embed.add_field(name="🔥 最大連勝", value=f"**{udata['win_streak']}連勝**", inline=True)
        embed.add_field(name="💰 最大獲得", value=f"**{udata['biggest_win']}コイン**", inline=True)
        sign = "+" if profit >= 0 else ""
        embed.add_field(name="📈 累計損益",
            value=f"**{sign}{profit}コイン**\n(ベット計: {udata['total_wagered']})",
            inline=False)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text=_now_jst() + " JST  |  Akril ブラックジャック")
        await ctx.send(embed=embed)

    # ── top ───────────────────────────────────────────────────────
    @bj.command(name="top")
    async def bj_top(self, ctx: commands.Context) -> None:
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        users  = gdata["users"]
        if not users:
            await ctx.send(embed=self._e("📭 データなし",
                "まだ誰もプレイしていません。`!bj bet` でゲームを始めましょう！",
                discord.Color.dark_gray()))
            return

        ranked = sorted(users.items(), key=lambda x: -x[1]["balance"])[:10]
        medals = ["🥇","🥈","🥉"] + [f"**{i}.**" for i in range(4, 11)]
        lines  = []
        for i, (uid, ud) in enumerate(ranked):
            m = ctx.guild.get_member(int(uid))
            name = m.display_name if m else f"ID:{uid}"
            lines.append(f"{medals[i]} {name}  —  **{ud['balance']}コイン**")

        embed = discord.Embed(
            title="🏆 所持コインランキング",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"全{len(users)}人  |  Akril ブラックジャック")
        await ctx.send(embed=embed)

    # ── log（管理者）─────────────────────────────────────────────
    @bj.command(name="log")
    @commands.has_permissions(administrator=True)
    async def bj_log(self, ctx: commands.Context, page: int = 1) -> None:
        """直近のアクティビティログを表示する（管理者のみ）"""
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        logs   = list(reversed(gdata["activity_log"]))  # 新しい順

        if not logs:
            await ctx.send(embed=self._e("📭 ログなし",
                "まだアクティビティがありません。", discord.Color.dark_gray()))
            return

        total_pages = max(1, -(-len(logs) // LOG_PAGE))
        page        = max(1, min(page, total_pages))
        start       = (page - 1) * LOG_PAGE
        chunk       = logs[start:start + LOG_PAGE]

        action_icon = {
            "勝利":"✅","ブラックジャック！":"🎉","敗北":"❌","バースト":"💥",
            "引き分け":"🤝","デイリーボーナス":"🎁","コイン付与":"🪙",
            "コイン没収":"🔻","リセット":"🔄",
        }
        lines = []
        for e in chunk:
            icon = action_icon.get(e["action"], "▪️")
            lines.append(
                f"{icon} `{e['ts']}` **{e['user_name']}** — {e['action']}\n"
                f"　{e['detail']}  残高: {e['balance_after']}コイン"
            )

        embed = discord.Embed(
            title=f"📋 アクティビティログ（直近{len(logs)}件）",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"ページ {page}/{total_pages}  |  管理者のみ閲覧可  |  Akril BJ")
        await ctx.send(embed=embed)

    # ── give（管理者）────────────────────────────────────────────
    @bj.command(name="give")
    @commands.has_permissions(administrator=True)
    async def bj_give(self, ctx: commands.Context, member: discord.Member, amount: int) -> None:
        if amount <= 0:
            await ctx.send(embed=self._e("❌ 無効", "1以上の金額を指定してください。", discord.Color.red()))
            return
        new_bal = eco_add(ctx.guild.id, member.id, amount)
        await ctx.send(embed=self._e("✅ コイン付与",
            f"{member.mention} に **{amount:,}コイン** を付与しました。\n残高: **{new_bal:,}コイン**",
            discord.Color.green()))
    # ── take（管理者）────────────────────────────────────────────
        ok, new_bal = eco_remove(ctx.guild.id, member.id, amount)
        if not ok:
            cur = eco_get(ctx.guild.id, member.id)
            await ctx.send(embed=self._e("⚠️ 残高不足",
                f"{member.mention} の残高が不足しています（残高: {cur:,}コイン）。",
                discord.Color.orange()))
            return
        await ctx.send(embed=self._e("✅ コイン没収",
            f"{member.mention} から **{amount:,}コイン** を没収しました。\n残高: **{new_bal:,}コイン**",
            discord.Color.green()))

    # ── reset（管理者）───────────────────────────────────────────
    @bj.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def bj_reset(self, ctx: commands.Context, member: discord.Member = None) -> None:
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        s      = gdata["settings"]
        if member:
            gdata["users"].pop(str(member.id), None)
            _log(gdata, member, "リセット", f"by {ctx.author.display_name}", s["start_balance"])
            _save(data)
            await ctx.send(embed=self._e("✅ リセット完了",
                f"{member.mention} のデータをリセットしました。\n初期残高: **{s['start_balance']}コイン**",
                discord.Color.green()))
        else:
            gdata["users"] = {}
            gdata["activity_log"] = []
            _save(data)
            await ctx.send(embed=self._e("✅ 全データリセット",
                "このサーバーの全プレイヤーデータをリセットしました。",
                discord.Color.green()))

    # ── rule ─────────────────────────────────────────────────────
    @bj.command(name="rule", aliases=["rules"])
    async def bj_rule(self, ctx: commands.Context) -> None:
        """ブラックジャックのルール解説を表示する"""
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        s     = gdata["settings"]

        embed = discord.Embed(
            title="📖 ブラックジャック — ルール完全解説",
            color=discord.Color.gold(),
        )

        embed.add_field(
            name="🎯 ゲームの目的",
            value=(
                "ディーラー（dealer）よりカードの合計を **21に近づける** ゲームです。\n"
                "ただし **21を超えるとバースト（bust）** となり即座に負けです。"
            ),
            inline=False,
        )

        embed.add_field(
            name="🃏 カードの数え方",
            value=(
                "**2〜9** → そのままの数字\n"
                "**10・J・Q・K** → すべて **10**\n"
                "**A（エース）** → **1 または 11** の有利な方に自動計算\n"
                "　例: A + 7 = **18**（11+7）\n"
                "　例: A + 7 + 6 = **14**（1+7+6、バーストを避けるため1として計算）"
            ),
            inline=False,
        )

        embed.add_field(
            name="🔄 ゲームの流れ",
            value=(
                "1️⃣ `!bj bet <額>` でベット額を決めてゲーム開始\n"
                "2️⃣ プレイヤーに2枚、ディーラーに2枚（1枚は裏向き）配られる\n"
                "3️⃣ ボタンでアクションを選択する\n"
                "4️⃣ プレイヤーのターン終了後、ディーラーが自動でカードを引く\n"
                "5️⃣ 合計が高い方が勝ち"
            ),
            inline=False,
        )

        embed.add_field(
            name="🎮 アクション",
            value=(
                "**🃏 Hit（ヒット）**\n"
                "　カードを1枚追加で引く。21を超えるとバースト負け。\n\n"
                "**✋ Stand（スタンド）**\n"
                "　カードを引くのをやめてディーラーの番へ。\n\n"
                "**⚡ Double Down（ダブルダウン）**\n"
                "　最初の2枚のときのみ選択可能。\n"
                "　ベット額を **2倍** にして、カードをもう **1枚だけ** 引く。\n"
                "　自信があるときに使う上級者向けのアクション。"
            ),
            inline=False,
        )

        embed.add_field(
            name="🤖 ディーラーのルール",
            value=(
                "ディーラーは **合計17以上になるまで** 自動でカードを引き続けます。\n"
                "17以上になった時点で強制的にスタンドします。\n"
                "プレイヤーはこのルールを利用して戦略を立てましょう。"
            ),
            inline=False,
        )

        embed.add_field(
            name="🏆 勝敗と払い出し",
            value=(
                "**🎉 ブラックジャック** → 最初の2枚で合計21\n"
                f"　　→ ベットの **1.5倍** を獲得（例: 100bet → **+150コイン**）\n\n"
                "**✅ 通常勝利** → ディーラーより21に近い\n"
                f"　　→ ベットと **同額** を獲得（例: 100bet → **+100コイン**）\n\n"
                "**🤝 引き分け（Push）** → ディーラーと同じ合計\n"
                "　　→ ベット額が **返還**（損益ゼロ）\n\n"
                "**❌ 敗北** → ディーラーの方が高い、またはバースト\n"
                "　　→ ベット額を **没収**"
            ),
            inline=False,
        )

        embed.add_field(
            name="⚙️ このサーバーの独自設定",
            value=(
                f"💰 デイリーボーナス: **{s['daily_bonus']}コイン**\n"
                f"　毎日 `!bj bonus` で無料コインを受け取れます\n\n"
                f"🎲 ベット範囲: **{s['min_bet']}〜{s['max_bet']}コイン**\n"
                f"　1回のゲームで賭けられる金額の上下限\n\n"
                f"🌱 初期残高: **{s['start_balance']}コイン**\n"
                f"　初めてプレイするとこの枚数からスタート\n\n"
                "🃏 デッキ: **52枚（1デッキ）**、毎ゲーム新しくシャッフル\n"
                "⚡ スプリット・保険: **未実装**"
            ),
            inline=False,
        )

        embed.set_footer(text="!bj でコマンド一覧  |  Akril ブラックジャック")
        await ctx.send(embed=embed)

    # ── set（管理者）─────────────────────────────────────────────
    @bj.command(name="set")
    @commands.has_permissions(administrator=True)
    async def bj_set(self, ctx: commands.Context, key: str, value: int) -> None:
        """
        サーバー設定を変更する。
        key: bonus / min / max / start
        """
        key_map = {
            "bonus": ("daily_bonus",   "デイリーボーナス"),
            "min":   ("min_bet",       "最低ベット"),
            "max":   ("max_bet",       "最高ベット"),
            "start": ("start_balance", "初期残高"),
        }
        if key.lower() not in key_map:
            await ctx.send(embed=self._e("❌ 無効なキー",
                "`bonus` / `min` / `max` / `start` のいずれかを指定してください。",
                discord.Color.red()))
            return
        if value <= 0:
            await ctx.send(embed=self._e("❌ 無効な値", "1以上の値を指定してください。", discord.Color.red()))
            return
        data   = _load()
        gdata  = _guild(data, ctx.guild.id)
        json_key, label = key_map[key.lower()]
        old    = gdata["settings"].get(json_key, DEFAULT_SETTINGS[json_key])
        gdata["settings"][json_key] = value
        _save(data)
        await ctx.send(embed=self._e("✅ 設定変更",
            f"**{label}**: {old} → **{value}コイン**",
            discord.Color.green()))

    # ── エラーハンドラ ────────────────────────────────────────────
    @bj.error
    async def bj_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "このコマンドは管理者のみ使用できます。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー", "`!bj` でヘルプを確認してください。", discord.Color.red()))
        elif isinstance(error, commands.MemberNotFound):
            await ctx.send(embed=self._e("❌ ユーザーが見つかりません", "@メンションで指定してください。", discord.Color.red()))

    def _pvp_hand_embed(
        self, state: PVPState, player: int,
        user: discord.Member, done: bool = False
    ) -> discord.Embed:
        hand     = state.game.p1_hand if player == 1 else state.game.p2_hand
        doubled  = state.game.p1_doubled if player == 1 else state.game.p2_doubled
        pv       = _hand_value(hand)
        bust     = pv > 21
        color    = discord.Color.red() if bust else (discord.Color.gold() if done else discord.Color.blurple())
        title    = f"💥 バースト！ (P{player})" if bust else (f"✋ スタンド (P{player})" if done else f"🃏 あなたの手 (P{player})")
        embed    = discord.Embed(title=title, color=color)
        embed.add_field(name=f"👤 {user.display_name}",
            value=f"{_hand_str(hand)}\n合計: **{pv}**{'（バースト！）' if bust else ''}",
            inline=False)
        embed.add_field(name="🤖 ディーラー（表のカード）",
            value=f"{_hand_str(state.game.dealer_hand, hide_first=True)}\n合計: **?**",
            inline=False)
        bet = state.bet * 2 if doubled else state.bet
        embed.add_field(name="💰 ベット", value=f"**{bet}コイン**" + ("（ダブルダウン）" if doubled else ""), inline=True)
        if not done:
            embed.set_footer(text="Hit / Stand / Double Down を選んでください")
        return embed

    async def pvp_player_done(
        self, i: discord.Interaction, state: PVPState,
        player: int, view: PVPPlayerView, forced: bool = False
    ) -> None:
        view._disable_all()
        embed = self._pvp_hand_embed(state, player, i.user, done=True)
        await i.edit_original_response(embed=embed, view=view)

        if player == 1:
            state.p1_done = True
        else:
            state.p2_done = True

        # 相手チャンネルに進捗を通知
        other_ch = state.p2_channel if player == 1 else state.p1_channel
        if other_ch:
            try:
                await other_ch.send(
                    embed=discord.Embed(
                        description=f"⏳ **P{player}** が行動を終えました。{'あなたの番が終わり次第決着します。' if not (state.p1_done and state.p2_done) else ''}",
                        color=discord.Color.blurple(),
                    )
                )
            except discord.HTTPException:
                pass

        if state.p1_done and state.p2_done:
            await self.pvp_resolve(state)

    async def pvp_resolve(self, state: PVPState) -> None:
        state.phase = "ended"
        game = state.game
        game.dealer_play()

        r1, pay1 = game.player_result(game.p1_hand, game.p1_doubled)
        r2, pay2 = game.player_result(game.p2_hand, game.p2_doubled)
        pvp_w    = game.pvp_winner(r1, r2)
        bet1     = state.bet * 2 if game.p1_doubled else state.bet
        bet2     = state.bet * 2 if game.p2_doubled else state.bet
        net1     = pay1 - bet1
        net2     = pay2 - bet2

        # 残高更新
        data   = await _aload()
        gdata  = _guild(data, state.guild_id)
        s      = gdata["settings"]
        u1     = _user(gdata, state.p1_id, s["start_balance"])
        u2     = _user(gdata, state.p2_id, s["start_balance"])

        u1["balance"] += pay1; u1["total_wagered"] += bet1; u1["total_won"] += pay1
        u2["balance"] += pay2; u2["total_wagered"] += bet2; u2["total_won"] += pay2
        for ud, res in [(u1, r1), (u2, r2)]:
            if res in ("win","blackjack"):
                ud["wins"] += 1
                ud["win_streak"] = max(ud["win_streak"], ud.get("current_streak",0)+1)
            elif res in ("loss","bust"):
                ud["losses"] += 1
            else:
                ud["pushes"] += 1

        action_jp = {"win":"勝利","blackjack":"BJ！","loss":"敗北","bust":"バースト","push":"引き分け"}
        _log(gdata, state.guild_id, state.p1_id, u1, r1, bet1, net1, action_jp)
        _log(gdata, state.guild_id, state.p2_id, u2, r2, bet2, net2, action_jp)
        await _asave(data)

        # 結果Embed
        pvp_label = {"p1": "🏆 P1 の勝利！", "p2": "🏆 P2 の勝利！", "draw": "🤝 引き分け"}[pvp_w]
        res_icon  = {"win":"✅","blackjack":"🎉","loss":"❌","bust":"💥","push":"🤝"}
        dv        = _hand_value(game.dealer_hand)
        for ch, pid, hand, res, net, bet, uid in [
            (state.p1_channel, state.p1_id, game.p1_hand, r1, net1, bet1, "P1"),
            (state.p2_channel, state.p2_id, game.p2_hand, r2, net2, bet2, "P2"),
        ]:
            if not ch: continue
            color  = discord.Color.green() if res in ("win","blackjack") else (
                     discord.Color.blurple() if res == "push" else discord.Color.red())
            embed  = discord.Embed(title=f"🃏 PVP 結果発表 — {pvp_label}", color=color)
            embed.add_field(name=f"👤 あなた ({uid})",
                value=f"{_hand_str(hand)}\n合計: **{_hand_value(hand)}**  {res_icon.get(res, chr(9654))} **{action_jp.get(res, res)}**",
                inline=False)
            embed.add_field(name="🤖 ディーラー",
                value=f"{_hand_str(game.dealer_hand)}\n合計: **{dv}**", inline=False)
            sign = "+" if net >= 0 else ""
            embed.add_field(name="💰 損益",   value=f"**{sign}{net}コイン**", inline=True)
            embed.add_field(name="💳 残高",
                value=f"**{(u1 if uid=='P1' else u2)['balance']}コイン**", inline=True)
            embed.set_footer(text="30秒後にチャンネル・ロールを自動削除します  |  Akril PVP BJ")
            try:
                await ch.send(embed=embed)
            except discord.HTTPException:
                pass

        # 30秒後に削除
        state.end_task = asyncio.ensure_future(self.pvp_cleanup(state, 30))

    async def pvp_cleanup(self, state: PVPState, delay: int = 30) -> None:
        await asyncio.sleep(delay)
        for obj in [state.p1_channel, state.p2_channel,
                    state.p1_role, state.p2_role, state.spec_role]:
            if obj:
                try:
                    await obj.delete(reason="PVP BJ 終了")
                except (discord.HTTPException, discord.NotFound):
                    pass
        self._pvp.pop(state.guild_id, None)

    # ── ログヘルパー（PVP用）────────────────────────────────────
    def _pvp_log(self, gdata, guild_id, user_id, udata, res, bet, net, action_jp):
        pass  # _log はグローバル関数を使うため別途呼び出し

    # ══════════════════════════════════════════════════════════════
    # !bj pvp サブグループ
    # ══════════════════════════════════════════════════════════════
    @bj.group(name="pvp", invoke_without_command=True)
    async def bj_pvp(self, ctx: commands.Context) -> None:
        """PVP ブラックジャックのヘルプ・現在の状態を表示"""
        state = self._pvp.get(ctx.guild.id)
        if state:
            state.touch()      # 放置タイムアウトの起点を更新
        embed = discord.Embed(title="⚔️ PVP ブラックジャック", color=discord.Color.gold())
        if not state:
            embed.description = "現在PVPセッションはありません。"
            embed.add_field(name="開始方法", value=(
                "`!bj pvp setup [ベット額]` — セットアップ（管理者=ディーラー、一般=P1）\n"
                "`!bj pvp m1` — P1として参加\n"
                "`!bj pvp m2` — P2として参加\n"
                "`!bj pvp w` — 観戦者として参加\n"
                "`!bj pvp start` — ゲーム開始（ディーラーまたはP1）"
            ), inline=False)
        else:
            embed.add_field(name="フェーズ",    value=state.phase,                         inline=True)
            embed.add_field(name="ベット額",    value=f"{state.bet}コイン",                 inline=True)
            embed.add_field(name="ディーラー",  value=f"<@{state.dealer_id}>" if state.dealer_id else "（P1がホスト）", inline=True)
            p1m = f"<@{state.p1_id}>" if state.p1_id else "待機中"
            p2m = f"<@{state.p2_id}>" if state.p2_id else "待機中"
            embed.add_field(name="P1", value=p1m, inline=True)
            embed.add_field(name="P2", value=p2m, inline=True)
        embed.add_field(name="管理コマンド（ディーラー/P1）", value=(
            "`!bj pvp bet <額>` — ベット変更（開始前）\n"
            "`!bj pvp start` — ゲーム開始\n"
            "`!bj pvp end` — 強制終了"
        ), inline=False)
        await ctx.send(embed=embed)

    @bj_pvp.command(name="setup")
    async def pvp_setup(self, ctx: commands.Context, bet: int = 100) -> None:
        """PVPセッションをセットアップする（管理者=ディーラー、一般=P1として登録）"""
        if ctx.guild.id in self._pvp:
            await ctx.send(embed=self._e("⚠️ セッション中",
                "すでにPVPセッションが進行中です。`!bj pvp end` で終了してください。",
                discord.Color.orange()))
            return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        s     = gdata["settings"]

        if bet < s["min_bet"] or bet > s["max_bet"]:
            await ctx.send(embed=self._e("❌ ベット額エラー",
                f"{s['min_bet']}〜{s['max_bet']}コイン の範囲で指定してください。",
                discord.Color.red()))
            return

        state          = PVPState(ctx.guild.id)
        state.bet      = bet
        owner_ids      = set(gdata.get("owner_ids", [])) | _owner_ids()
        is_admin       = ctx.author.guild_permissions.administrator or ctx.author.id in owner_ids

        if is_admin:
            state.dealer_id = ctx.author.id
            role_label = "ディーラー"
        else:
            state.p1_id = ctx.author.id
            role_label  = "P1"

        prog = await ctx.send(embed=discord.Embed(
            description="⏳ チャンネルとロールを作成中…", color=discord.Color.blurple()))

        try:
            # ロール作成
            state.p1_role   = await ctx.guild.create_role(name="🃏 BJ-Player1",   color=discord.Color.blue())
            state.p2_role   = await ctx.guild.create_role(name="🃏 BJ-Player2",   color=discord.Color.red())
            state.spec_role = await ctx.guild.create_role(name="👁️ BJ-Spectator", color=discord.Color.greyple())

            # 権限オーバーライド
            everyone = ctx.guild.default_role
            bot_mem  = ctx.guild.me
            deny_all = discord.PermissionOverwrite(view_channel=False)
            allow_rw = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
            allow_ro = discord.PermissionOverwrite(view_channel=True, send_messages=False, read_message_history=True)

            # P1チャンネル: P1のみ読み書き可
            state.p1_channel = await ctx.guild.create_text_channel(
                "🎰｜bj-player1",
                overwrites={
                    everyone:       deny_all,
                    bot_mem:        allow_rw,
                    state.p1_role:  allow_rw,
                    state.p2_role:  deny_all,
                    state.spec_role:deny_all,
                }
            )
            # P2チャンネル: P2読み書き + 観戦者読み取り
            state.p2_channel = await ctx.guild.create_text_channel(
                "🎰｜bj-player2",
                overwrites={
                    everyone:        deny_all,
                    bot_mem:         allow_rw,
                    state.p1_role:   deny_all,
                    state.p2_role:   allow_rw,
                    state.spec_role: allow_ro,
                }
            )

            # セットアップ者にロールを付与
            if is_admin:
                pass  # ディーラーはロール不要
            else:
                await ctx.author.add_roles(state.p1_role)

        except discord.Forbidden:
            await prog.edit(embed=self._e("❌ 権限不足",
                "チャンネル・ロールの作成権限が必要です。", discord.Color.red()))
            return

        self._pvp[ctx.guild.id] = state

        embed = discord.Embed(
            title="⚔️ PVP ブラックジャック セットアップ完了",
            color=discord.Color.gold(),
        )
        embed.add_field(name="ベット額",  value=f"**{bet}コイン**",  inline=True)
        embed.add_field(name=role_label,  value=ctx.author.mention,  inline=True)
        embed.add_field(name="作成ロール",
            value=f"{state.p1_role.mention} / {state.p2_role.mention} / {state.spec_role.mention}",
            inline=False)
        embed.add_field(name="作成チャンネル",
            value=f"{state.p1_channel.mention} / {state.p2_channel.mention}",
            inline=False)
        embed.add_field(name="次のステップ",
            value=(
                "`!bj pvp m1` — P1として参加\n"
                "`!bj pvp m2` — P2として参加\n"
                "`!bj pvp w` — 観戦者として参加\n"
                "`!bj pvp start` — 両者揃ったらゲーム開始"
                + (f"`!bj pvp bet <額>` — ベット変更 (現在: {bet}コイン)" if is_admin else "")
            ),
            inline=False)
        await prog.edit(embed=embed)

    @bj_pvp.command(name="m1")
    async def pvp_m1(self, ctx: commands.Context) -> None:
        """P1として参加する"""
        state = self._pvp.get(ctx.guild.id)
        if state:
            state.touch()      # 放置タイムアウトの起点を更新
        if not state or state.phase != "setup":
            await ctx.send(embed=self._e("❌", "PVPセットアップが完了していません。", discord.Color.red())); return
        if state.p1_id:
            await ctx.send(embed=self._e("⚠️ P1埋まり", f"P1はすでに <@{state.p1_id}> です。", discord.Color.orange())); return
        if ctx.author.id == state.dealer_id:
            await ctx.send(embed=self._e("⚠️", "ディーラーは参加できません。", discord.Color.orange())); return
        if ctx.author.id == state.p2_id:
            await ctx.send(embed=self._e("⚠️", "すでにP2として参加しています。", discord.Color.orange())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        if not eco_has(state.guild_id, ctx.author.id, state.bet):
            await ctx.send(embed=self._e("❌ コイン不足",
                f"P1参加にはベット額 {state.bet}コイン が必要ですが残高が足りません。",
                discord.Color.red())); return

        state.p1_id = ctx.author.id
        await ctx.author.add_roles(state.p1_role)
        await ctx.send(embed=self._e("✅ P1 参加",
            f"{ctx.author.mention} が **P1** として参加しました！\n{state.p1_channel.mention} に移動してください。",
            discord.Color.blue()))

    @bj_pvp.command(name="m2")
    async def pvp_m2(self, ctx: commands.Context) -> None:
        """P2として参加する"""
        state = self._pvp.get(ctx.guild.id)
        if state:
            state.touch()      # 放置タイムアウトの起点を更新
        if not state or state.phase != "setup":
            await ctx.send(embed=self._e("❌", "PVPセットアップが完了していません。", discord.Color.red())); return
        if state.p2_id:
            await ctx.send(embed=self._e("⚠️ P2埋まり", f"P2はすでに <@{state.p2_id}> です。", discord.Color.orange())); return
        if ctx.author.id == state.dealer_id:
            await ctx.send(embed=self._e("⚠️", "ディーラーは参加できません。", discord.Color.orange())); return
        if ctx.author.id == state.p1_id:
            await ctx.send(embed=self._e("⚠️", "すでにP1として参加しています。", discord.Color.orange())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        if not eco_has(state.guild_id, ctx.author.id, state.bet):
            await ctx.send(embed=self._e("❌ コイン不足",
                f"P2参加にはベット額 {state.bet}コイン が必要ですが残高が足りません。",
                discord.Color.red())); return

        state.p2_id = ctx.author.id
        await ctx.author.add_roles(state.p2_role)
        await ctx.send(embed=self._e("✅ P2 参加",
            f"{ctx.author.mention} が **P2** として参加しました！\n{state.p2_channel.mention} に移動してください。",
            discord.Color.red()))

    @bj_pvp.command(name="w")
    async def pvp_watch(self, ctx: commands.Context) -> None:
        """観戦者として参加する（P2チャンネルを閲覧のみ）"""
        state = self._pvp.get(ctx.guild.id)
        if state:
            state.touch()      # 放置タイムアウトの起点を更新
        if not state:
            await ctx.send(embed=self._e("❌", "PVPセッションがありません。", discord.Color.red())); return
        if ctx.author.id in (state.p1_id, state.p2_id, state.dealer_id):
            await ctx.send(embed=self._e("⚠️", "すでに参加済みです。", discord.Color.orange())); return
        await ctx.author.add_roles(state.spec_role)
        await ctx.send(embed=self._e("👁️ 観戦参加",
            f"{ctx.author.mention} が観戦者として参加しました。\n{state.p2_channel.mention} を閲覧できます（書き込み不可）。",
            discord.Color.greyple()), ephemeral=False)

    @bj_pvp.command(name="bet")
    async def pvp_bet_set(self, ctx: commands.Context, amount: int) -> None:
        """ベット額を変更する（ディーラーのみ・開始前）"""
        state = self._pvp.get(ctx.guild.id)
        if state:
            state.touch()      # 放置タイムアウトの起点を更新
        if not state:
            await ctx.send(embed=self._e("❌", "PVPセッションがありません。", discord.Color.red())); return
        if not state.is_dealer_or_host(ctx.author.id):
            await ctx.send(embed=self._e("🔒", "ディーラー（またはP1ホスト）のみ変更できます。", discord.Color.red())); return
        if state.phase != "setup":
            await ctx.send(embed=self._e("❌", "ゲーム開始後はベット変更できません。", discord.Color.red())); return
        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        s     = gdata["settings"]
        if amount < s["min_bet"] or amount > s["max_bet"]:
            await ctx.send(embed=self._e("❌ 範囲外",
                f"{s['min_bet']}〜{s['max_bet']}コインの範囲で指定してください。", discord.Color.red())); return
        old_bet   = state.bet
        state.bet = amount
        await ctx.send(embed=self._e("✅ ベット変更",
            f"**{old_bet}コイン** → **{amount}コイン**", discord.Color.green()))

    @bj_pvp.command(name="start")
    async def pvp_start(self, ctx: commands.Context) -> None:
        """ゲームを開始する（ディーラーまたはP1）"""
        state = self._pvp.get(ctx.guild.id)
        if state:
            state.touch()      # 放置タイムアウトの起点を更新
        if not state or state.phase != "setup":
            await ctx.send(embed=self._e("❌", "PVPセットアップ中のみ開始できます。", discord.Color.red())); return
        if not state.is_dealer_or_host(ctx.author.id):
            await ctx.send(embed=self._e("🔒", "ディーラー（またはP1ホスト）のみ開始できます。", discord.Color.red())); return
        if not state.p1_id or not state.p2_id:
            await ctx.send(embed=self._e("⚠️ 人数不足",
                "P1・P2 の両者が揃っていません。", discord.Color.orange())); return

        data  = _load()
        gdata = _guild(data, ctx.guild.id)
        s     = gdata["settings"]

        # ベット分を残高から引く
        for uid in (state.p1_id, state.p2_id):
            udata = _user(gdata, uid, s["start_balance"])
            if not eco_has(state.guild_id, int(uid), state.bet):
                m = ctx.guild.get_member(int(uid))
                cur = eco_get(state.guild_id, int(uid))
                await ctx.send(embed=self._e("❌ コイン不足",
                    f"{m.mention} のコインが足りません（残高: {cur:,}、必要: {state.bet}）。",
                    discord.Color.red()))
                return
            eco_remove(state.guild_id, int(uid), state.bet)
        _save(data)

        state.phase = "playing"
        state.game  = PVPGame(state.bet)

        await ctx.send(embed=discord.Embed(
            title="⚔️ PVP ブラックジャック 開始！",
            description=(
                f"<@{state.p1_id}> (P1) vs <@{state.p2_id}> (P2)\n"
                f"ベット: **{state.bet}コイン**\n\n"
                f"各自のチャンネルで行動してください！"
            ),
            color=discord.Color.gold(),
        ))

        # 各チャンネルにゲーム開始メッセージ＋ボタン送信
        for player, ch, pid in [
            (1, state.p1_channel, state.p1_id),
            (2, state.p2_channel, state.p2_id),
        ]:
            if not ch: continue
            member = ctx.guild.get_member(pid)
            view   = PVPPlayerView(state, player, self)
            hand   = state.game.p1_hand if player == 1 else state.game.p2_hand
            embed  = self._pvp_hand_embed(state, player, member)
            try:
                await ch.send(content=f"{member.mention} あなたの番です！", embed=embed, view=view)
            except discord.HTTPException:
                pass

    @bj_pvp.command(name="end")
    async def pvp_end(self, ctx: commands.Context) -> None:
        """PVPセッションを強制終了する（ディーラーまたはP1ホスト）"""
        state = self._pvp.get(ctx.guild.id)
        if state:
            state.touch()      # 放置タイムアウトの起点を更新
        if not state:
            await ctx.send(embed=self._e("❌", "PVPセッションがありません。", discord.Color.red())); return
        if not state.is_dealer_or_host(ctx.author.id) and not ctx.author.guild_permissions.administrator:
            await ctx.send(embed=self._e("🔒", "ディーラーまたは管理者のみ終了できます。", discord.Color.red())); return

        # ゲーム中ならベット返金
        if state.phase == "playing":
            data  = _load()
            gdata = _guild(data, ctx.guild.id)
            s     = gdata["settings"]
            for uid in (state.p1_id, state.p2_id):
                if uid:
                    udata = _user(gdata, uid, s["start_balance"])
                    eco_add(state.guild_id, int(uid), state.bet)
            _save(data)

        if state.end_task and not state.end_task.done():
            state.end_task.cancel()

        await ctx.send(embed=discord.Embed(
            title="🛑 PVP 強制終了",
            description="セッションを終了しました。チャンネル・ロールを削除します…",
            color=discord.Color.dark_red(),
        ))
        await self.pvp_cleanup(state, delay=3)

    @bj_pvp.error
    async def pvp_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.BadArgument):
            await ctx.send(embed=self._e("❌ 引数エラー",
                "`!bj pvp` でヘルプを確認してください。", discord.Color.red()))



async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(BlackJack(bot))
    print("[BlackJack] ブラックジャックシステムを読み込みました")