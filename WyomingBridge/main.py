#!/usr/bin/env python3
"""Lightweight Wyoming STT + TTS bridge for Aiursoft AsrApi (WhisperX) and ReporterTTS."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import logging
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Any, Callable

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
LOG = logging.getLogger("wyoming-bridge")

WYOMING_VERSION = "1.5.4"
DEFAULT_LANGUAGES = ["zh", "zh-CN", "zh-TW", "en", "en-US"]
DEFAULT_STT_LANGUAGES = ["zh", "zh-CN", "zh-TW", "en", "en-US", "ja", "ko"]
AUDIO_CHUNK_BYTES = 4096
MAX_HEADER_BYTES = 1024 * 1024
MAX_DATA_BYTES = 4 * 1024 * 1024

_ENTITY_ID_RE = re.compile(
    r"\b(?:light|switch|climate|cover|sensor|binary_sensor|fan|humidifier|"
    r"media_player|vacuum|water_heater|button|number|select|text|camera|"
    r"device_tracker|remote|scene|script|automation)\.[a-z0-9_]+\b",
    re.IGNORECASE,
)


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return max(minimum, int(raw.strip()))


def env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return max(minimum, float(raw.strip()))


def normalize_whisper_language(language: str | None, default: str = "zh") -> str | None:
    """Normalize BCP-47 tags such as zh-CN / en-US to Whisper ISO-639-1 codes."""
    raw = (language or "").strip()
    if not raw:
        raw = (default or "").strip()
    if not raw or raw.lower() == "auto":
        return None
    primary = raw.replace("_", "-").split("-", 1)[0].strip().lower()
    if not primary:
        return None
    if primary == "yue":
        return "zh"
    return primary


def clean_text_for_tts(text: str, max_chars: int = 800) -> str:
    """Strip Markdown and machine identifiers for natural spoken output."""
    cleaned = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"[（(]\s*" + _ENTITY_ID_RE.pattern + r"\s*[)）]", "", cleaned, flags=re.IGNORECASE)
    cleaned = _ENTITY_ID_RE.sub("", cleaned)
    cleaned = re.sub(r"\*\*|__|~~", "", cleaned)
    cleaned = re.sub(r"[*_~#>|]+", " ", cleaned)
    cleaned = re.sub(r"(?m)^\s*[-•]\s+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip("，。；,; ") + "。"
    return cleaned


_MATCHA_WORD_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bwi-?fi\b", re.IGNORECASE), "无线网"),
    (re.compile(r"\bpir\b", re.IGNORECASE), "红外"),
    (re.compile(r"\bcici\b", re.IGNORECASE), "西西"),
    (re.compile(r"\banduin\b", re.IGNORECASE), "安度因"),
    (re.compile(r"\bhome\s+assistant\b", re.IGNORECASE), "家庭助手"),
    (re.compile(r"\busb-?c\b", re.IGNORECASE), "Type C"),
    (re.compile(r"\bcpu\b", re.IGNORECASE), "处理器"),
    (re.compile(r"\bgpu\b", re.IGNORECASE), "显卡"),
    (re.compile(r"°\s*C\b", re.IGNORECASE), "摄氏度"),
    (re.compile(r"°\s*F\b", re.IGNORECASE), "华氏度"),
]


_MATCHA_ACRONYM_SPACED: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bPR\b"), "P R"),
    (re.compile(r"\bOTA\b"), "O T A"),
    (re.compile(r"\bSSH\b"), "S S H"),
    (re.compile(r"\bAPI\b"), "A P I"),
    (re.compile(r"\bTTS\b"), "T T S"),
    (re.compile(r"\bSTT\b"), "S T T"),
    (re.compile(r"\bNAS\b"), "N A S"),
    (re.compile(r"\bDNS\b"), "D N S"),
    (re.compile(r"\bVPN\b"), "V P N"),
    (re.compile(r"\bRAM\b"), "R A M"),
    (re.compile(r"\bSSD\b"), "S S D"),
]


def normalize_text_for_matcha(text: str) -> str:
    """Replace common OOV acronyms/camelCase names so Matcha-Icefall zh-en reads cleanly without skipping words."""
    out = text
    for pattern, repl in _MATCHA_WORD_REPLACEMENTS:
        out = pattern.sub(repl, out)
    # Split camelCase / PascalCase compounds (e.g. ProArt -> Pro Art, GitHub -> Git Hub) to avoid lexicon OOV skips
    out = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", out)
    out = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", out)
    # Add space between CJK and Latin letters
    out = re.sub(r"([\u4e00-\u9fff])([A-Za-z])", r"\1 \2", out)
    out = re.sub(r"([A-Za-z])([\u4e00-\u9fff])", r"\1 \2", out)
    for pattern, repl in _MATCHA_ACRONYM_SPACED:
        out = pattern.sub(repl, out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def resample_pcm16_mono(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample 16-bit signed mono PCM to dst_rate (uses ffmpeg when available, linear interpolation fallback)."""
    if not pcm or src_rate <= 0 or dst_rate <= 0 or src_rate == dst_rate:
        return pcm
    if shutil.which("ffmpeg"):
        proc = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "s16le",
                "-ar",
                str(src_rate),
                "-ac",
                "1",
                "-i",
                "pipe:0",
                "-f",
                "s16le",
                "-ar",
                str(dst_rate),
                "-ac",
                "1",
                "pipe:1",
            ],
            input=pcm,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    # Pure-Python linear interpolation fallback (guarantees deterministic behavior in minimal test envs)
    n_in = len(pcm) // 2
    if n_in == 0:
        return b""
    samples = struct.unpack(f"<{n_in}h", pcm[: n_in * 2])
    n_out = max(1, int(round(n_in * dst_rate / src_rate)))
    ratio = (n_in - 1) / max(n_out - 1, 1) if n_in > 1 else 0.0
    out_samples: list[int] = []
    for i in range(n_out):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        s0 = samples[idx]
        s1 = samples[idx + 1] if idx + 1 < n_in else s0
        val = int(round(s0 + (s1 - s0) * frac))
        out_samples.append(max(-32768, min(32767, val)))
    return struct.pack(f"<{len(out_samples)}h", *out_samples)


def decode_mp3_to_pcm16_mono_sync(mp3_bytes: bytes, dst_rate: int = 24000) -> bytes:
    """Decode MP3 audio bytes to 16-bit signed mono PCM at dst_rate via ffmpeg."""
    if not mp3_bytes:
        return b""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "mp3",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-ar",
            str(dst_rate),
            "-ac",
            "1",
            "pipe:1",
        ],
        input=mp3_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg mp3 decode failed ({proc.returncode}): {err}")
    return proc.stdout


def split_sentences_for_streaming(text: str, max_segment_chars: int = 80) -> list[str]:
    """Split text on natural punctuation boundaries for low-latency sentence streaming."""
    if not text or not text.strip():
        return []
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;\n])", text) if p and p.strip()]
    segments: list[str] = []
    for part in parts:
        if len(part) <= max_segment_chars:
            segments.append(part)
        else:
            subparts = [s.strip() for s in re.split(r"(?<=[，,])", part) if s and s.strip()]
            buf = ""
            for s in subparts:
                if buf and len(buf) + len(s) > max_segment_chars:
                    segments.append(buf)
                    buf = s
                else:
                    buf += s
            if buf:
                segments.append(buf)
    return segments


def pcm_to_wav_bytes(pcm: bytes, rate: int, width: int, channels: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def wav_bytes_to_pcm(wav_data: bytes) -> tuple[int, int, int, bytes]:
    with wave.open(io.BytesIO(wav_data), "rb") as wf:
        rate = wf.getframerate()
        width = wf.getsampwidth()
        channels = wf.getnchannels()
        pcm = wf.readframes(wf.getnframes())
    return rate, width, channels, pcm


def build_multipart_form(
    fields: list[tuple[str, str]],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "audio/wav",
) -> tuple[bytes, str]:
    boundary = f"----WyomingBridge{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    chunks.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


@dataclasses.dataclass
class WyomingEvent:
    type: str
    data: dict[str, Any] = dataclasses.field(default_factory=dict)
    payload: bytes | None = None


async def read_wyoming_event(reader: asyncio.StreamReader) -> WyomingEvent | None:
    try:
        header_line = await reader.readline()
    except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
        return None
    if not header_line:
        return None
    if len(header_line) > MAX_HEADER_BYTES:
        raise ValueError("Wyoming header line exceeds size limit")

    header = json.loads(header_line.decode("utf-8"))
    event_type = str(header["type"])
    data: dict[str, Any] = dict(header.get("data") or {})

    data_length = int(header.get("data_length") or 0)
    if data_length < 0 or data_length > MAX_DATA_BYTES:
        raise ValueError(f"Invalid Wyoming data_length: {data_length}")
    if data_length > 0:
        raw_data = await reader.readexactly(data_length)
        extra_data = json.loads(raw_data.decode("utf-8"))
        if isinstance(extra_data, dict):
            data.update(extra_data)

    payload_length = int(header.get("payload_length") or 0)
    if payload_length < 0 or payload_length > 64 * 1024 * 1024:
        raise ValueError(f"Invalid Wyoming payload_length: {payload_length}")
    payload: bytes | None = None
    if payload_length > 0:
        payload = await reader.readexactly(payload_length)

    return WyomingEvent(type=event_type, data=data, payload=payload)


async def write_wyoming_event(writer: asyncio.StreamWriter, event: WyomingEvent) -> None:
    header: dict[str, Any] = {"type": event.type, "version": WYOMING_VERSION}
    data_bytes = b""
    if event.data:
        data_bytes = json.dumps(event.data, ensure_ascii=False).encode("utf-8")
        header["data_length"] = len(data_bytes)
    if event.payload:
        header["payload_length"] = len(event.payload)

    line = (json.dumps(header, ensure_ascii=False) + "\n").encode("utf-8")
    writer.write(line)
    if data_bytes:
        writer.write(data_bytes)
    if event.payload:
        writer.write(event.payload)
    await writer.drain()


@dataclasses.dataclass
class BridgeConfig:
    host: str = "0.0.0.0"
    port: int = 10400

    stt_base_url: str = ""
    stt_api_token: str = ""
    stt_model: str = "whisperx"
    stt_level: str = "large-v3"
    stt_default_language: str = "zh"
    stt_timeout_seconds: float = 60.0
    stt_max_audio_bytes: int = 32 * 1024 * 1024
    stt_attribution_url: str = "https://stt.aiursoft.com"

    tts_base_url: str = ""
    tts_api_token: str = ""
    tts_default_voice: str = "default"
    tts_speech_rate: float = 1.15
    tts_timeout_seconds: float = 90.0
    tts_voice_cache_seconds: float = 60.0
    tts_clean_markdown: bool = True
    tts_max_chars: int = 800
    tts_attribution_url: str = "https://tts.aiursoft.com"

    local_tts_model_dir: str = ""
    local_tts_vocoder: str = ""
    local_tts_voice_name: str = "matcha-zh-en"
    local_tts_threads: int = 4
    local_tts_speed: float = 1.08

    edge_tts_enabled: bool = False
    edge_tts_voice_name: str = "edge-xiaoyi"
    edge_tts_ms_voice: str = "zh-CN-XiaoyiNeural"
    edge_tts_rate: str = "+6%"
    edge_tts_first_chunk_timeout_seconds: float = 4.0
    edge_tts_total_timeout_seconds: float = 10.0
    edge_tts_cooldown_seconds: float = 14400.0

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        return cls(
            host=os.environ.get("WYOMING_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=env_int("WYOMING_PORT", 10400, minimum=1),
            stt_base_url=os.environ.get("STT_BASE_URL", "").strip().rstrip("/"),
            stt_api_token=os.environ.get("STT_API_TOKEN", "").strip(),
            stt_model=os.environ.get("STT_MODEL", "whisperx").strip() or "whisperx",
            stt_level=os.environ.get("STT_LEVEL", "large-v3").strip() or "large-v3",
            stt_default_language=os.environ.get("STT_DEFAULT_LANGUAGE", "zh").strip(),
            stt_timeout_seconds=env_float("STT_TIMEOUT_SECONDS", 60.0, minimum=1.0),
            stt_max_audio_bytes=env_int("STT_MAX_AUDIO_BYTES", 32 * 1024 * 1024, minimum=1024),
            stt_attribution_url=os.environ.get("STT_ATTRIBUTION_URL", "https://stt.aiursoft.com").strip(),
            tts_base_url=os.environ.get("TTS_BASE_URL", "").strip().rstrip("/"),
            tts_api_token=os.environ.get("TTS_API_TOKEN", "").strip(),
            tts_default_voice=os.environ.get("TTS_DEFAULT_VOICE", "default").strip() or "default",
            tts_speech_rate=env_float("TTS_SPEECH_RATE", 1.15, minimum=0.5),
            tts_timeout_seconds=env_float("TTS_TIMEOUT_SECONDS", 90.0, minimum=1.0),
            tts_voice_cache_seconds=env_float("TTS_VOICE_CACHE_SECONDS", 60.0, minimum=0.0),
            tts_clean_markdown=env_bool("TTS_CLEAN_MARKDOWN", True),
            tts_max_chars=env_int("TTS_MAX_CHARS", 800, minimum=1),
            tts_attribution_url=os.environ.get("TTS_ATTRIBUTION_URL", "https://tts.aiursoft.com").strip(),
            local_tts_model_dir=os.environ.get("LOCAL_TTS_MODEL_DIR", "").strip(),
            local_tts_vocoder=os.environ.get("LOCAL_TTS_VOCODER", "").strip(),
            local_tts_voice_name=os.environ.get("LOCAL_TTS_VOICE_NAME", "matcha-zh-en").strip() or "matcha-zh-en",
            local_tts_threads=env_int("LOCAL_TTS_THREADS", 4, minimum=1),
            local_tts_speed=env_float("LOCAL_TTS_SPEED", 1.08, minimum=0.5),
            edge_tts_enabled=env_bool("EDGE_TTS_ENABLED", False),
            edge_tts_voice_name=os.environ.get("EDGE_TTS_VOICE_NAME", "edge-xiaoyi").strip() or "edge-xiaoyi",
            edge_tts_ms_voice=os.environ.get("EDGE_TTS_MS_VOICE", "zh-CN-XiaoyiNeural").strip()
            or "zh-CN-XiaoyiNeural",
            edge_tts_rate=os.environ.get("EDGE_TTS_RATE", "+6%").strip() or "+6%",
            edge_tts_first_chunk_timeout_seconds=env_float(
                "EDGE_TTS_FIRST_CHUNK_TIMEOUT_SECONDS", 4.0, minimum=0.5
            ),
            edge_tts_total_timeout_seconds=env_float("EDGE_TTS_TOTAL_TIMEOUT_SECONDS", 10.0, minimum=1.0),
            edge_tts_cooldown_seconds=env_float("EDGE_TTS_COOLDOWN_SECONDS", 14400.0, minimum=1.0),
        )


class LocalMatchaTts:
    """In-process 0-VRAM sherpa-onnx Matcha-Icefall zh-en TTS engine."""

    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        self.voice_name = cfg.local_tts_voice_name
        self.sample_rate = 16000
        self._lock = threading.Lock()
        self._tts: Any = None
        self._np: Any = None
        self.available = False
        self._load()

    def _load(self) -> None:
        if not self.cfg.local_tts_model_dir or not self.cfg.local_tts_vocoder:
            return
        model_dir = Path(self.cfg.local_tts_model_dir)
        vocoder = Path(self.cfg.local_tts_vocoder)
        if not model_dir.is_dir() or not vocoder.is_file():
            LOG.warning("Local Matcha TTS files missing (%s, %s); skipping local TTS", model_dir, vocoder)
            return
        try:
            import numpy as np  # type: ignore[import-not-found]
            import sherpa_onnx  # type: ignore[import-not-found]
        except ImportError as exc:
            LOG.warning("Local Matcha TTS dependencies unavailable (%s); skipping local TTS", exc)
            return

        t0 = time.monotonic()
        tts_cfg = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                matcha=sherpa_onnx.OfflineTtsMatchaModelConfig(
                    acoustic_model=str(model_dir / "model-steps-3.onnx"),
                    vocoder=str(vocoder),
                    lexicon=str(model_dir / "lexicon.txt"),
                    tokens=str(model_dir / "tokens.txt"),
                    data_dir=str(model_dir / "espeak-ng-data"),
                    dict_dir=str(model_dir / "dict"),
                ),
                provider="cpu",
                num_threads=self.cfg.local_tts_threads,
                debug=False,
            ),
            rule_fsts=f"{model_dir}/phone-zh.fst,{model_dir}/date-zh.fst,{model_dir}/number-zh.fst",
            max_num_sentences=1,
        )
        self._tts = sherpa_onnx.OfflineTts(tts_cfg)
        self._np = np
        self.sample_rate = int(self._tts.sample_rate)
        # Warm up ONNX runtime so first user utterance is instant
        _ = self._tts.generate("我在。", sid=0, speed=self.cfg.local_tts_speed)
        self.available = True
        LOG.info(
            "Local Matcha TTS ready in %.2fs (voice=%s, sr=%dHz, threads=%d)",
            time.monotonic() - t0,
            self.voice_name,
            self.sample_rate,
            self.cfg.local_tts_threads,
        )

    def synthesize_segment_pcm_sync(self, text: str) -> bytes:
        if not self.available or self._tts is None or self._np is None:
            raise RuntimeError("Local Matcha TTS is not initialized")
        normalized = normalize_text_for_matcha(text)
        if not normalized:
            return b""
        with self._lock:
            audio = self._tts.generate(normalized, sid=0, speed=self.cfg.local_tts_speed)
        samples = audio.samples
        if not samples:
            return b""
        arr = self._np.clip(self._np.array(samples, dtype=self._np.float32), -1.0, 1.0)
        return (arr * 32767.0).astype(self._np.int16).tobytes()


class EdgeTtsWithCircuitBreaker:
    """Microsoft Edge-TTS (e.g. zh-CN-XiaoyiNeural) with instant 4-hour circuit breaker to local Matcha-zh-en."""

    def __init__(
        self,
        cfg: BridgeConfig,
        fallback_local_tts: LocalMatchaTts | None = None,
        clock: Callable[[], float] | None = None,
        edge_pcm_fetcher: Any = None,
    ) -> None:
        self.cfg = cfg
        self.voice_name = cfg.edge_tts_voice_name
        self.ms_voice = cfg.edge_tts_ms_voice
        self.sample_rate = 24000
        self.fallback_local_tts = fallback_local_tts
        self._clock = clock or time.monotonic
        self._edge_pcm_fetcher = edge_pcm_fetcher
        self._edge_tts_mod: Any = None
        self._blocked_until: float = 0.0
        self._was_tripped: bool = False
        self.trip_count: int = 0
        self.available: bool = False
        self._init_provider()

    def _init_provider(self) -> None:
        if not self.cfg.edge_tts_enabled:
            return
        if self._edge_pcm_fetcher is not None:
            self.available = True
            return
        try:
            import edge_tts  # type: ignore[import-not-found]
        except ImportError as exc:
            LOG.warning("Edge-TTS requested but edge_tts package unavailable (%s); disabling", exc)
            return
        if not shutil.which("ffmpeg"):
            LOG.warning("Edge-TTS requested but ffmpeg binary unavailable; disabling")
            return
        self._edge_tts_mod = edge_tts
        self.available = True
        LOG.info(
            "Edge-TTS ready (voice=%s -> %s, rate=%s, first_timeout=%.1fs, cooldown=%.1fh, fallback=%s)",
            self.voice_name,
            self.ms_voice,
            self.cfg.edge_tts_rate,
            self.cfg.edge_tts_first_chunk_timeout_seconds,
            self.cfg.edge_tts_cooldown_seconds / 3600.0,
            self.fallback_local_tts.voice_name
            if (self.fallback_local_tts and self.fallback_local_tts.available)
            else "none",
        )

    def is_blocked(self) -> bool:
        return self._clock() < self._blocked_until

    def remaining_cooldown_seconds(self) -> float:
        return max(0.0, self._blocked_until - self._clock())

    def _trip(self, reason: str) -> None:
        now = self._clock()
        self._blocked_until = now + self.cfg.edge_tts_cooldown_seconds
        self._was_tripped = True
        self.trip_count += 1
        fallback_name = (
            self.fallback_local_tts.voice_name
            if (self.fallback_local_tts and self.fallback_local_tts.available)
            else "none"
        )
        LOG.warning(
            "Edge-TTS failed (%s); circuit breaker OPEN for %.1fh (trip #%d) -> falling back to local %s",
            reason,
            self.cfg.edge_tts_cooldown_seconds / 3600.0,
            self.trip_count,
            fallback_name,
        )

    async def _fetch_edge_pcm_24k(self, text: str) -> bytes:
        if self._edge_pcm_fetcher is not None:
            res = self._edge_pcm_fetcher(text)
            if asyncio.iscoroutine(res):
                return await asyncio.wait_for(res, timeout=self.cfg.edge_tts_total_timeout_seconds)
            return res

        assert self._edge_tts_mod is not None
        comm = self._edge_tts_mod.Communicate(text, self.ms_voice, rate=self.cfg.edge_tts_rate)
        mp3_buf = bytearray()
        deadline = self._clock() + self.cfg.edge_tts_total_timeout_seconds
        stream_iter = comm.stream().__aiter__()
        got_first_audio = False
        try:
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise TimeoutError(f"Edge-TTS exceeded total timeout {self.cfg.edge_tts_total_timeout_seconds:.1f}s")
                step_timeout = (
                    min(remaining, self.cfg.edge_tts_first_chunk_timeout_seconds)
                    if not got_first_audio
                    else remaining
                )
                try:
                    chunk = await asyncio.wait_for(stream_iter.__anext__(), timeout=step_timeout)
                except StopAsyncIteration:
                    break
                if chunk.get("type") == "audio" and chunk.get("data"):
                    got_first_audio = True
                    mp3_buf.extend(chunk["data"])
        finally:
            aclose = getattr(stream_iter, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

        if not mp3_buf:
            raise RuntimeError("Edge-TTS returned empty audio stream")
        return await asyncio.to_thread(decode_mp3_to_pcm16_mono_sync, bytes(mp3_buf), self.sample_rate)

    async def _fallback_pcm_24k(self, text: str) -> bytes:
        if not self.fallback_local_tts or not self.fallback_local_tts.available:
            raise RuntimeError("Edge-TTS failed and no local fallback TTS is available")
        pcm_local = await asyncio.to_thread(self.fallback_local_tts.synthesize_segment_pcm_sync, text)
        if not pcm_local:
            return b""
        if self.fallback_local_tts.sample_rate == self.sample_rate:
            return pcm_local
        return await asyncio.to_thread(
            resample_pcm16_mono,
            pcm_local,
            self.fallback_local_tts.sample_rate,
            self.sample_rate,
        )

    async def synthesize_segment_pcm(self, text: str) -> tuple[bytes, str]:
        """Return (24kHz mono s16le PCM, engine_used) with instant 4-hour circuit breaker fallback."""
        if not text or not text.strip():
            return b"", "empty"

        if self.is_blocked():
            return await self._fallback_pcm_24k(text), "matcha-fallback"

        try:
            pcm = await self._fetch_edge_pcm_24k(text)
            if not pcm:
                raise RuntimeError("Edge-TTS decoded to empty PCM")
            if self._was_tripped:
                LOG.info("Edge-TTS probe succeeded after cooldown; circuit breaker CLOSED")
                self._was_tripped = False
            return pcm, "edge-tts"
        except Exception as exc:
            self._trip(f"{type(exc).__name__}: {exc}")
            if self.fallback_local_tts and self.fallback_local_tts.available:
                return await self._fallback_pcm_24k(text), "matcha-fallback"
            raise


class UpstreamClients:
    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        self._voices_cache: list[str] = []
        self._voices_fetched_at: float = 0.0

    def _auth_headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"} if token else {}

    def list_tts_voices_sync(self) -> list[str]:
        if not self.cfg.tts_base_url:
            return []
        now = time.monotonic()
        if (
            self._voices_cache
            and self.cfg.tts_voice_cache_seconds > 0
            and (now - self._voices_fetched_at) < self.cfg.tts_voice_cache_seconds
        ):
            return list(self._voices_cache)

        url = f"{self.cfg.tts_base_url}/api/voices"
        req = urllib.request.Request(url, headers=self._auth_headers(self.cfg.tts_api_token), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            names = [
                str(item["name"]).strip()
                for item in raw
                if isinstance(item, dict) and str(item.get("name", "")).strip()
            ]
            if names:
                self._voices_cache = names
                self._voices_fetched_at = now
                return list(names)
        except Exception as exc:
            LOG.warning("Failed to fetch ReporterTTS voices from %s: %s", url, exc)

        if self._voices_cache:
            return list(self._voices_cache)
        return [self.cfg.tts_default_voice]

    def transcribe_wav_sync(self, wav_bytes: bytes, language: str | None) -> str:
        if not self.cfg.stt_base_url:
            raise RuntimeError("STT_BASE_URL is not configured")
        norm_lang = normalize_whisper_language(language, default=self.cfg.stt_default_language)
        fields: list[tuple[str, str]] = [
            ("model", self.cfg.stt_model),
            ("level", self.cfg.stt_level),
            ("response_format", "json"),
        ]
        if norm_lang:
            fields.append(("language", norm_lang))

        body, content_type = build_multipart_form(
            fields=fields,
            file_field="file",
            filename="audio.wav",
            file_bytes=wav_bytes,
            content_type="audio/wav",
        )
        headers = {
            "Content-Type": content_type,
            **self._auth_headers(self.cfg.stt_api_token),
        }
        url = f"{self.cfg.stt_base_url}/v1/audio/transcriptions"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.cfg.stt_timeout_seconds) as resp:
            payload = resp.read().decode("utf-8", errors="replace")

        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                return str(parsed.get("text") or "").strip()
        except json.JSONDecodeError:
            pass
        return payload.strip()

    def synthesize_wav_sync(self, text: str, voice_name: str | None) -> bytes:
        if not self.cfg.tts_base_url:
            raise RuntimeError("TTS_BASE_URL is not configured")
        chosen_voice = (voice_name or "").strip() or self.cfg.tts_default_voice
        body = json.dumps(
            {
                "model": "tts-1",
                "input": text,
                "voice": chosen_voice,
                "response_format": "wav",
                "speed": self.cfg.tts_speech_rate,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            **self._auth_headers(self.cfg.tts_api_token),
        }
        url = f"{self.cfg.tts_base_url}/v1/audio/speech"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.cfg.tts_timeout_seconds) as resp:
            return resp.read()


class WyomingBridgeServer:
    def __init__(
        self,
        cfg: BridgeConfig,
        clients: UpstreamClients | None = None,
        local_tts: LocalMatchaTts | None = None,
        edge_tts: EdgeTtsWithCircuitBreaker | None = None,
    ) -> None:
        self.cfg = cfg
        self.clients = clients or UpstreamClients(cfg)
        self.local_tts = local_tts if local_tts is not None else LocalMatchaTts(cfg)
        self.edge_tts = (
            edge_tts
            if edge_tts is not None
            else EdgeTtsWithCircuitBreaker(cfg, fallback_local_tts=self.local_tts)
        )

    def _has_local_tts(self) -> bool:
        return bool(self.local_tts and self.local_tts.available)

    def _has_edge_tts(self) -> bool:
        return bool(self.edge_tts and self.edge_tts.available)

    def _is_edge_voice(self, voice_name: str | None) -> bool:
        if not self._has_edge_tts():
            return False
        chosen = (voice_name or "").strip()
        if not chosen:
            return not bool(self.cfg.tts_base_url) and self.cfg.tts_default_voice == self.edge_tts.voice_name
        return chosen == self.edge_tts.voice_name

    def _is_local_voice(self, voice_name: str | None) -> bool:
        if not self._has_local_tts():
            return False
        chosen = (voice_name or "").strip()
        if not chosen:
            return not bool(self.cfg.tts_base_url) or self.cfg.tts_default_voice == self.local_tts.voice_name
        return chosen == self.local_tts.voice_name

    async def build_info_event(self) -> WyomingEvent:
        asr_programs: list[dict[str, Any]] = []
        if self.cfg.stt_base_url:
            asr_programs.append(
                {
                    "name": "aiursoft-whisperx",
                    "description": "Aiursoft WhisperX (AsrApi)",
                    "attribution": {
                        "name": "Aiursoft",
                        "url": self.cfg.stt_attribution_url,
                    },
                    "installed": True,
                    "version": "1.0.0",
                    "models": [
                        {
                            "name": f"{self.cfg.stt_model}-{self.cfg.stt_level}",
                            "description": f"Aiursoft {self.cfg.stt_model} ({self.cfg.stt_level})",
                            "attribution": {
                                "name": "Aiursoft",
                                "url": self.cfg.stt_attribution_url,
                            },
                            "installed": True,
                            "version": "1.0.0",
                            "languages": list(DEFAULT_STT_LANGUAGES),
                        }
                    ],
                }
            )

        tts_programs: list[dict[str, Any]] = []
        tts_voices: list[dict[str, Any]] = []
        seen_voices: set[str] = set()
        if self._has_edge_tts():
            seen_voices.add(self.edge_tts.voice_name)
            tts_voices.append(
                {
                    "name": self.edge_tts.voice_name,
                    "description": (
                        f"Microsoft Edge-TTS ({self.edge_tts.ms_voice}) with 4h circuit-breaker fallback to local Matcha"
                    ),
                    "attribution": {
                        "name": "Aiursoft",
                        "url": self.cfg.tts_attribution_url,
                    },
                    "installed": True,
                    "version": "1.0.0",
                    "languages": list(DEFAULT_LANGUAGES),
                    "speakers": [],
                }
            )
        if self._has_local_tts() and self.local_tts.voice_name not in seen_voices:
            seen_voices.add(self.local_tts.voice_name)
            tts_voices.append(
                {
                    "name": self.local_tts.voice_name,
                    "description": "Local Matcha-Icefall zh-en (Ultra-fast 0-VRAM CPU)",
                    "attribution": {
                        "name": "Aiursoft",
                        "url": self.cfg.tts_attribution_url,
                    },
                    "installed": True,
                    "version": "1.0.0",
                    "languages": list(DEFAULT_LANGUAGES),
                    "speakers": [],
                }
            )
        if self.cfg.tts_base_url:
            voice_names = await asyncio.to_thread(self.clients.list_tts_voices_sync)
            for vname in voice_names:
                if vname in seen_voices:
                    continue
                seen_voices.add(vname)
                tts_voices.append(
                    {
                        "name": vname,
                        "description": f"ReporterTTS voice: {vname}",
                        "attribution": {
                            "name": "Aiursoft",
                            "url": self.cfg.tts_attribution_url,
                        },
                        "installed": True,
                        "version": "1.0.0",
                        "languages": list(DEFAULT_LANGUAGES),
                        "speakers": [],
                    }
                )
        if tts_voices:
            tts_programs.append(
                {
                    "name": "aiursoft-reportertts",
                    "description": "Aiursoft TTS (Edge-TTS + Local Matcha + ReporterTTS)",
                    "attribution": {
                        "name": "Aiursoft",
                        "url": self.cfg.tts_attribution_url,
                    },
                    "installed": True,
                    "version": "1.2.0",
                    "voices": tts_voices,
                }
            )

        return WyomingEvent(
            type="info",
            data={
                "asr": asr_programs,
                "tts": tts_programs,
                "handle": [],
                "intent": [],
                "wake": [],
                "mic": [],
                "snd": [],
                "version": WYOMING_VERSION,
            },
        )

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername")
        stt_language: str | None = None
        audio_rate = 16000
        audio_width = 2
        audio_channels = 1
        audio_buf = bytearray()
        audio_overflow = False

        try:
            while True:
                event = await read_wyoming_event(reader)
                if event is None:
                    break

                if event.type == "describe":
                    info_ev = await self.build_info_event()
                    await write_wyoming_event(writer, info_ev)

                elif event.type == "ping":
                    pong_data = {"text": event.data["text"]} if "text" in event.data else {}
                    await write_wyoming_event(writer, WyomingEvent(type="pong", data=pong_data))

                elif event.type == "transcribe":
                    stt_language = event.data.get("language")
                    audio_buf.clear()
                    audio_overflow = False

                elif event.type == "audio-start":
                    audio_rate = int(event.data.get("rate") or 16000)
                    audio_width = int(event.data.get("width") or 2)
                    audio_channels = int(event.data.get("channels") or 1)
                    audio_buf.clear()
                    audio_overflow = False

                elif event.type == "audio-chunk":
                    if event.data.get("rate"):
                        audio_rate = int(event.data["rate"])
                    if event.data.get("width"):
                        audio_width = int(event.data["width"])
                    if event.data.get("channels"):
                        audio_channels = int(event.data["channels"])
                    if event.payload:
                        if len(audio_buf) + len(event.payload) > self.cfg.stt_max_audio_bytes:
                            if not audio_overflow:
                                LOG.warning("Audio from %s exceeded max %d bytes; truncating", peer, self.cfg.stt_max_audio_bytes)
                                audio_overflow = True
                        else:
                            audio_buf.extend(event.payload)

                elif event.type == "audio-stop":
                    pcm = bytes(audio_buf)
                    audio_buf.clear()
                    if not pcm or not self.cfg.stt_base_url:
                        await write_wyoming_event(writer, WyomingEvent(type="transcript", data={"text": ""}))
                        continue

                    min_bytes = max(1, int(audio_rate * audio_width * audio_channels * 0.08))
                    if len(pcm) < min_bytes:
                        LOG.debug("Ignoring too-short audio (%d bytes) from %s", len(pcm), peer)
                        await write_wyoming_event(writer, WyomingEvent(type="transcript", data={"text": ""}))
                        continue

                    t0 = time.monotonic()
                    wav_bytes = pcm_to_wav_bytes(pcm, audio_rate, audio_width, audio_channels)
                    try:
                        text = await asyncio.to_thread(self.clients.transcribe_wav_sync, wav_bytes, stt_language)
                        LOG.info("STT %.2fs (%d bytes -> %d chars): %s", time.monotonic() - t0, len(pcm), len(text), text[:80])
                        await write_wyoming_event(writer, WyomingEvent(type="transcript", data={"text": text}))
                    except Exception as exc:
                        LOG.error("STT upstream failed after %.2fs: %s", time.monotonic() - t0, exc)
                        await write_wyoming_event(
                            writer,
                            WyomingEvent(type="error", data={"text": f"STT error: {exc}", "code": "stt_failed"}),
                        )

                elif event.type == "synthesize":
                    raw_text = str(event.data.get("text") or "").strip()
                    voice_obj = event.data.get("voice")
                    voice_name = voice_obj.get("name") if isinstance(voice_obj, dict) else None
                    spoken_text = (
                        clean_text_for_tts(raw_text, max_chars=self.cfg.tts_max_chars)
                        if self.cfg.tts_clean_markdown
                        else raw_text
                    )
                    use_edge = self._is_edge_voice(voice_name)
                    use_local = (not use_edge) and self._is_local_voice(voice_name)
                    if not spoken_text or (not use_edge and not use_local and not self.cfg.tts_base_url):
                        await write_wyoming_event(
                            writer, WyomingEvent(type="audio-start", data={"rate": 22050, "width": 2, "channels": 1})
                        )
                        await write_wyoming_event(writer, WyomingEvent(type="audio-stop", data={}))
                        continue

                    t0 = time.monotonic()
                    try:
                        if use_edge:
                            fmt = {"rate": self.edge_tts.sample_rate, "width": 2, "channels": 1}
                            await write_wyoming_event(writer, WyomingEvent(type="audio-start", data=fmt))
                            segments = split_sentences_for_streaming(spoken_text)
                            total_bytes = 0
                            first_chunk_elapsed: float | None = None
                            engines_used: list[str] = []
                            for seg in segments:
                                seg_pcm, engine_used = await self.edge_tts.synthesize_segment_pcm(seg)
                                engines_used.append(engine_used)
                                if not seg_pcm:
                                    continue
                                if first_chunk_elapsed is None:
                                    first_chunk_elapsed = time.monotonic() - t0
                                total_bytes += len(seg_pcm)
                                for offset in range(0, len(seg_pcm), AUDIO_CHUNK_BYTES):
                                    chunk = seg_pcm[offset : offset + AUDIO_CHUNK_BYTES]
                                    await write_wyoming_event(
                                        writer, WyomingEvent(type="audio-chunk", data=fmt, payload=chunk)
                                    )
                            await write_wyoming_event(writer, WyomingEvent(type="audio-stop", data={}))
                            LOG.info(
                                "Edge/CB TTS %.2fs (first=%.2fs, voice=%s, engines=%s, %d chars, %d segs -> %d Hz 1ch %d bytes)",
                                time.monotonic() - t0,
                                first_chunk_elapsed or 0.0,
                                self.edge_tts.voice_name,
                                ",".join(sorted(set(engines_used))),
                                len(spoken_text),
                                len(segments),
                                self.edge_tts.sample_rate,
                                total_bytes,
                            )
                        elif use_local:
                            fmt = {"rate": self.local_tts.sample_rate, "width": 2, "channels": 1}
                            await write_wyoming_event(writer, WyomingEvent(type="audio-start", data=fmt))
                            segments = split_sentences_for_streaming(spoken_text)
                            total_bytes = 0
                            first_chunk_elapsed: float | None = None
                            for seg in segments:
                                seg_pcm = await asyncio.to_thread(self.local_tts.synthesize_segment_pcm_sync, seg)
                                if not seg_pcm:
                                    continue
                                if first_chunk_elapsed is None:
                                    first_chunk_elapsed = time.monotonic() - t0
                                total_bytes += len(seg_pcm)
                                for offset in range(0, len(seg_pcm), AUDIO_CHUNK_BYTES):
                                    chunk = seg_pcm[offset : offset + AUDIO_CHUNK_BYTES]
                                    await write_wyoming_event(
                                        writer, WyomingEvent(type="audio-chunk", data=fmt, payload=chunk)
                                    )
                            await write_wyoming_event(writer, WyomingEvent(type="audio-stop", data={}))
                            LOG.info(
                                "Local TTS %.2fs (first=%.2fs, voice=%s, %d chars, %d segs -> %d Hz 1ch %d bytes)",
                                time.monotonic() - t0,
                                first_chunk_elapsed or 0.0,
                                self.local_tts.voice_name,
                                len(spoken_text),
                                len(segments),
                                self.local_tts.sample_rate,
                                total_bytes,
                            )
                        else:
                            wav_bytes = await asyncio.to_thread(
                                self.clients.synthesize_wav_sync, spoken_text, voice_name
                            )
                            rate, width, channels, pcm = wav_bytes_to_pcm(wav_bytes)
                            LOG.info(
                                "TTS %.2fs (voice=%s, %d chars -> %d Hz %dch %d bytes)",
                                time.monotonic() - t0,
                                voice_name or self.cfg.tts_default_voice,
                                len(spoken_text),
                                rate,
                                channels,
                                len(pcm),
                            )
                            fmt = {"rate": rate, "width": width, "channels": channels}
                            await write_wyoming_event(writer, WyomingEvent(type="audio-start", data=fmt))
                            for offset in range(0, len(pcm), AUDIO_CHUNK_BYTES):
                                chunk = pcm[offset : offset + AUDIO_CHUNK_BYTES]
                                await write_wyoming_event(
                                    writer, WyomingEvent(type="audio-chunk", data=fmt, payload=chunk)
                                )
                            await write_wyoming_event(writer, WyomingEvent(type="audio-stop", data={}))
                    except Exception as exc:
                        LOG.error("TTS upstream failed after %.2fs: %s", time.monotonic() - t0, exc)
                        await write_wyoming_event(
                            writer,
                            WyomingEvent(type="error", data={"text": f"TTS error: {exc}", "code": "tts_failed"}),
                        )

                else:
                    LOG.debug("Ignoring unsupported Wyoming event type=%s from %s", event.type, peer)

        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            LOG.warning("Client handler error (%s): %s", peer, exc)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


async def run_healthcheck(host: str, port: int) -> int:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)
        try:
            await write_wyoming_event(writer, WyomingEvent(type="describe"))
            resp = await asyncio.wait_for(read_wyoming_event(reader), timeout=5.0)
            if resp and resp.type == "info":
                return 0
            return 1
        finally:
            writer.close()
            await writer.wait_closed()
    except Exception as exc:
        LOG.error("Healthcheck failed: %s", exc)
        return 1


async def serve(cfg: BridgeConfig) -> None:
    if not cfg.stt_base_url and not cfg.tts_base_url and not cfg.local_tts_model_dir and not cfg.edge_tts_enabled:
        raise RuntimeError(
            "At least one of STT_BASE_URL, TTS_BASE_URL, LOCAL_TTS_MODEL_DIR, or EDGE_TTS_ENABLED must be configured"
        )

    bridge = WyomingBridgeServer(cfg)
    server = await asyncio.start_server(bridge.handle_client, host=cfg.host, port=cfg.port)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    LOG.info(
        "WyomingBridge listening on %s:%d (STT=%s, TTS=%s, EdgeTTS=%s, LocalTTS=%s)",
        cfg.host,
        cfg.port,
        cfg.stt_base_url or "disabled",
        cfg.tts_base_url or "disabled",
        bridge.edge_tts.voice_name if bridge._has_edge_tts() else "disabled",
        bridge.local_tts.voice_name if bridge._has_local_tts() else "disabled",
    )
    async with server:
        await stop_event.wait()
    LOG.info("WyomingBridge shut down cleanly")


def main() -> int:
    cfg = BridgeConfig.from_env()
    if "--healthcheck" in sys.argv[1:]:
        check_host = "127.0.0.1" if cfg.host in {"0.0.0.0", "::"} else cfg.host
        return asyncio.run(run_healthcheck(check_host, cfg.port))
    asyncio.run(serve(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
