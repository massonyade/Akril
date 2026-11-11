"""
Akril — ミュージックプレイヤー v2（TTS同時再生対応）

update/music/ フォルダの音声・動画ファイルをVCで再生。
voicevox_tts.py の TTS と同時再生可能。
TTS再生中は音楽を自動でダッキング（音量半減）。

必要: FFmpeg (PATH), PyNaCl, numpy
"""
from __future__ import annotations

import asyncio
import os
import random

import discord
from discord.ext import commands

from utils import create_embed

try:
    from update._audio_mixer import (
        GuildAudioMixer, register_mixer, unregister_mixer,
        get_mixer, FRAME_SIZE,
    )
    _HAS_MIXER = True
except ImportError:
    _HAS_MIXER = False

MUSIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "music")
os.makedirs(MUSIC_DIR, exist_ok=True)

try:
    import numpy as _np
    _HAS_NP = True
except ImportError:
    _HAS_NP = False

SUPPORTED_EXTS = frozenset({
    ".mp3", ".mp4", ".wav", ".ogg",
    ".flac", ".m4a", ".webm", ".aac",
})
FILES_PER_PAGE = 10
QUEUE_PER_PAGE = 10
FFMPEG_OPTS    = {"options": "-vn"}


# ── ファイルスキャン ───────────────────────────────────────────────
def _scan() -> list[str]:
    result: list[str] = []
    for root, _, files in os.walk(MUSIC_DIR):
        for fn in sorted(files):
            if os.path.splitext(fn)[1].lower() in SUPPORTED_EXTS:
                rel = os.path.relpath(os.path.join(root, fn), MUSIC_DIR)
                result.append(rel)
    return sorted(result)

def _abs(rel: str) -> str:
    return os.path.join(MUSIC_DIR, rel)

def _size_str(rel: str) -> str:
    try:
        b = os.path.getsize(_abs(rel))
        if b < 1024:      return f"{b}B"
        if b < 1024**2:   return f"{b//1024}KB"
        return f"{b//1024**2}MB"
    except OSError:
        return "?"

def _ext_icon(rel: str) -> str:
    ext = os.path.splitext(rel)[1].lower().lstrip(".")
    return {"mp3":"🎵","mp4":"🎬","wav":"🔊","ogg":"🎶",
            "flac":"💿","m4a":"🎵","webm":"🎬","aac":"🎵"}.get(ext, "🎵")


# ══════════════════════════════════════════════════════════════════
# サーバーごとの状態
# ══════════════════════════════════════════════════════════════════
class GuildMusicState:
    def __init__(self) -> None:
        self.voice_client: discord.VoiceClient | None = None
        self.mixer:        GuildAudioMixer | None     = None
        self.queue:        list[str]  = []
        self.current:      str | None = None
        self.volume:       float = 0.5
        self.loop:         str   = "off"  # off / track / queue
        self.text_ch:      discord.TextChannel | None = None
        # ダッキング設定
        self.duck_enabled: bool  = True
        self.duck_ratio:   float = 0.5    # TTS中に音楽をこの比率まで下げる
        self.tts_boost:    float = 1.5    # TTS音量倍率

    def is_connected(self) -> bool:
        return self.voice_client is not None and self.voice_client.is_connected()

    def is_playing(self) -> bool:
        return self.is_connected() and (
            self.voice_client.is_playing() or self.voice_client.is_paused()
        )


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class MusicPlayer(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot         = bot
        self._states:    dict[int, GuildMusicState] = {}
        self._event_loop = asyncio.get_event_loop()

    def _st(self, guild_id: int) -> GuildMusicState:
        if guild_id not in self._states:
            self._states[guild_id] = GuildMusicState()
        return self._states[guild_id]

    def _e(self, t: str, d: str, c: discord.Color) -> discord.Embed:
        return create_embed(t, d, c)

    # ── 再生エンジン ───────────────────────────────────────────────
    def _after_play(self, guild_id: int, error: Exception | None) -> None:
        if error:
            print(f"[Music] 再生エラー: {error}")
        unregister_mixer(guild_id)
        asyncio.run_coroutine_threadsafe(
            self._advance(guild_id), self._event_loop
        )

    async def _advance(self, guild_id: int) -> None:
        st = self._states.get(guild_id)
        if not st or not st.is_connected():
            return
        if st.loop == "track" and st.current:
            await self._start(st, st.current, guild_id); return
        if st.loop == "queue" and st.current:
            st.queue.append(st.current)
        if not st.queue:
            st.current = None
            st.mixer   = None
            if st.text_ch:
                try:
                    await st.text_ch.send(embed=self._e(
                        "⏹ 再生終了", "キュー内の曲をすべて再生しました。",
                        discord.Color.dark_gray()))
                except discord.HTTPException: pass
            return
        await self._start(st, st.queue.pop(0), guild_id)

    async def _start(self, st: GuildMusicState, rel: str, guild_id: int) -> None:
        filepath = _abs(rel)
        if not os.path.exists(filepath):
            st.current = None
            await self._advance(guild_id); return

        st.current = rel
        try:
            # 既に再生中（TTS直接再生など）の場合は停止してから開始
            if st.voice_client.is_playing() or st.voice_client.is_paused():
                st.voice_client.stop()
                await asyncio.sleep(0.2)

            # 音楽コマンドのチャンネルIDを永続化（音楽終了後もTTSが使えるよう）
            try:
                from update._audio_mixer import (
                    GuildAudioMixer, register_mixer, unregister_mixer,
                    get_mixer, FRAME_SIZE, set_last_channel,
                )
                if st.text_ch:
                    set_last_channel(guild_id, st.text_ch.id)
            except ImportError:
                pass

            music_src = discord.FFmpegPCMAudio(filepath, **FFMPEG_OPTS)

            if _HAS_MIXER:
                mixer = GuildAudioMixer(
                    music_source = music_src,
                    music_volume = st.volume,
                    duck_enabled = st.duck_enabled,
                    duck_ratio   = st.duck_ratio,
                    tts_boost    = st.tts_boost,
                )
                register_mixer(guild_id, mixer)
                st.mixer = mixer
                mixer.text_channel_id = st.text_ch.id if st.text_ch else None
                source   = mixer
            else:
                # フォールバック（numpy未インストール時）
                st.mixer = None
                source   = music_src

            st.voice_client.play(
                source,
                after=lambda e: self._after_play(guild_id, e),
            )
            print(f"[Music] 再生開始: {rel}")
        except Exception as exc:
            print(f"[Music] 開始エラー ({rel}): {type(exc).__name__}: {exc}")
            unregister_mixer(guild_id)
            st.mixer = None
            if st.text_ch:
                try:
                    await st.text_ch.send(embed=self._e(
                        "❌ 再生エラー", f"`{type(exc).__name__}: {exc}`",
                        discord.Color.red()))
                except discord.HTTPException: pass
            await self._advance(guild_id)
            return

        if st.text_ch:
            duck_info = (
                f"\n🎙 ダッキング: ✅ ON（TTS中は音楽 ×{st.duck_ratio} / TTS ×{st.tts_boost}）"
                if st.duck_enabled else "\n🎙 ダッキング: ❌ OFF"
            ) if _HAS_MIXER else ""
            embed = discord.Embed(
                title=f"{_ext_icon(rel)} 再生中",
                description=f"`{rel}`",
                color=discord.Color.green(),
            )
            embed.add_field(name="音量", value=f"{round(st.volume*100)}%", inline=True)
            embed.add_field(name="ループ",
                value={"off":"❌","track":"🔂 トラック","queue":"🔁 キュー"}[st.loop], inline=True)
            if st.queue:
                embed.add_field(name="キュー残り", value=f"{len(st.queue)}曲", inline=True)
            if duck_info:
                embed.add_field(name="TTS同時再生", value=duck_info.strip(), inline=False)
            embed.set_footer(text="Akril ミュージックプレイヤー v2")
            try:
                await st.text_ch.send(embed=embed)
            except discord.HTTPException: pass

    def _cleanup_mixer(self, guild_id: int) -> None:
        unregister_mixer(guild_id)
        st = self._states.get(guild_id)
        if st:
            st.mixer = None

    # ── 自動退出 ───────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member,
        before: discord.VoiceState, after: discord.VoiceState,
    ) -> None:
        if member.bot: return
        st = self._states.get(member.guild.id)
        if not st or not st.is_connected(): return
        if before.channel and before.channel.id == st.voice_client.channel.id:
            if not [m for m in before.channel.members if not m.bot]:
                self._cleanup_mixer(member.guild.id)
                await st.voice_client.disconnect()
                st.voice_client = None; st.current = None; st.queue.clear()

    # ══════════════════════════════════════════════════════════════
    # コマンド群
    # ══════════════════════════════════════════════════════════════
    @commands.group(name="music", aliases=["m"], invoke_without_command=True)
    @commands.has_permissions(administrator=True)
    async def music_cmd(self, ctx: commands.Context) -> None:
        st    = self._st(ctx.guild.id)
        files = _scan()
        embed = discord.Embed(title="🎵 ミュージックプレイヤー v2", color=discord.Color.blurple())
        embed.add_field(name="状態",
            value=(f"VC: **{st.voice_client.channel.name}**" if st.is_connected() else "VC: 未接続")
            + f"\n再生中: {f'`{st.current}`' if st.current else 'なし'}",
            inline=False)
        embed.add_field(name="キュー",   value=f"{len(st.queue)}曲",      inline=True)
        embed.add_field(name="音量",     value=f"{round(st.volume*100)}%", inline=True)
        embed.add_field(name="ループ",
            value={"off":"❌ OFF","track":"🔂 トラック","queue":"🔁 キュー"}[st.loop], inline=True)
        if _HAS_MIXER:
            embed.add_field(name="🎙 TTS同時再生（ダッキング）",
                value=f"{'✅ 有効' if st.duck_enabled else '❌ 無効'}"
                + (f"\n音楽 ×{st.duck_ratio} / TTS ×{st.tts_boost}" if st.duck_enabled else ""),
                inline=False)
        embed.add_field(name="📁 musicフォルダ",
            value=f"`{MUSIC_DIR}`\n登録: **{len(files)}件**", inline=False)
        embed.add_field(name="コマンド",
            value=(
                "`!m list [ページ]` — ファイル一覧\n"
                "`!m play <番号/ファイル名>` — 再生\n"
                "`!m add <番号/ファイル名>` — キューに追加\n"
                "`!m queue` — キュー表示 / `!m np` — 再生中\n"
                "`!m skip` / `!m stop` / `!m pause` / `!m resume`\n"
                "`!m volume <0〜100>` / `!m shuffle` / `!m loop`\n"
                + ("`!m duck [on/off/ratio/boost]` — TTS同時再生設定\n" if _HAS_MIXER else "")
                + "`!m join` / `!m leave`"
            ), inline=False)
        await ctx.send(embed=embed)

    @music_cmd.command(name="list", aliases=["ls"])
    @commands.has_permissions(administrator=True)
    async def music_list(self, ctx: commands.Context, page: int = 1) -> None:
        files = _scan()
        if not files:
            await ctx.send(embed=self._e("📭 ファイルなし",
                f"`{MUSIC_DIR}` に対応ファイルがありません。", discord.Color.dark_gray())); return
        total = max(1, -(-len(files) // FILES_PER_PAGE))
        page  = max(1, min(page, total))
        start = (page - 1) * FILES_PER_PAGE
        lines = [f"`{start+i+1:>3}.` {_ext_icon(f)} `{f}` — {_size_str(f)}"
                 for i, f in enumerate(files[start:start + FILES_PER_PAGE])]
        embed = discord.Embed(title=f"🎵 ミュージックファイル（{len(files)}件）",
                              description="\n".join(lines), color=discord.Color.blurple())
        embed.set_footer(text=f"ページ {page}/{total}  |  !m play <番号> で再生")
        await ctx.send(embed=embed)

    def _resolve(self, query: str) -> str | None:
        files = _scan()
        if not files: return None
        if query.isdigit():
            idx = int(query) - 1
            return files[idx] if 0 <= idx < len(files) else None
        if query in files: return query
        for f in files:
            if os.path.splitext(os.path.basename(f))[0] == query: return f
        ql = query.lower()
        for f in files:
            if ql in f.lower(): return f
        return None

    async def _get_vc(self, ctx: commands.Context, st: GuildMusicState) -> bool:
        """VC接続を確保する。成功したら True を返す。"""
        if st.is_connected(): return True
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send(embed=self._e("❌ VC未参加", "先にボイスチャンネルに参加してください。", discord.Color.red()))
            return False
        try:
            st.voice_client = await ctx.author.voice.channel.connect()
            return True
        except discord.ClientException as e:
            await ctx.send(embed=self._e("❌ VC接続エラー",
                f"`{e}`\n`!m leave` で退出後に再試行してください。", discord.Color.red()))
            return False

    @music_cmd.command(name="join")
    @commands.has_permissions(administrator=True)
    async def music_join(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if st.is_connected():
            await ctx.send(embed=self._e("⚠️ 接続済み",
                f"すでに **{st.voice_client.channel.name}** に接続しています。", discord.Color.orange())); return
        if await self._get_vc(ctx, st):
            st.text_ch = ctx.channel
            await ctx.send(embed=self._e("✅ 参加",
                f"**{st.voice_client.channel.name}** に参加しました。", discord.Color.green()))

    @music_cmd.command(name="leave", aliases=["dc"])
    @commands.has_permissions(administrator=True)
    async def music_leave(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if not st.is_connected():
            await ctx.send(embed=self._e("⚠️ 未接続", "VCに接続していません。", discord.Color.orange())); return
        ch = st.voice_client.channel.name
        if st.voice_client.is_playing(): st.voice_client.stop()
        self._cleanup_mixer(ctx.guild.id)
        await st.voice_client.disconnect()
        st.voice_client = None; st.current = None; st.queue.clear()
        await ctx.send(embed=self._e("👋 退出", f"**{ch}** から退出しました。", discord.Color.dark_gray()))

    @music_cmd.command(name="play", aliases=["p"])
    @commands.has_permissions(administrator=True)
    async def music_play(self, ctx: commands.Context, *, query: str = None) -> None:
        if query is None: await self.music_list(ctx); return
        rel = self._resolve(query)
        if not rel:
            await ctx.send(embed=self._e("❌ ファイルなし",
                f"`{query}` に一致するファイルがありません。`!m list` で確認してください。",
                discord.Color.red())); return
        st = self._st(ctx.guild.id)
        if not await self._get_vc(ctx, st): return
        st.text_ch = ctx.channel
        if st.voice_client.is_playing() or st.voice_client.is_paused():
            st.queue.insert(0, rel); st.voice_client.stop()
        else:
            await self._start(st, rel, ctx.guild.id)

    @music_cmd.command(name="add", aliases=["a"])
    @commands.has_permissions(administrator=True)
    async def music_add(self, ctx: commands.Context, *, query: str) -> None:
        rel = self._resolve(query)
        if not rel:
            await ctx.send(embed=self._e("❌ ファイルなし",
                f"`{query}` に一致するファイルがありません。", discord.Color.red())); return
        st = self._st(ctx.guild.id)
        if not await self._get_vc(ctx, st): return
        st.queue.append(rel)
        if not st.is_playing():
            st.text_ch = ctx.channel
            await self._start(st, st.queue.pop(0), ctx.guild.id)
        else:
            await ctx.send(embed=discord.Embed(
                title="➕ キューに追加",
                description=f"{_ext_icon(rel)} `{rel}`\nキュー内: {len(st.queue)}曲目",
                color=discord.Color.blurple()))

    @music_cmd.command(name="queue", aliases=["q"])
    @commands.has_permissions(administrator=True)
    async def music_queue(self, ctx: commands.Context, page: int = 1) -> None:
        st    = self._st(ctx.guild.id)
        total = max(1, -(-len(st.queue) // QUEUE_PER_PAGE))
        page  = max(1, min(page, total))
        start = (page - 1) * QUEUE_PER_PAGE
        chunk = st.queue[start:start + QUEUE_PER_PAGE]
        embed = discord.Embed(title="🎵 再生キュー", color=discord.Color.blurple())
        now   = f"▶️ **再生中:** `{st.current}`" if st.current else "▶️ 再生中: なし"
        lines = [f"`{start+i+1}.` {_ext_icon(f)} `{f}`" for i, f in enumerate(chunk)]
        embed.description = f"{now}\n\n" + ("\n".join(lines) if lines else "キューは空です。")
        embed.add_field(name="合計", value=f"{len(st.queue)}曲", inline=True)
        embed.add_field(name="ループ",
            value={"off":"❌","track":"🔂","queue":"🔁"}[st.loop], inline=True)
        embed.set_footer(text=f"ページ {page}/{total}")
        await ctx.send(embed=embed)

    @music_cmd.command(name="np", aliases=["nowplaying"])
    @commands.has_permissions(administrator=True)
    async def music_np(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if not st.current:
            await ctx.send(embed=self._e("⏹ 再生中なし", "現在再生中の曲はありません。", discord.Color.dark_gray())); return
        state = "⏸ 一時停止中" if (st.voice_client and st.voice_client.is_paused()) else "▶️ 再生中"
        embed = discord.Embed(title=state, description=f"{_ext_icon(st.current)} `{st.current}`",
                              color=discord.Color.green())
        embed.add_field(name="音量", value=f"{round(st.volume*100)}%", inline=True)
        embed.add_field(name="ループ", value={"off":"❌","track":"🔂","queue":"🔁"}[st.loop], inline=True)
        embed.add_field(name="キュー残り", value=f"{len(st.queue)}曲", inline=True)
        if _HAS_MIXER and st.mixer:
            tts = f"{'✅ 有効' if st.duck_enabled else '❌ 無効'}"
            embed.add_field(name="🎙 TTS同時再生", value=tts, inline=True)
        await ctx.send(embed=embed)

    @music_cmd.command(name="skip", aliases=["s"])
    @commands.has_permissions(administrator=True)
    async def music_skip(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if not st.is_playing():
            await ctx.send(embed=self._e("⚠️ 再生中なし", "スキップする曲がありません。", discord.Color.orange())); return
        prev_loop = st.loop
        if st.loop == "track": st.loop = "off"
        st.voice_client.stop()
        st.loop = prev_loop
        await ctx.send(embed=self._e("⏭ スキップ", f"`{st.current}` をスキップしました。", discord.Color.blurple()))

    @music_cmd.command(name="stop")
    @commands.has_permissions(administrator=True)
    async def music_stop(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if not st.is_connected():
            await ctx.send(embed=self._e("⚠️ 未接続", "VCに接続していません。", discord.Color.orange())); return
        st.queue.clear(); st.loop = "off"
        if st.voice_client.is_playing() or st.voice_client.is_paused():
            st.voice_client.stop()
        self._cleanup_mixer(ctx.guild.id)
        st.current = None
        await ctx.send(embed=self._e("⏹ 停止", "再生を停止してキューをクリアしました。", discord.Color.dark_gray()))

    @music_cmd.command(name="pause")
    @commands.has_permissions(administrator=True)
    async def music_pause(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if not st.voice_client or not st.voice_client.is_playing():
            await ctx.send(embed=self._e("⚠️ 再生中なし", "再生中の曲がありません。", discord.Color.orange())); return
        st.voice_client.pause()
        await ctx.send(embed=self._e("⏸ 一時停止", f"`{st.current}` を一時停止しました。", discord.Color.orange()))

    @music_cmd.command(name="resume", aliases=["r"])
    @commands.has_permissions(administrator=True)
    async def music_resume(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if not st.voice_client or not st.voice_client.is_paused():
            await ctx.send(embed=self._e("⚠️ 一時停止中でない", "一時停止中の曲がありません。", discord.Color.orange())); return
        st.voice_client.resume()
        await ctx.send(embed=self._e("▶️ 再開", f"`{st.current}` を再開しました。", discord.Color.green()))

    @music_cmd.command(name="volume", aliases=["vol", "v"])
    @commands.has_permissions(administrator=True)
    async def music_volume(self, ctx: commands.Context, volume: int) -> None:
        if not 0 <= volume <= 100:
            await ctx.send(embed=self._e("❌ 無効", "0〜100 の範囲で指定してください。", discord.Color.red())); return
        st      = self._st(ctx.guild.id)
        old     = round(st.volume * 100)
        st.volume = volume / 100
        if st.mixer:
            st.mixer.music_volume = st.volume
        filled  = volume // 10
        bar     = "🔊" * filled + "▪️" * (10 - filled)
        await ctx.send(embed=self._e("🔊 音量変更",
            f"**{old}%** → **{volume}%**\n`{bar}`", discord.Color.green()))

    @music_cmd.command(name="shuffle", aliases=["sh"])
    @commands.has_permissions(administrator=True)
    async def music_shuffle(self, ctx: commands.Context) -> None:
        st = self._st(ctx.guild.id)
        if not st.queue:
            await ctx.send(embed=self._e("⚠️ キューが空", "シャッフルするキューがありません。", discord.Color.orange())); return
        random.shuffle(st.queue)
        await ctx.send(embed=self._e("🔀 シャッフル", f"キュー {len(st.queue)}曲 を並び替えました。", discord.Color.blurple()))

    @music_cmd.command(name="loop", aliases=["l"])
    @commands.has_permissions(administrator=True)
    async def music_loop(self, ctx: commands.Context, mode: str = None) -> None:
        st = self._st(ctx.guild.id)
        if mode is None:
            st.loop = {"off":"track","track":"queue","queue":"off"}[st.loop]
        elif mode in ("off","track","queue"):
            st.loop = mode
        else:
            await ctx.send(embed=self._e("❌ 無効", "`off` / `track` / `queue` で指定してください。", discord.Color.red())); return
        label = {"off":"❌ OFF","track":"🔂 トラック","queue":"🔁 キュー"}[st.loop]
        await ctx.send(embed=self._e("🔁 ループ", f"**{label}**", discord.Color.blurple()))

    # ── !m duck — TTS同時再生・ダッキング設定 ─────────────────────
    @music_cmd.command(name="duck")
    @commands.has_permissions(administrator=True)
    async def music_duck(self, ctx: commands.Context, setting: str = None, value: float = None) -> None:
        """
        TTS同時再生時のダッキング設定。
          !m duck              — 現在の設定を表示
          !m duck on/off       — 有効/無効
          !m duck ratio 0.3    — 音楽の下げ率（0.0〜1.0）デフォルト0.5
          !m duck boost 2.0    — TTS音量倍率（1.0〜3.0）デフォルト1.5
        """
        if not _HAS_MIXER:
            await ctx.send(embed=self._e("❌ 非対応",
                "`audio_mixer.py` が見つかりません。`update/` フォルダを確認してください。",
                discord.Color.red())); return

        st = self._st(ctx.guild.id)

        if setting is None:
            embed = discord.Embed(title="🎙 TTS同時再生・ダッキング設定", color=discord.Color.blurple())
            embed.add_field(name="有効/無効",
                value="✅ 有効" if st.duck_enabled else "❌ 無効", inline=True)
            embed.add_field(name="音楽の下げ率 (ratio)",
                value=f"×**{st.duck_ratio}**（TTS中に音楽を {round(st.duck_ratio*100)}% に）", inline=False)
            embed.add_field(name="TTS音量倍率 (boost)",
                value=f"×**{st.tts_boost}**（TTS を {round(st.tts_boost*100)}% に）", inline=False)
            embed.add_field(name="コマンド例",
                value=(
                    "`!m duck on` — 有効化\n"
                    "`!m duck off` — 無効化\n"
                    "`!m duck ratio 0.3` — 音楽を30%まで下げる\n"
                    "`!m duck boost 2.0` — TTSを2倍に上げる"
                ), inline=False)
            await ctx.send(embed=embed); return

        s = setting.lower()
        if s in ("on", "off"):
            st.duck_enabled = s == "on"
            if st.mixer: st.mixer.duck_enabled = st.duck_enabled
            await ctx.send(embed=self._e("🎙 ダッキング設定",
                f"TTS同時再生時のダッキングを **{'有効' if st.duck_enabled else '無効'}** にしました。",
                discord.Color.green()))

        elif s == "ratio":
            if value is None or not 0.0 <= value <= 1.0:
                await ctx.send(embed=self._e("❌ 無効", "`!m duck ratio <0.0〜1.0>`\n例: `!m duck ratio 0.3`（音楽を30%に）",
                    discord.Color.red())); return
            st.duck_ratio = value
            if st.mixer: st.mixer.duck_ratio = value
            await ctx.send(embed=self._e("🎙 音楽の下げ率を変更",
                f"TTS再生中に音楽を **×{value}**（{round(value*100)}%）に下げます。\n"
                f"例: 音量50% → TTS中は {round(50*value)}%",
                discord.Color.green()))

        elif s == "boost":
            if value is None or not 1.0 <= value <= 3.0:
                await ctx.send(embed=self._e("❌ 無効", "`!m duck boost <1.0〜3.0>`\n例: `!m duck boost 2.0`（TTS音量2倍）",
                    discord.Color.red())); return
            st.tts_boost = value
            if st.mixer: st.mixer.tts_boost = value
            await ctx.send(embed=self._e("🎙 TTS音量倍率を変更",
                f"TTS再生中の音量を **×{value}**（{round(value*100)}%）に上げます。",
                discord.Color.green()))
        else:
            await ctx.send(embed=self._e("❌ 引数エラー",
                "`!m duck [on/off/ratio/boost]`", discord.Color.red()))

    @music_cmd.error
    async def music_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingPermissions):
            await ctx.send(embed=self._e("🔒 権限エラー", "管理者権限が必要です。", discord.Color.red()))
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(embed=self._e("❌ 引数エラー", "`!m` でヘルプを確認してください。", discord.Color.red()))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MusicPlayer(bot))
    os.makedirs(MUSIC_DIR, exist_ok=True)
    mixer_status = "✅ TTS同時再生対応" if _HAS_MIXER else "⚠️ audio_mixer.py 未検出"
    print(f"[Music] ミュージックプレイヤー v2 を読み込みました（{mixer_status}、musicフォルダ: {len(_scan())}件）")