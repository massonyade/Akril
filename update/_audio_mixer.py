"""
Akril — 音声ミキサー (audio_mixer.py)

音楽プレイヤーと読み上げTTSの音声をフレーム単位でリアルタイム混合する。
music_player.py と voicevox_tts.py が共通でインポートして使用する。

TTS再生中の動作（duck_enabled=True の場合）:
  音楽音量 → 現在の音量 × duck_ratio（デフォルト0.5 = 半分）
  TTS音量  → 通常音量 × tts_boost（デフォルト1.5 = 1.5倍）
"""
from __future__ import annotations

import io
import wave
from collections import deque
from typing import Deque

import discord
import numpy as np

# Discord の1フレーム = 960 samples × 2ch × 2bytes = 3840 bytes
FRAME_SAMPLES = 960
CHANNELS      = 2
SAMPLE_SIZE   = 2
FRAME_SIZE    = FRAME_SAMPLES * CHANNELS * SAMPLE_SIZE   # 3840

# サーバーIDをキーにした mixer レジストリ（両Cogから参照）
_registry: dict[int, "GuildAudioMixer"] = {}

# 音楽コマンドを実行したチャンネルID（音楽終了後もTTSが参照できるよう永続化）
_last_channel: dict[int, int] = {}


def get_mixer(guild_id: int) -> "GuildAudioMixer | None":
    return _registry.get(guild_id)

def register_mixer(guild_id: int, mixer: "GuildAudioMixer") -> None:
    _registry[guild_id] = mixer

def unregister_mixer(guild_id: int) -> None:
    _registry.pop(guild_id, None)

def set_last_channel(guild_id: int, channel_id: int) -> None:
    """音楽コマンドを実行したチャンネルIDを保存する"""
    _last_channel[guild_id] = channel_id

def get_last_channel(guild_id: int) -> int | None:
    """最後に音楽コマンドを実行したチャンネルIDを返す"""
    return _last_channel.get(guild_id)


# ── WAV → 48kHz ステレオ 16bit PCM フレームリスト変換 ─────────────
def wav_to_pcm_frames(wav_bytes: bytes) -> list[bytes]:
    """
    VOICEVOX WAV（24000Hz モノ 16bit）を
    Discord 用 PCM（48000Hz ステレオ 16bit）のフレームリストに変換する。
    CPU負荷を考慮し numpy で高速処理。
    """
    with wave.open(io.BytesIO(wav_bytes)) as wf:
        n_ch        = wf.getnchannels()
        sample_rate = wf.getframerate()
        raw         = wf.readframes(wf.getnframes())

    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32)

    # ── リサンプリング（24000Hz → 48000Hz）──
    if sample_rate != 48000:
        out_len = int(len(samples) * 48000 / sample_rate)
        src_idx = np.linspace(0, len(samples) - 1, out_len)
        lo      = np.floor(src_idx).astype(np.int64)
        hi      = np.clip(lo + 1, 0, len(samples) - 1)
        frac    = (src_idx - lo).astype(np.float32)
        samples = samples[lo] * (1.0 - frac) + samples[hi] * frac

    # ── モノ → ステレオ（チャンネル複製）──
    if n_ch == 1:
        # [s0, s1, s2, ...] → [s0, s0, s1, s1, ...]（インタリーブステレオ）
        stereo = np.repeat(samples, 2)
    else:
        stereo = samples

    pcm = np.clip(stereo, -32768, 32767).astype(np.int16).tobytes()

    # FRAME_SIZE バイトごとに分割（最後のフレームはゼロパディング）
    frames: list[bytes] = []
    for i in range(0, len(pcm), FRAME_SIZE):
        frame = pcm[i:i + FRAME_SIZE]
        if len(frame) < FRAME_SIZE:
            frame = frame + b"\x00" * (FRAME_SIZE - len(frame))
        frames.append(frame)

    return frames


# ══════════════════════════════════════════════════════════════════
# GuildAudioMixer — 音楽 + TTS をフレーム単位でリアルタイム混合
# ══════════════════════════════════════════════════════════════════
class GuildAudioMixer(discord.AudioSource):
    """
    VoiceClient.play() に渡す AudioSource。
    read() が呼ばれるたびに音楽フレームと TTS フレームを混合して返す。
    """

    def __init__(
        self,
        music_source: discord.AudioSource,
        music_volume: float = 0.5,
        duck_enabled: bool  = True,
        duck_ratio:   float = 0.5,    # TTS中に音楽をこの比率まで下げる
        tts_boost:    float = 1.5,    # TTS音量の倍率
    ) -> None:
        self._music_src  = music_source
        self._music_vol  = max(0.0, min(2.0, music_volume))
        self._tts_frames: Deque[bytes] = deque()
        self.duck_enabled = duck_enabled
        self.duck_ratio   = max(0.0, min(1.0, duck_ratio))
        self.tts_boost    = max(1.0, min(3.0, tts_boost))
        self.text_channel_id: int | None = None

    # ── プロパティ ────────────────────────────────────────────────
    @property
    def music_volume(self) -> float:
        return self._music_vol

    @music_volume.setter
    def music_volume(self, v: float) -> None:
        self._music_vol = max(0.0, min(2.0, v))

    def push_tts_frame(self, frame: bytes) -> None:
        """TTS の PCM フレームをキューに追加する（voicevox_tts.py から呼ぶ）"""
        self._tts_frames.append(frame)

    @property
    def tts_pending(self) -> int:
        return len(self._tts_frames)

    # ── read() — Discord が 20ms ごとに呼び出す ──────────────────
    def read(self) -> bytes:
        music_data = self._music_src.read()
        tts_data   = self._tts_frames.popleft() if self._tts_frames else None
        tts_active = tts_data is not None

        # 音楽が終了かつ TTS も空 → 再生終了シグナル
        if not music_data and not tts_active:
            return b""

        # ── ダッキング音量の計算 ──
        if tts_active and self.duck_enabled:
            m_vol = self._music_vol * self.duck_ratio
            t_vol = self.tts_boost
        else:
            m_vol = self._music_vol
            t_vol = 1.0

        # ── 音楽配列 ──
        if music_data and len(music_data) == FRAME_SIZE:
            music_arr = np.frombuffer(music_data, dtype=np.int16).astype(np.float32) * m_vol
        else:
            music_arr = np.zeros(FRAME_SAMPLES * CHANNELS, dtype=np.float32)

        # ── TTS配列 ──
        if tts_active and len(tts_data) == FRAME_SIZE:
            tts_arr = np.frombuffer(tts_data, dtype=np.int16).astype(np.float32) * t_vol
            mixed   = np.clip(music_arr + tts_arr, -32768, 32767)
        else:
            mixed = np.clip(music_arr, -32768, 32767)

        return mixed.astype(np.int16).tobytes()

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self._music_src.cleanup()
        self._tts_frames.clear()