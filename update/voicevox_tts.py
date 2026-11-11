"""
Akril — VOICEVOX 読み上げシステム v3（ユーザー別音声設定）

コマンド:
  !vc           — VCに参加/退出（全員使用可）
  !vcc [名前/ID] — 自分の声を変更（全員使用可・省略でリスト表示）
  !tts speed    — 話速変更（管理者）
  !tts maxlen   — 最大文字数変更（管理者）
  !tts skip     — 再生スキップ（管理者）
  !tts status   — 現在の設定を表示（管理者）

仕様:
  各ユーザーは !vcc で自分専用の声を設定できる
  未設定のユーザーはサーバーデフォルト（ずんだもん ノーマル）を使用
  設定はサーバーごとに保存される

2026-10-01 の変更:
  ・UTAU エンジン（旧 50022）を廃止。1000番台の話者IDは
    起動時・取得時・合成時・読み出し時の4か所で既定へ倒す
  ・プライベートボイスは名前を保存せずトークン（ハッシュ）で持つ
  ・許可データは private_voice.json へ分離（!akrilmove の引き継ぎ対象外）
  ・サーバー単位の許可（guild）が無いと制作者でも使えない
  ・権限者への応答は DM か エフェメラルのみ。公開チャンネルへ出さない
  ・変更・付与・剥奪・拒否は voice_audit.jsonl に記録（Discord には出さない）
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
from datetime import timedelta, timezone

import aiohttp
import discord
from discord.ext import commands

from utils import create_embed, read_json_or_bak, write_json_atomic


VOICEVOX_URL = "http://127.0.0.1:50021"

# 旧バージョンは別の音声エンジンを 1000 番台の話者IDで併用していた。
# 設定ファイルを引き継いだときに残っていることがあるので、既定へ倒すための目印。
LEGACY_ID_MIN = 1000

TTS_PATH     = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts_config.json")
JST          = timezone(timedelta(hours=9))

ALLOWED_SPEAKERS = {
    "ずんだもん", "春日部つむぎ", "東北きりたん",
    "ナースロボ＿タイプＴ", "中国うさぎ", "夜語トバリ",
}


DEFAULT_SPEAKER_ID   = 3
DEFAULT_SPEAKER_NAME = "ずんだもん"
DEFAULT_STYLE_NAME   = "ノーマル"
DEFAULT_SPEED        = 1.0
DEFAULT_MAX_LEN      = 50

_URL_RE     = re.compile(r"https?://\S+")
_MENTION_RE = re.compile(r"<@!?(\d+)>")
_CHANNEL_RE = re.compile(r"<#(\d+)>")
_ROLE_RE    = re.compile(r"<@&(\d+)>")
_EMOJI_RE   = re.compile(r"<a?:\w+:\d+>")
_SPACE_RE   = re.compile(r"\s+")


# ══════════════════════════════════════════════════════════════════
# サーバーごとの状態
# ══════════════════════════════════════════════════════════════════
class GuildTTSState:
    def __init__(self, guild_id: int) -> None:
        self.guild_id          = guild_id
        self.voice_client:     discord.VoiceClient | None = None
        self.queue:            asyncio.Queue[bytes] = asyncio.Queue()
        self.worker_task:      asyncio.Task | None = None
        # サーバーデフォルト話者（未設定ユーザーが使用）
        self.speaker_id        = DEFAULT_SPEAKER_ID
        self.speaker_name      = DEFAULT_SPEAKER_NAME
        self.style_name        = DEFAULT_STYLE_NAME
        # ユーザー別話者設定 {user_id: {"speaker_id": int, "speaker_name": str, "style_name": str}}
        self.user_speakers:    dict[int, dict] = {}
        # 読み上げ対象チャンネルID
        self.read_channel_ids: set[int] = set()
        self.speed             = DEFAULT_SPEED
        self.max_len           = DEFAULT_MAX_LEN

    def is_connected(self) -> bool:
        return self.voice_client is not None and self.voice_client.is_connected()

    def get_user_speaker(self, user_id: int) -> tuple[int, str, str]:
        """ユーザーの話者設定を返す（未設定はデフォルト）。

        廃止した UTAU の話者ID（1000番台）が残っていたら、
        ここで既定へ倒す。設定ファイルを直接書き換えられても効く。
        """
        user_sp = self.user_speakers.get(user_id)
        if user_sp and int(user_sp.get("speaker_id", -1)) < LEGACY_ID_MIN:
            return user_sp["speaker_id"], user_sp["speaker_name"], user_sp["style_name"]
        return self.speaker_id, self.speaker_name, self.style_name

    def set_user_speaker(self, user_id: int, speaker_id: int, name: str, style: str) -> None:
        """ユーザーの話者を設定する"""
        self.user_speakers[user_id] = {
            "speaker_id":   speaker_id,
            "speaker_name": name,
            "style_name":   style,
        }


# ── データ読み書き ─────────────────────────────────────────────────
def _load_cfg() -> dict:
    return read_json_or_bak(TTS_PATH, {})

def _save_cfg(data: dict) -> None:
    write_json_atomic(TTS_PATH, data, indent=4)

def _load_guild(state: GuildTTSState) -> None:
    data = _load_cfg().get(str(state.guild_id), {})
    state.speaker_id   = data.get("speaker_id",   DEFAULT_SPEAKER_ID)
    state.speaker_name = data.get("speaker_name", DEFAULT_SPEAKER_NAME)
    state.style_name   = data.get("style_name",   DEFAULT_STYLE_NAME)
    state.speed        = data.get("speed",         DEFAULT_SPEED)
    state.max_len      = data.get("max_len",       DEFAULT_MAX_LEN)
    raw_users = data.get("user_speakers", {})
    state.user_speakers = {int(uid): sp for uid, sp in raw_users.items()}
    # utau_permissions / aivoice_permitted は廃止。
    # 読み込まない＝ファイルに残っていても効力を持たない。

def _save_guild(state: GuildTTSState) -> None:
    data = _load_cfg()
    data[str(state.guild_id)] = {
        "speaker_id":       state.speaker_id,
        "speaker_name":     state.speaker_name,
        "style_name":       state.style_name,
        "speed":            state.speed,
        "max_len":          state.max_len,
        "user_speakers":    {str(uid): sp for uid, sp in state.user_speakers.items()},
    }
    _save_cfg(data)


# ── VOICEVOX API ───────────────────────────────────────────────────
async def _fetch_allowed_speakers() -> list:
    """VOICEVOX から許可済みの話者を取得する。"""
    result = []

    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{VOICEVOX_URL}/speakers",
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
                if r.status == 200:
                    for sp in await r.json():
                        if sp["name"] in ALLOWED_SPEAKERS:
                            for style in sp["styles"]:
                                result.append({
                                    "name":       sp["name"],
                                    "style":      style["name"],
                                    "speaker_id": style["id"],
                                    "engine":     "voicevox",
                                })
    except Exception:
        pass

    # 1000番台は廃止したエンジンの名残。万一返ってきても載せない。
    result = [r for r in result if r["speaker_id"] < LEGACY_ID_MIN]
    return sorted(result, key=lambda x: (x["name"], x["style"]))

async def _synthesize(text: str, speaker_id: int, speed: float) -> bytes | None:
    # 廃止したエンジンへは繋がない。旧IDが来たら合成しない。
    if speaker_id >= LEGACY_ID_MIN:
        print(f"[TTS] 廃止済みの話者ID {speaker_id} を拒否しました")
        return None
    base_url  = VOICEVOX_URL
    actual_id = speaker_id
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{base_url}/audio_query",
                              params={"speaker": actual_id, "text": text},
                              timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200: return None
                query = await r.json()
            query["speedScale"] = speed
            async with s.post(f"{base_url}/synthesis",
                              params={"speaker": actual_id}, json=query,
                              headers={"Content-Type": "application/json"},
                              timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200: return None
                return await r.read()
    except Exception: return None

async def _check_voicevox() -> bool:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{VOICEVOX_URL}/version",
                             timeout=aiohttp.ClientTimeout(total=3)) as r:
                return r.status == 200
    except Exception: return False


# ── テキスト前処理 ────────────────────────────────────────────────
def _preprocess(text: str, guild: discord.Guild) -> str:
    text = _URL_RE.sub("URL省略", text)
    def rep_mention(m):
        member = guild.get_member(int(m.group(1)))
        return (member.display_name + "さん") if member else "誰か"
    def rep_channel(m):
        ch = guild.get_channel(int(m.group(1)))
        return (ch.name + "チャンネル") if ch else "チャンネル"
    def rep_role(m):
        role = guild.get_role(int(m.group(1)))
        return (role.name + "メンバー") if role else "ロール"
    text = _MENTION_RE.sub(rep_mention, text)
    text = _CHANNEL_RE.sub(rep_channel, text)
    text = _ROLE_RE.sub(rep_role, text)
    text = _EMOJI_RE.sub("", text)
    text = _SPACE_RE.sub(" ", text).strip()
    return text

async def _play_wav(vc: discord.VoiceClient, wav_data: bytes, loop: asyncio.AbstractEventLoop) -> None:
    # PCMVolumeTransformer は audioop に依存するため Python 3.13+ では使用不可
    # VOICEVOXの音量はエンジン側で制御するため変換なしで直接再生
    done   = asyncio.Event()
    source = discord.FFmpegPCMAudio(io.BytesIO(wav_data), pipe=True, before_options="-f wav")
    vc.play(
        source,
        after=lambda _: loop.call_soon_threadsafe(done.set),
    )
    await done.wait()


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class VoiceVoxTTS(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot             = bot
        self.loop            = asyncio.get_event_loop()
        self._states:        dict[int, GuildTTSState] = {}
        self._speaker_cache: list[dict] = []
        asyncio.ensure_future(self._init_speakers())

    # ── 旧データの掃除（起動時に1回）──────────────────────────────
    def _cleanup_legacy(self) -> None:
        """廃止した音声エンジンの名残を消す。

        古い設定ファイルを引き継いだ場合、VOICEVOX に存在しない
        話者ID（1000番台）が残っていることがある。そのままだと
        読み上げが無音になるので、サーバーの既定話者へ戻す。
        """
        cfg = _load_cfg()
        changed = False
        for block in list(cfg.values()):
            if not isinstance(block, dict):
                continue
            for key in ("utau_permissions", "aivoice_permitted"):
                if block.pop(key, None) is not None:
                    changed = True

            default_id = block.get("speaker_id", DEFAULT_SPEAKER_ID)
            for sp in list(block.get("user_speakers", {}).values()):
                if not isinstance(sp, dict):
                    continue
                if int(sp.get("speaker_id", -1)) >= LEGACY_ID_MIN:
                    sp["speaker_id"]   = default_id
                    sp["speaker_name"] = block.get("speaker_name", DEFAULT_SPEAKER_NAME)
                    sp["style_name"]   = block.get("style_name", DEFAULT_STYLE_NAME)
                    changed = True
                for key in ("aivoice_preset", "voice_token"):
                    if sp.pop(key, None) is not None:
                        changed = True
        if changed:
            _save_cfg(cfg)
            print("[TTS] 旧エンジンの設定を整理しました")

    async def _init_speakers(self) -> None:
        await self.bot.wait_until_ready()
        try:
            self._cleanup_legacy()
        except Exception as e:  # noqa: BLE001 — 掃除の失敗で読み上げを止めない
            print(f"[TTS] 旧設定の整理に失敗: {type(e).__name__}: {e}")
        await asyncio.sleep(2)
        self._speaker_cache = await _fetch_allowed_speakers()
        cnt = len(self._speaker_cache)
        print(f"[TTS] {'スピーカー取得完了 (' + str(cnt) + 'スタイル)' if cnt else 'VOICEVOX未起動 — !vc実行時に再取得します'}")

    def _get_state(self, guild_id: int) -> GuildTTSState:
        if guild_id not in self._states:
            st = GuildTTSState(guild_id)
            _load_guild(st)
            self._states[guild_id] = st
        return self._states[guild_id]

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── キューワーカー ─────────────────────────────────────────────
    async def _worker(self, state: GuildTTSState) -> None:
        while True:
            wav_data = await state.queue.get()
            try:
                if not wav_data:
                    continue

                # ミキサーが起動した場合（音楽再開）→ フレームに変換してミキサーへ
                try:
                    from update._audio_mixer import get_mixer, wav_to_pcm_frames
                    mixer = get_mixer(state.guild_id)
                    if mixer:
                        frames = await self.loop.run_in_executor(
                            None, wav_to_pcm_frames, wav_data
                        )
                        for frame in frames:
                            mixer.push_tts_frame(frame)
                        continue
                except ImportError:
                    pass

                # 直接再生：自身のVC → 音楽プレイヤーのVC の順で探す
                vc = state.voice_client if state.is_connected() else None
                if not vc or not vc.is_connected():
                    guild = self.bot.get_guild(state.guild_id)
                    if guild:
                        vc = guild.voice_client

                if vc and vc.is_connected():
                    # VC が使用中の場合は最大3秒待ってから再生
                    for _ in range(10):
                        if not vc.is_playing() and not vc.is_paused():
                            break
                        await asyncio.sleep(0.3)
                    if not vc.is_playing() and not vc.is_paused():
                        await _play_wav(vc, wav_data, self.loop)

            except Exception as e:
                print(f"[TTS] Worker エラー: {e}")
            finally:
                state.queue.task_done()

    def _ensure_worker(self, state: GuildTTSState) -> None:
        if state.worker_task is None or state.worker_task.done():
            state.worker_task = asyncio.ensure_future(self._worker(state))

    # ── メッセージ監視（ユーザー別音声で読み上げ）────────────────
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild or message.author.bot: return
        if not isinstance(message.author, discord.Member): return

        state = self._get_state(message.guild.id)

        # ミキサー（音楽再生中）の確認
        try:
            from update._audio_mixer import get_mixer, get_last_channel
            mixer      = get_mixer(message.guild.id)
            last_ch_id = get_last_channel(message.guild.id)
        except ImportError:
            mixer      = None
            last_ch_id = None

        guild_vc = message.guild.voice_client

        if mixer:
            # ── 音楽再生中 → ミキサー経由 ──────────────────────────
            allowed_ch = getattr(mixer, "text_channel_id", None)
            if allowed_ch and message.channel.id != allowed_ch:
                return

        elif guild_vc and guild_vc.is_connected() and last_ch_id:
            # ── 音楽終了後もVC接続中 → 直接TTS ─────────────────────
            if message.channel.id != last_ch_id:
                return

        else:
            # ── 通常TTS（!vcで設定したチャンネル）────────────────────
            if not state.read_channel_ids: return
            if message.channel.id not in state.read_channel_ids: return
            if not state.is_connected(): return

        ctx = await self.bot.get_context(message)
        if ctx.valid: return

        text = _preprocess(message.content, message.guild)
        if not text: return
        if len(text) > state.max_len:
            text = text[:state.max_len] + "、以下省略"

        speaker_id, _, _ = state.get_user_speaker(message.author.id)
        asyncio.ensure_future(self._enqueue(state, text, speaker_id, mixer))

    async def _enqueue(self, state: GuildTTSState, text: str, speaker_id: int, mixer=None) -> None:
        wav = await _synthesize(text, speaker_id, state.speed)
        if not wav:
            return

        # 音楽ミキサーが存在する場合 → ミキサー経由で同時再生
        if mixer is not None:
            try:
                from update._audio_mixer import wav_to_pcm_frames
                frames = await self.loop.run_in_executor(None, wav_to_pcm_frames, wav)
                for frame in frames:
                    mixer.push_tts_frame(frame)
                return
            except Exception as e:
                print(f"[TTS] ミキサー経由の送信に失敗（直接再生に切替）: {e}")

        # 通常の直接再生
        if state.is_connected():
            await state.queue.put(wav)
            self._ensure_worker(state)

    # ── 自動退出 ───────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member,
        before: discord.VoiceState, after: discord.VoiceState,
    ) -> None:
        if member.id == self.bot.user.id:
            if before.channel and not after.channel:
                state = self._get_state(member.guild.id)
                state.voice_client = None
                state.read_channel_ids.clear()
            return
        state = self._get_state(member.guild.id)
        if not state.is_connected(): return
        bot_channel = state.voice_client.channel
        if before.channel and before.channel.id == bot_channel.id:
            humans = [m for m in bot_channel.members if not m.bot]
            if not humans:
                await state.voice_client.disconnect()
                state.voice_client = None
                state.read_channel_ids.clear()
                print(f"[TTS] 誰もいなくなったため自動退出: {member.guild.name}")

    # ══════════════════════════════════════════════════════════════
    # !vc — 参加/退出トグル
    # ══════════════════════════════════════════════════════════════
    @commands.command(name="vc")
    @commands.has_permissions(administrator=True)
    async def vc_cmd(self, ctx: commands.Context) -> None:
        state = self._get_state(ctx.guild.id)

        # 接続中 → 退出
        if state.is_connected():
            ch_name = state.voice_client.channel.name
            await state.voice_client.disconnect()
            state.voice_client = None
            state.read_channel_ids.clear()
            while not state.queue.empty(): state.queue.get_nowait()
            await ctx.send(embed=self._e("👋 退出しました",
                f"**{ch_name}** から退出しました。", discord.Color.dark_gray()))
            return

        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send(embed=self._e("❌ ボイスch未参加",
                "先にボイスチャンネルに参加してからコマンドを実行してください。",
                discord.Color.red())); return

        if not await _check_voicevox():
            await ctx.send(embed=self._e("❌ VOICEVOXエンジン未起動",
                f"`{VOICEVOX_URL}` に接続できません。\nVOICEVOXを起動してから再試行してください。",
                discord.Color.red())); return

        if not self._speaker_cache:
            self._speaker_cache = await _fetch_allowed_speakers()

        vc_channel = ctx.author.voice.channel
        try:
            state.voice_client = await vc_channel.connect()
        except discord.ClientException as e:
            await ctx.send(embed=self._e("❌ 接続失敗", f"`{e}`", discord.Color.red())); return

        state.read_channel_ids = {ctx.channel.id, vc_channel.id}
        self._ensure_worker(state)

        # 接続者のユーザー別設定をまとめて表示
        vc_members = [m for m in vc_channel.members if not m.bot]
        member_voices = []
        for m in vc_members[:5]:  # 最大5人表示
            sid, sname, sstyle = state.get_user_speaker(m.id)
            member_voices.append(f"{m.display_name}: **{sname}**（{sstyle}）")
        member_str = "\n".join(member_voices) if member_voices else "なし"

        embed = discord.Embed(title="🔊 ボイスチャンネルに参加しました", color=discord.Color.green())
        embed.add_field(name="チャンネル",       value=f"**{vc_channel.name}**",       inline=True)
        embed.add_field(name="デフォルト話者",   value=f"**{state.speaker_name}**（{state.style_name}）", inline=True)
        embed.add_field(name="読み上げch",       value=f"{ctx.channel.mention} および VCテキスト", inline=False)
        embed.add_field(name="現在の参加者の声設定", value=member_str, inline=False)
        embed.add_field(name="💡 ヒント",
            value="`!vcc` で自分の読み上げボイスを変更できます（全員使用可）", inline=False)
        embed.set_footer(text="退出: !vc をもう一度実行 | Akril TTS v3")
        await ctx.send(embed=embed)

    # ══════════════════════════════════════════════════════════════
    # !vcc [名前/ID] — 自分の声を変更（全員使用可）
    # ══════════════════════════════════════════════════════════════
    @commands.command(name="vcc")
    async def vcc_cmd(self, ctx: commands.Context, *, query: str | None = None) -> None:
        """自分の読み上げ声を変更する（全員使用可能）"""
        if ctx.guild is None:
            await ctx.send(embed=self._e(
                "❌ サーバーで実行してください",
                "読み上げの声はサーバーごとの設定です。\n"
                "使いたいサーバーのテキストチャンネルで実行してください。",
                discord.Color.orange()))
            return

        state = self._get_state(ctx.guild.id)

        speaker_list = await _fetch_allowed_speakers()
        if speaker_list:
            self._speaker_cache = speaker_list
        else:
            speaker_list = list(self._speaker_cache)

        if not speaker_list:
            await ctx.send(embed=self._e(
                "❌ VOICEVOXエンジン未起動",
                f"`{VOICEVOX_URL}` に接続できません。\n"
                "VOICEVOX を起動してから再試行してください。",
                discord.Color.red()))
            return

        # 引数なし → 一覧表示
        if query is None:
            await self._show_speakers(ctx, state, speaker_list)
            return

        q = query.strip()
        matched = None

        # IDで検索
        if q.isdigit():
            sid = int(q)
            matched = next((s for s in speaker_list if s["speaker_id"] == sid), None)
            if not matched:
                await ctx.send(embed=self._e("❌ 話者が見つかりません",
                    f"ID `{sid}` は使用可能リストにありません。\n`!vcc` で一覧を確認してください。",
                    discord.Color.red()))
                return

        # 名前で検索
        else:
            name_matches = [s for s in speaker_list if s["name"] == q]
            if not name_matches:
                name_matches = [s for s in speaker_list if q in s["name"] or q in s["style"]]
            if not name_matches:
                # 入力をそのまま返すと、長い文字列を送り返す踏み台にされる。
                # 表示は先頭40文字までに抑える。
                shown = q if len(q) <= 40 else q[:40] + "…"
                await ctx.send(embed=self._e("❌ 話者が見つかりません",
                    f"`{shown}` に一致する話者がいません。\n`!vcc` で一覧を確認してください。",
                    discord.Color.red()))
                return

            if len(name_matches) == 1:
                matched = name_matches[0]
            else:
                normals = [s for s in name_matches if s["style"] == "ノーマル"]
                matched = normals[0] if normals else name_matches[0]

                same_char = [s for s in name_matches if s["name"] == matched["name"]]
                if len(same_char) > 1:
                    lines = "\n".join(f"`{s['speaker_id']:>3}` {s['style']}" for s in same_char)
                    await ctx.send(embed=discord.Embed(
                        title=f"🎤 **{matched['name']}** のスタイル選択",
                        description=(
                            f"IDを指定してスタイルを選んでください。\n\n{lines}\n\n"
                            f"例: `!vcc {same_char[0]['speaker_id']}`\n\n"
                            f"👉 ノーマルを自動選択して設定しました。"
                        ),
                        color=discord.Color.blurple(),
                    ))

        state.set_user_speaker(ctx.author.id, matched["speaker_id"],
                               matched["name"], matched["style"])
        _save_guild(state)
        await ctx.send(embed=discord.Embed(
            title="✅ あなたの声を変更しました",
            description=(
                f"{ctx.author.mention} の読み上げ声を変更しました。\n\n"
                f"**{matched['name']}**（{matched['style']}）\n"
                f"ID: `{matched['speaker_id']}`"
            ),
            color=discord.Color.green(),
        ).set_footer(text="他のユーザーの設定には影響しません | Akril TTS"))

    async def _show_speakers(
        self,
        ctx: commands.Context,
        state: GuildTTSState,
        speaker_list: list,
    ) -> None:
        """使用可能な話者一覧と自分の現在設定を表示"""
        uid = ctx.author.id
        my_sid, my_name, my_style = state.get_user_speaker(uid)
        is_custom = uid in state.user_speakers

        embed = discord.Embed(
            title="🎤 使用可能な話者一覧",
            description=(
                f"**あなたの現在の声:** **{my_name}**（{my_style}）`ID:{my_sid}`"
                + (" *(個別設定)*" if is_custom else " *(デフォルト)*") + "\n\n"
                "`!vcc <名前>` または `!vcc <ID>` で自分の声を変更できます。\n"
                "**変更は自分の音声にのみ影響します。**"
            ),
            color=discord.Color.blurple(),
        )

        by_name: dict[str, list[dict]] = {}
        for sp in speaker_list:
            by_name.setdefault(sp["name"], []).append(sp)

        for name, styles in by_name.items():
            value = "\n".join(f"`{s['speaker_id']:>3}` {s['style']}" for s in styles)
            embed.add_field(name=name, value=value, inline=True)

        embed.set_footer(
            text=f"合計 {len(speaker_list)} スタイル  |  例: !vcc ずんだもん / !vcc 3")
        await ctx.send(embed=embed)
    # ══════════════════════════════════════════════════════════════
    # !tts サブコマンド（管理者向け設定）
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="tts", invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def tts_cmd(self, ctx: commands.Context) -> None:
        state     = self._get_state(ctx.guild.id)
        vc_status = state.voice_client.channel.name if state.is_connected() else "未接続"
        chs       = ", ".join(f"<#{c}>" for c in state.read_channel_ids) or "なし"

        # VC参加中のユーザー別設定一覧
        user_voice_lines = []
        if state.is_connected():
            for m in state.voice_client.channel.members:
                if m.bot: continue
                sid, sname, sstyle = state.get_user_speaker(m.id)
                is_custom = m.id in state.user_speakers
                user_voice_lines.append(
                    f"{m.display_name}: **{sname}**（{sstyle}）"
                    + (" *(個別設定)*" if is_custom else " *(デフォルト)*")
                )
        user_voice_str = "\n".join(user_voice_lines) if user_voice_lines else "なし（VC未参加）"

        embed = discord.Embed(title="🔊 VOICEVOX TTS v3 — 設定", color=discord.Color.blurple())
        embed.add_field(name="VC状態",     value=vc_status,                 inline=True)
        embed.add_field(name="読み上げch", value=chs,                       inline=True)
        embed.add_field(name="話速",       value=f"{state.speed}x",         inline=True)
        embed.add_field(name="最大文字数", value=f"{state.max_len}文字",    inline=True)
        embed.add_field(name="デフォルト話者",
            value=f"**{state.speaker_name}**（{state.style_name}）", inline=True)
        embed.add_field(name="ユーザー個別設定数",
            value=f"{len(state.user_speakers)}人", inline=True)
        embed.add_field(name="現在のVC参加者の声設定",
            value=user_voice_str, inline=False)
        embed.add_field(
            name="管理者コマンド",
            value=(
                "`!vc` — 参加/退出\n"
                "`!tts speed <0.5〜2.0>` — 話速変更\n"
                "`!tts maxlen <文字数>` — 最大文字数変更\n"
                "`!tts skip` — 現在の音声をスキップ\n"
                "`!tts default <名前/ID>` — デフォルト話者変更\n"
                "`!tts reset @user` — ユーザーの個別設定をリセット"
            ),
            inline=False,
        )
        embed.add_field(
            name="全員使用可能",
            value="`!vcc [名前/ID]` — 自分の声を変更（省略でリスト表示）",
            inline=False,
        )
        await ctx.send(embed=embed)

    @tts_cmd.command(name="speed")
    @commands.has_permissions(administrator=True)
    async def tts_speed(self, ctx: commands.Context, speed: float) -> None:
        if not (0.5 <= speed <= 2.0):
            await ctx.send(embed=self._e("❌ 無効", "0.5〜2.0 の範囲で指定してください。", discord.Color.red())); return
        state = self._get_state(ctx.guild.id)
        old = state.speed; state.speed = speed; _save_guild(state)
        await ctx.send(embed=self._e("✅ 話速変更", f"**{old}x** → **{speed}x**", discord.Color.green()))

    @tts_cmd.command(name="maxlen")
    @commands.has_permissions(administrator=True)
    async def tts_maxlen(self, ctx: commands.Context, length: int) -> None:
        if not (5 <= length <= 200):
            await ctx.send(embed=self._e("❌ 無効", "5〜200 の範囲で指定してください。", discord.Color.red())); return
        state = self._get_state(ctx.guild.id)
        old = state.max_len; state.max_len = length; _save_guild(state)
        await ctx.send(embed=self._e("✅ 最大文字数変更", f"**{old}文字** → **{length}文字**", discord.Color.green()))

    @tts_cmd.command(name="skip")
    @commands.has_permissions(administrator=True)
    async def tts_skip(self, ctx: commands.Context) -> None:
        state = self._get_state(ctx.guild.id)
        if not state.is_connected():
            await ctx.send(embed=self._e("⚠️ 未接続", "ボイスchに接続していません。", discord.Color.orange())); return
        if state.voice_client.is_playing():
            state.voice_client.stop()
            await ctx.send(embed=self._e("⏭️ スキップ", "現在の音声をスキップしました。", discord.Color.blurple()))
        else:
            await ctx.send(embed=self._e("⚠️ 再生中なし", "現在再生中の音声はありません。", discord.Color.orange()))

    @tts_cmd.command(name="default")
    @commands.has_permissions(administrator=True)
    async def tts_default(self, ctx: commands.Context, *, query: str) -> None:
        """サーバーのデフォルト話者を変更する（未設定ユーザーに適用）"""
        if not self._speaker_cache:
            self._speaker_cache = await _fetch_allowed_speakers()
        matched = None
        if query.strip().isdigit():
            sid = int(query.strip())
            matched = next((s for s in self._speaker_cache if s["speaker_id"] == sid), None)
        else:
            matches = [s for s in self._speaker_cache if s["name"] == query.strip()]
            if not matches:
                matches = [s for s in self._speaker_cache if query.strip() in s["name"]]
            if matches:
                normals = [s for s in matches if s["style"] == "ノーマル"]
                matched = normals[0] if normals else matches[0]
        if not matched:
            await ctx.send(embed=self._e("❌ 見つかりません",
                "`!vcc` で一覧を確認してください。", discord.Color.red())); return
        state = self._get_state(ctx.guild.id)
        state.speaker_id = matched["speaker_id"]
        state.speaker_name = matched["name"]
        state.style_name = matched["style"]
        _save_guild(state)
        await ctx.send(embed=self._e("✅ デフォルト話者を変更しました",
            f"未設定ユーザーは **{matched['name']}**（{matched['style']}）で読み上げます。",
            discord.Color.green()))

    @tts_cmd.command(name="reset")
    @commands.has_permissions(administrator=True)
    async def tts_reset(self, ctx: commands.Context, member: discord.Member) -> None:
        """指定ユーザーの個別設定をリセット（デフォルトに戻す）"""
        state = self._get_state(ctx.guild.id)
        if member.id in state.user_speakers:
            del state.user_speakers[member.id]
            _save_guild(state)
            await ctx.send(embed=self._e("✅ リセット完了",
                f"{member.mention} の個別設定を削除しました。\nデフォルト（{state.speaker_name}）が使用されます。",
                discord.Color.green()))
        else:
            await ctx.send(embed=self._e("⚠️ 設定なし",
                f"{member.mention} には個別設定がありません。", discord.Color.orange()))

    @tts_cmd.command(name="status")
    @commands.has_permissions(administrator=True)
    async def tts_status(self, ctx: commands.Context) -> None:
        await self.tts_cmd(ctx)

    @vc_cmd.error
    async def vc_error(self, ctx, error):
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "管理者権限が必要です。", discord.Color.red()))


    @tts_cmd.error
    async def tts_error(self, ctx, error):
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "管理者権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー", "`!tts` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoiceVoxTTS(bot))
    print("[TTS] VOICEVOX 読み上げシステム v4 を読み込みました")